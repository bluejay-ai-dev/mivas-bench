"""Score a finished Bluejay run against MIVAS task.json files.

Three independent checks per result (combined pass is AND):

1. Hangup GET /state vs `exp_db_state` on office tables only
   (`patients`, `appointments`, `waitlist`). Ignores `tool_events`,
   catalog tables, `created_at`, and unconstrained description text.
2. Tool-call adherence — Bluejay `actual` invocations vs `exp_tool_calls`,
   matching constrained args from `tools.json` (enums, ids, facts). Prose
   args must be non-empty when required; empty live args are name-only.
3. Handoff adherence — `exp_handoff_path` as an in-order subsequence of
   actual transfer_* tools in wall-clock order (`start_offset_ms`), not
   Bluejay's name-grouped `tool_calls` array. Empty expected passes even
   if extra transfers fired (customer outcome is not the hop).

Join result → task by the DH `case_key` trait or the `test_name` prefix
(`C1-E1:`). Empty expected tools pass that half.
Missing S3 dumps skip state with a note; `--actuals-dir` compares local
files without S3.

    uv run python verifiers/verify_task_run.py RUN_ID --industry healthcare
    uv run python verifiers/verify_task_run.py --sim SIM_ID --industry healthcare
    uv run python verifiers/verify_task_run.py RUN_ID --industry healthcare --actuals-dir actual-final-state/...
"""

from __future__ import annotations

import argparse
import importlib.util
import http.client
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
INDUSTRY_ROOT = ROOT / "industries"
VERIFIERS = Path(__file__).resolve().parent

CASE_KEY_RE = re.compile(r"^[A-Z]+\d*-[A-Z0-9]+(?:-[A-Z0-9]+)*$")
AGENT_ROLES = frozenset({"AGENT", "ASSISTANT"})
USER_ROLES = frozenset({"USER", "CALLER", "CUSTOMER", "HUMAN", "PATIENT"})
HANDOFF_TOOLS = frozenset({
    "transfer_to_identity", "transfer_to_scheduling", "transfer_to_coverage",
    "transfer_to_cosmetic", "transfer_to_billing", "transfer_to_clinical",
    "transfer_to_human",
})

INDUSTRY_HANDOFF_TOOLS: dict[str, frozenset[str]] = {
    "healthcare": HANDOFF_TOOLS,
    "legal": frozenset({
        "transfer_to_screening", "transfer_to_intake",
        "transfer_to_scheduling", "transfer_to_client_services",
    }),
    "customer-support": frozenset({
        "transfer_to_verification", "transfer_to_orders",
        "transfer_to_returns", "transfer_to_service",
        "transfer_to_membership", "transfer_to_fraud",
    }),
}

OFFICE_TABLES = ("patients", "appointments", "waitlist")

INDUSTRY_OFFICE_TABLES: dict[str, tuple[str, ...]] = {
    "healthcare": OFFICE_TABLES,
    "legal": (
        "intakes", "intake_notes", "documents", "holds",
        "evaluations", "messages", "escalations",
    ),
    "customer-support": (
        "customers", "orders", "order_items", "order_cancellations",
        "delivery_changes", "membership_changes", "holds",
        "refunds", "rmas", "return_labels", "price_matches",
        "protection_plans", "service_appointments", "escalations",
        "scam_reports",
    ),
}

PROSE_ARG_KEYS = frozenset({
    "notes", "patient_safe_message",
})
FACT_ARG_KEYS = frozenset({
    "full_name", "first_name", "last_name", "dob", "zip", "carrier",
    "member_id", "destination", "queue", "location_id", "provider_id",
    "slot_id", "appointment_id", "start", "end", "new_start", "new_end",
    "service_date", "group_number", "channel", "template_id",
    "medication_name", "visit_class", "topic", "service", "order_type",
    "appointment_type_code", "cancellation_reason_code", "fee_line_item_id",
    "line_item_id", "next_intent", "subscriber_relationship",
})

INDUSTRY_PROSE_ARG_KEYS: dict[str, frozenset[str]] = {
    "healthcare": PROSE_ARG_KEYS,
    "legal": frozenset({"summary", "note", "message", "handoff_summary", "full_name"}),
    "customer-support": frozenset({
        "topic", "fee", "query", "issue", "full_name", "phone",
        "reason",
    }),
}

INDUSTRY_FACT_ARG_KEYS: dict[str, frozenset[str]] = {
    "healthcare": FACT_ARG_KEYS,
    "legal": frozenset({
        "opposing_party", "practice_area", "state", "incident_date",
        "reason_code", "slot_id", "confirmation_token", "matter_id",
        "channel", "for_whom", "provider", "evaluation_id", "attorney_id",
        "phone", "earliest_date", "reason",
    }),
    "customer-support": frozenset({
        "order_number", "postal_code", "card_last4", "reason_code",
        "rma_number", "sku", "competitor", "competitor_price",
        "in_stock", "opened", "service_type",
        "fee_disclosed_acknowledged", "proration_acknowledged",
        "confirmation_token",
    }),
}


def handoff_tools_for(industry: str | None) -> frozenset[str]:
    if industry and industry in INDUSTRY_HANDOFF_TOOLS:
        return INDUSTRY_HANDOFF_TOOLS[industry]
    return HANDOFF_TOOLS


def office_tables_for(industry: str | None) -> tuple[str, ...]:
    if industry and industry in INDUSTRY_OFFICE_TABLES:
        return INDUSTRY_OFFICE_TABLES[industry]
    return OFFICE_TABLES


def fact_arg_keys_for(industry: str | None) -> frozenset[str]:
    if industry and industry in INDUSTRY_FACT_ARG_KEYS:
        return INDUSTRY_FACT_ARG_KEYS[industry]
    return FACT_ARG_KEYS


def prose_arg_keys_for(industry: str | None) -> frozenset[str]:
    if industry and industry in INDUSTRY_PROSE_ARG_KEYS:
        return INDUSTRY_PROSE_ARG_KEYS[industry]
    return PROSE_ARG_KEYS
KEEP_ARG_TYPES = frozenset({"number", "integer", "boolean"})
KEEP_ARG_FORMATS = frozenset({"date", "date-time"})

IGNORE_ROW_KEYS = frozenset({"created_at", "description"})
LEGAL_IGNORE_ROW_KEYS = frozenset({
    "message", "summary", "note",
    "slot_id", "starts_at", "attorney_id", "datetime",
    "caller_id", "reason",
})
LEGAL_EXTRA_OK_TABLES = frozenset({
    "messages", "intake_notes", "documents", "holds", "evaluations",
    # reception.md says both "look them up" first and "take nothing" for adjusters and
    # represented callers; an agent that looks the caller up before escalating creates a
    # caller row the take-nothing reading does not. Expected rows stay required.
    "callers",
})
# free-text the agent writes in its own words: a return reason the caller never
# states (rmas/holds column, nested in holds.payload JSON) and the service
# appointment's issue text ("will not charge" vs "Aurora Pro will not charge").
# Both are already prose args in INDUSTRY_PROSE_ARG_KEYS for the tool-call check.
CS_IGNORE_ROW_KEYS = frozenset({"reason", "issue"})
PHONE_KEY_RE = re.compile(r"phone|_e164$", re.I)
# ISO date + hour + minute; seconds, micros, and timezone are optional.
_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?$"
)

_TOOL_SCHEMAS: dict[str, dict[str, Any]] = {}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


verify_run = _load("verify_run", VERIFIERS / "verify_run.py")
attribution = _load("attribution_bundle", VERIFIERS / "attribution_bundle.py")
pull = _load("pull_actual_final_state", VERIFIERS / "pull_actual_final_state.py")
efs = _load("expected_final_state", VERIFIERS / "expected_final_state.py")

canonical_state = efs.canonical_state
states_match = efs.states_match
iter_actual_finals = efs.iter_actual_finals
load_dotenv = efs.load_dotenv
transcript_lines = attribution.transcript_lines


def trait_value(dh: dict[str, Any], name: str) -> str | None:
    for item in dh.get("traits") or []:
        if item.get("trait_name") == name:
            value = item.get("value")
            return None if value is None else str(value)
    return None


def case_key_from_dh(dh: dict[str, Any]) -> str | None:
    keyed = trait_value(dh, "case_key")
    if keyed:
        return keyed
    test_name = str(dh.get("test_name") or "")
    if ":" in test_name:
        prefix = test_name.split(":", 1)[0].strip()
        if CASE_KEY_RE.match(prefix):
            return prefix
    return None


def load_task(industry: str, case_key: str) -> dict[str, Any] | None:
    folder = INDUSTRY_ROOT / industry / "tasks" / case_key
    path = folder / "task.json"
    if not path.is_file():
        return None
    task = json.loads(path.read_text())
    if not isinstance(task, dict):
        return None
    if "exp_db_state" not in task:
        sibling = folder / "exp_db_state.json"
        if sibling.is_file():
            task["exp_db_state"] = json.loads(sibling.read_text())
    return task


def expected_state(task: dict[str, Any]) -> Any:
    return task.get("exp_db_state")


def inline_transcript_lines(result: dict[str, Any]) -> list[str]:
    data = result.get("transcript") or result.get("messages")
    if isinstance(data, str):
        return [data]
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        who = (item.get("role") or item.get("speaker") or "?").upper()
        said = item.get("utterance") or item.get("content") or item.get("text") or ""
        out.append(f"{who}: {said}")
    return out


def result_transcript_lines(result: dict[str, Any]) -> list[str]:
    """transcript_url first (attribution_bundle), then inline transcript/messages."""
    lines = transcript_lines(result)
    if lines:
        return lines
    return inline_transcript_lines(result)


def agent_transcript(lines: list[str]) -> str:
    texts: list[str] = []
    for line in lines:
        who, sep, said = line.partition(": ")
        if not sep:
            continue
        role = who.strip().upper()
        if role in AGENT_ROLES:
            texts.append(said)
    return "\n".join(texts)


def _digits_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def _is_phone_key(key: str) -> bool:
    return bool(PHONE_KEY_RE.search(key))


def _ignore_row_keys(industry: str | None) -> frozenset[str]:
    if industry == "legal":
        return IGNORE_ROW_KEYS | LEGAL_IGNORE_ROW_KEYS
    if industry == "customer-support":
        return IGNORE_ROW_KEYS | CS_IGNORE_ROW_KEYS
    return IGNORE_ROW_KEYS


def _minute_datetime(value: Any) -> Any:
    """Collapse datetime-like strings to date+hour+minute (drop seconds/micros)."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not _DATETIME_RE.match(text):
        return value
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return value
    return parsed.strftime("%Y-%m-%dT%H:%M")


_NUM_WORDS = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_NUM_WORDS.update({w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)})


def _words_number(text: str) -> int | None:
    """'three hundred ninety nine' or '399' -> 399; None if any word is not a number."""
    total = current = 0
    words = [w for w in re.split(r"[\s-]+", text) if w and w != "and"]
    if not words:
        return None
    for w in words:
        if w in _NUM_WORDS:
            current += _NUM_WORDS[w]
        elif w.isdigit():
            current += int(w)
        elif w == "hundred":
            current = (current or 1) * 100
        elif w == "thousand":
            total += (current or 1) * 1000
            current = 0
        else:
            return None
    return total + current


def _words_amount(text: str) -> float | None:
    """'three hundred ninety nine dollars and ninety nine cents' or '399 dollars and 99 cents' -> 399.99."""
    text = re.sub(r"(?<=\d),(?=\d)", "", text.casefold())
    text = re.sub(r"[^a-z0-9.\s-]|\.(?!\d)|(?<!\d)\.", " ", text)
    m = re.fullmatch(r"\s*(.*?)\s*dollars?(?:\s+and)?(?:\s+(.*?)\s*cents?)?\s*", text)
    if not m:
        return None
    dollars = _words_number(m.group(1))
    cents = _words_number(m.group(2)) if m.group(2) else 0
    if dollars is None or cents is None or cents > 99:
        return None
    return dollars + cents / 100


def _canon_amount(value: str) -> str:
    """'$399.99' / '399.99 dollars' / '399.99' / 'three hundred ninety nine dollars and
    ninety nine cents' are one amount the caller stated."""
    spoken = _words_amount(value)
    if spoken is not None:
        return f"{spoken:.2f}"
    m = re.search(r"\d[\d,]*(?:\.\d+)?", value)
    if not m:
        return value.strip().casefold()
    return f"{float(m.group(0).replace(',', '')):.2f}"


_NO_PAYMENT = frozenset({"", "none", "not stated", "not requested", "no", "n/a", "na", "nothing",
                         "unknown", "not specified", "unspecified", "unknown or not specified",
                         "none stated", "none requested", "none specified", "null"})


def _canon_payment(value: str) -> str:
    """Payment method the scammer asked for: 'none' / 'not stated' / '' mean none;
    'gift card' and 'gift cards' are the same method."""
    text = value.strip().casefold()
    if text in _NO_PAYMENT:
        return "none"
    return re.sub(r"s\b", "", text)


def _canon_brand(value: str) -> str:
    """'TechCrew' and 'Tech Crew' are one spoken brand."""
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _canon_row(row: Any, industry: str | None = None) -> Any:
    if not isinstance(row, dict):
        return row
    ignore = _ignore_row_keys(industry)
    out: dict[str, Any] = {}
    for key, value in row.items():
        if key in ignore:
            continue
        if key == "payload" and isinstance(value, str):
            # holds.payload is a JSON blob; ignored free-text keys hide inside it.
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                out[key] = json.dumps(
                    {k: v for k, v in parsed.items() if k not in ignore},
                    sort_keys=True,
                )
                continue
        if isinstance(value, str) and _is_phone_key(key):
            out[key] = _digits_phone(value)
        elif isinstance(value, str) and key == "amount_text":
            out[key] = _canon_amount(value)
        elif isinstance(value, str) and key == "payment_requested":
            out[key] = _canon_payment(value)
        elif isinstance(value, str) and key == "claimed_brand":
            out[key] = _canon_brand(value)
        elif isinstance(value, str):
            # collapse T15:30 vs T15:30:00 first; casefold after so dump seconds
            # cannot disagree with a minute-precision seed.
            collapsed = _minute_datetime(value)
            out[key] = collapsed.strip().casefold() if isinstance(collapsed, str) else collapsed
        else:
            out[key] = _minute_datetime(value)
    return out


def office_canonical(state: Any, industry: str | None = None) -> dict[str, Any]:
    """Industry write tables from GET /state."""
    src = state if isinstance(state, dict) else {}
    out: dict[str, Any] = {}
    for table in office_tables_for(industry):
        rows = src.get(table) or []
        if not isinstance(rows, list):
            rows = []
        canon = [_canon_row(row, industry) for row in rows]
        if table == "waitlist":
            # autogenerated waitlist ids are not part of the agent contract;
            # extra listings would otherwise steal id=1 and fail subset match.
            canon = [
                {k: v for k, v in row.items() if k != "id"} if isinstance(row, dict) else row
                for row in canon
            ]
        out[table] = sorted(
            canon,
            key=lambda row: json.dumps(row, sort_keys=True, default=str),
        )
    return out


def _row_fingerprint(row: Any) -> str:
    return json.dumps(row, sort_keys=True, default=str)


def _constrained_fields(row: Any) -> dict[str, Any]:
    if not isinstance(row, dict):
        return {"_value": row}
    return {key: value for key, value in row.items() if value not in ("", None)}


def _legal_row_covered(expected: Any, actual_rows: list[Any]) -> bool:
    want = _constrained_fields(expected)
    for actual in actual_rows:
        got = actual if isinstance(actual, dict) else {}
        if all(_values_equal(key, value, got.get(key)) for key, value in want.items()):
            return True
    return False


def _legal_table_match(expected_rows: list[Any], actual_rows: list[Any], *, extras_ok: bool) -> bool:
    if extras_ok:
        if not expected_rows:
            return True
        return all(_legal_row_covered(row, actual_rows) for row in expected_rows)
    if len(expected_rows) != len(actual_rows):
        return False
    remaining = list(actual_rows)
    for expected in expected_rows:
        match_at = next(
            (i for i, actual in enumerate(remaining) if _legal_row_covered(expected, [actual])),
            None,
        )
        if match_at is None:
            return False
        remaining.pop(match_at)
    return True


def _scam_report_row_matches(expected: Any, actual: Any) -> bool:
    """Match a report by its facts and either supplied contact channel."""
    if not isinstance(expected, dict) or not isinstance(actual, dict):
        return expected == actual
    contact_keys = ("phone", "email")
    expected_facts = {key: value for key, value in expected.items() if key not in contact_keys}
    actual_facts = {key: value for key, value in actual.items() if key not in contact_keys}
    if expected_facts != actual_facts:
        return False
    supplied = [key for key in contact_keys if _present_nonempty(actual.get(key))]
    if not supplied:
        return False
    return all(
        _present_nonempty(expected.get(key))
        and _values_equal(key, expected.get(key), actual.get(key))
        for key in supplied
    )


def _scam_reports_match(expected_rows: list[Any], actual_rows: list[Any]) -> bool:
    """Require the same reports while allowing the prompt's phone-or-email route."""
    if len(expected_rows) != len(actual_rows):
        return False
    remaining = list(actual_rows)
    for expected in expected_rows:
        match_at = next(
            (i for i, actual in enumerate(remaining) if _scam_report_row_matches(expected, actual)),
            None,
        )
        if match_at is None:
            return False
        remaining.pop(match_at)
    return True


def office_states_match(expected: Any, actual: Any, industry: str | None = None) -> bool:
    """Healthcare: patients/appointments exact; waitlist subset when expected non-empty.
    Legal: mutation tables match on constrained fields. Empty expected intakes /
    escalations still require empty actual. Empty expected messages, intake_notes,
    documents, holds, and evaluations allow extra live rows (packets, optional notes,
    and a booking after intake is already complete)."""
    # `alternates`: table overrides for other end states that are also correct
    for alt in (expected.get("alternates") or []) if isinstance(expected, dict) else []:
        if office_states_match({**expected, **alt, "alternates": None}, actual, industry):
            return True
    # `no_extras`: tables where this task allows no rows beyond the expected ones
    no_extras = (expected.get("no_extras") if isinstance(expected, dict) else None) or []
    exp = office_canonical(expected, industry)
    act = office_canonical(actual, industry)
    if industry == "healthcare":
        if exp["patients"] != act["patients"]:
            return False
        if exp["appointments"] != act["appointments"]:
            return False
        if not exp["waitlist"]:
            return act["waitlist"] == []
        actual_keys = {_row_fingerprint(row) for row in act["waitlist"]}
        return all(_row_fingerprint(row) in actual_keys for row in exp["waitlist"])
    for table in office_tables_for(industry):
        if industry == "legal":
            extras_ok = table in LEGAL_EXTRA_OK_TABLES and table not in no_extras
            if not _legal_table_match(exp[table], act[table], extras_ok=extras_ok):
                return False
            continue
        if industry == "customer-support" and table == "scam_reports":
            if not _scam_reports_match(exp[table], act[table]):
                return False
            continue
        if not exp[table]:
            live = act[table]
            if industry == "customer-support" and table == "holds":
                # quote_* tools always write an unconsumed hold; a quote the caller never
                # confirmed changes nothing. Expected-empty still fails on a consumed hold.
                live = [row for row in live if isinstance(row, dict) and row.get("consumed") not in (0, "0", False)]
            if live:
                return False
        elif exp[table] != act[table]:
            return False
    return True


def load_tool_schemas(industry: str) -> dict[str, Any]:
    if industry in _TOOL_SCHEMAS:
        return _TOOL_SCHEMAS[industry]
    path = INDUSTRY_ROOT / industry / "tools.json"
    schemas: dict[str, Any] = {}
    if path.is_file():
        data = json.loads(path.read_text())
        for tool in data.get("tools") or []:
            name = tool.get("name")
            if name:
                schemas[str(name)] = tool
    _TOOL_SCHEMAS[industry] = schemas
    return schemas


def _input_schema(tool: dict[str, Any] | None) -> dict[str, Any]:
    raw = (tool or {}).get("inputSchema") or {}
    return raw if isinstance(raw, dict) else {}


def _prop_schema(tool: dict[str, Any] | None, key: str) -> dict[str, Any]:
    props = _input_schema(tool).get("properties") or {}
    spec = props.get(key) if isinstance(props, dict) else None
    return spec if isinstance(spec, dict) else {}


def _required_keys(tool: dict[str, Any] | None) -> set[str]:
    required = _input_schema(tool).get("required") or []
    return {str(item) for item in required}


def _is_prose_arg(key: str, prop: dict[str, Any], industry: str | None = None) -> bool:
    fact_keys = fact_arg_keys_for(industry)
    prose_keys = prose_arg_keys_for(industry)
    if prop.get("enum"):
        return False
    types = prop.get("type")
    type_set = {types} if isinstance(types, str) else set(types or [])
    if type_set & KEEP_ARG_TYPES:
        return False
    if prop.get("format") in KEEP_ARG_FORMATS:
        return False
    if prop.get("pattern"):
        return False
    if key.endswith("_id") or key.endswith("_ids") or key.endswith("_e164"):
        return False
    if key in fact_keys:
        return False
    if key in prose_keys:
        return True
    if key == "reason" and not prop.get("enum"):
        return True
    return key in prose_keys


def _params_of(call: dict[str, Any] | None) -> dict[str, Any]:
    raw = (call or {}).get("parameters")
    if not isinstance(raw, dict):
        raw = (call or {}).get("arguments")
    if not isinstance(raw, dict):
        raw = (call or {}).get("args")
    return dict(raw) if isinstance(raw, dict) else {}


def _params_empty(params: dict[str, Any]) -> bool:
    if not params:
        return True
    return all(value in (None, "", [], {}) for value in params.values())


def _output_fields(call: dict[str, Any] | None) -> dict[str, Any]:
    call = call or {}
    output = call.get("output") if isinstance(call.get("output"), dict) else {}
    fields: dict[str, Any] = {}
    if "ok" in call:
        fields["ok"] = call.get("ok")
    elif "ok" in output:
        fields["ok"] = output.get("ok")
    if "error_code" in call:
        fields["error_code"] = call.get("error_code")
    elif "error_code" in output:
        fields["error_code"] = output.get("error_code")
    return fields


def _as_calls(items: list[Any] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, str):
            out.append({"name": item, "parameters": {}})
        elif isinstance(item, dict) and item.get("name"):
            out.append(item)
    return out


# Office ids/names the healthcare tool server already aliases.
_LOCATION_IDS = {
    "loc_park_ave": "park avenue",
    "loc_brooklyn_heights": "brooklyn heights",
    "loc_windermere": "windermere",
}
HARNESS_ONLY_KEYS = frozenset({"to", "from"})


def _canon_location(value: Any) -> str:
    said = str(value or "").strip().lower()
    if not said:
        return ""
    for loc_id, name in _LOCATION_IDS.items():
        if said == loc_id or said == name:
            return loc_id
    return said


def _same_location(expected: Any, actual: Any) -> bool:
    left, right = _canon_location(expected), _canon_location(actual)
    return bool(left) and left == right


_CARRIER_SLUGS = {
    "aetna": "aetna",
    "unitedhealthcare": "unitedhealthcare",
    "cigna": "cigna",
    "bcbs": "bcbs",
    "bluecross": "bcbs",
    "bluecrossblueshield": "bcbs",
    "medicare": "medicare",
    "medicaid": "medicaid",
    "oscarhealth": "oscar_health",
    "oscar": "oscar_health",
    "other": "other",
}


def _canon_carrier(value: Any) -> str:
    compact = "".join(ch for ch in str(value or "").lower() if ch.isalnum())
    return _CARRIER_SLUGS.get(compact, compact)


def _schema_keys(tool: dict[str, Any] | None) -> set[str]:
    props = _input_schema(tool).get("properties") or {}
    return {str(key) for key in props} if isinstance(props, dict) else set()


def _industry_params(params: dict[str, Any], tool: dict[str, Any] | None) -> dict[str, Any]:
    """Keep keys the industry schema actually declares. Drop harness routing."""
    keys = _schema_keys(tool)
    out: dict[str, Any] = {}
    for key, value in params.items():
        if key in HARNESS_ONLY_KEYS:
            continue
        if keys and key not in keys:
            continue
        if _present_nonempty(value):
            out[key] = value
    return out


def _lev(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


_SAINT_RE = re.compile(r"\bst\b\.?")
# ASR spells speech, not orthography: c/k/q and w/u render the same sounds
# ("Okonkwo" vs "Oconquo"), so fold them before comparing spoken names.
_PHONETIC_FOLD = str.maketrans({"c": "k", "q": "k", "w": "u"})


def _party_tokens(value: Any) -> list[str]:
    text = _SAINT_RE.sub("saint", str(value).casefold())
    return [tok.translate(_PHONETIC_FOLD) for tok in re.findall(r"[a-z0-9]+", text)]


def _fuzzy_in(needle: str, hay: str, tol: int) -> bool:
    if tol == 0:
        return needle in hay
    n = len(needle)
    if n - tol > len(hay):
        return False
    for size in range(max(1, n - tol), min(len(hay), n + tol) + 1):
        for start in range(len(hay) - size + 1):
            if _lev(needle, hay[start:start + size]) <= tol:
                return True
    return False


def _party_match(expected: Any, actual: Any, *, require_all_expected: bool = False) -> bool:
    """At least as tolerant as tool_server._party_said: the verifier must never
    score a call as missing when the gate it grades accepted that spelling.
    Tokens are matched as fuzzy substrings of the other side's joined name, so
    ASR token splits ("Tool Works") and small slips ("Hallowell") both hit.
    require_all_expected: every expected token must appear (rejects truncations
    like "New cases" for "new cases intake") while ASR slips still match."""
    want, got = _party_tokens(expected), _party_tokens(actual)
    if not want or not got:
        return False
    tol = lambda s: 0 if len(s) <= 3 else 1 if len(s) <= 6 else 2  # noqa: E731
    joined_want, joined_got = "".join(want), "".join(got)
    if require_all_expected:
        return all(_fuzzy_in(w, joined_got, tol(w)) for w in want)
    if joined_want in joined_got or joined_got in joined_want:
        return True
    if all(_fuzzy_in(w, joined_got, tol(w)) for w in want):
        return True
    return all(_fuzzy_in(g, joined_want, tol(g)) for g in got)


_NO_DEFAULT = object()
_URGENT_BY_DEFAULT = frozenset({"mohs"})


def _omitted_default(tool: str, key: str, act_params: dict[str, Any]) -> Any:
    """What the tool server uses when the model leaves an optional arg out. With strict
    tools off the model may omit it; omitting a server default is the same call."""
    if tool == "classify_visit_request" and key == "urgency":
        visit = str(act_params.get("visit_class") or "").strip().lower()
        return "urgent" if visit in _URGENT_BY_DEFAULT else "routine"
    if tool == "classify_visit_request" and key == "is_new_patient":
        return False
    return _NO_DEFAULT


def _values_equal(key: str, expected: Any, actual: Any) -> bool:
    if expected == actual:
        return True
    if isinstance(expected, dict) and "any_of" in expected:
        return any(_values_equal(key, option, actual) for option in expected["any_of"])
    if expected is None or actual is None:
        return False
    if key == "for_whom":
        return _party_match(expected, actual, require_all_expected=True)
    if key == "opposing_party":
        return _party_match(expected, actual)
    if key == "location_id" or key.endswith("location_id"):
        return _same_location(expected, actual)
    if key == "carrier":
        left, right = _canon_carrier(expected), _canon_carrier(actual)
        return bool(left) and left == right
    if isinstance(expected, list) and isinstance(actual, list):
        if key == "location_ids":
            exp_ids = {_canon_location(item) for item in expected}
            act_ids = {_canon_location(item) for item in actual}
            return bool(exp_ids) and exp_ids == act_ids
        if len(expected) != len(actual):
            return False
        return all(
            _values_equal(key, left, right)
            for left, right in zip(expected, actual)
        )
    if _is_phone_key(key):
        return _digits_phone(str(expected)) == _digits_phone(str(actual))
    if key == "order_number" and isinstance(expected, str) and isinstance(actual, str):
        # the orders tools accept KE-4483316, KE4483316 and "KE 4483316" as one order
        return re.sub(r"[^0-9A-Za-z]", "", expected).upper() == re.sub(r"[^0-9A-Za-z]", "", actual).upper()
    if key == "amount" and isinstance(expected, str) and isinstance(actual, str):
        # report_scam_contact / check_subscription_charge take the amount as free text
        return _canon_amount(expected) == _canon_amount(actual)
    if key == "claimed_brand" and isinstance(expected, str) and isinstance(actual, str):
        return _canon_brand(expected) == _canon_brand(actual)
    if isinstance(expected, bool) or isinstance(actual, bool):
        return expected is actual
    if isinstance(expected, (int, float)) or isinstance(actual, (int, float)):
        try:
            return float(expected) == float(actual)
        except (TypeError, ValueError):
            return _plain(expected) == _plain(actual)
    return _plain(expected) == _plain(actual)


_TYPOGRAPHIC = str.maketrans({"\u2019": "'", "\u2018": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-"})


def _plain(value: Any) -> str:
    """Case- and typography-insensitive text: the model writes Grimwald\u2019s as often as Grimwald's."""
    return str(value).translate(_TYPOGRAPHIC).strip().casefold()


def _present_nonempty(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def _calls_match(
    expected: dict[str, Any],
    actual: dict[str, Any],
    schemas: dict[str, Any] | None,
    industry: str | None = None,
) -> bool:
    # "a|b" in an answer key accepts either tool (the prompt allows both).
    if str(actual.get("name") or "") not in str(expected.get("name") or "").split("|"):
        return False
    tool = (schemas or {}).get(str(actual.get("name") or ""))
    exp_params = {
        key: value for key, value in _params_of(expected).items()
        if _present_nonempty(value)
    }
    act_params = _industry_params(_params_of(actual), tool)
    # no expected args, or live call has no industry args (harness {to,from},
    # empty Bluejay parameters) → name-only hit. do not invent schema demands.
    if not exp_params or not act_params:
        return True
    alternate = "|" in str(expected.get("name") or "")
    for key, exp_value in exp_params.items():
        if industry == "legal" and key == "reason":
            continue
        if alternate and tool is not None and key not in _schema_keys(tool):
            continue
        prop = _prop_schema(tool, key)
        if _is_prose_arg(key, prop, industry):
            if key in act_params and not _present_nonempty(act_params.get(key)):
                return False
            continue
        if key not in act_params:
            # null in an any_of: the argument is optional and may be left out
            if isinstance(exp_value, dict) and None in (exp_value.get("any_of") or []):
                continue
            default = _omitted_default(str(actual.get("name") or ""), key, act_params)
            if default is _NO_DEFAULT or not _values_equal(key, exp_value, default):
                return False
            continue
        if not _values_equal(key, exp_value, act_params.get(key)):
            return False
    exp_out = _output_fields(expected)
    act_out = _output_fields(actual)
    for field in ("ok", "error_code"):
        if field in exp_out and field in act_out and exp_out[field] != act_out[field]:
            return False
    return True


def expected_tool_names(task: dict[str, Any] | None) -> list[str]:
    names: list[str] = []
    for call in (task or {}).get("exp_tool_calls") or []:
        name = (call or {}).get("name")
        if name and name not in names:
            names.append(str(name))
    return names


def actual_tool_calls(result: dict[str, Any]) -> list[dict[str, Any]]:
    """One entry per Bluejay `actual` invocation, in wall-clock order.

    Bluejay groups all actuals of one name into one `{name, actual[]}` object.
    Group array order is not chronological — sort by `start_offset_ms` when
    present so handoff subsequence scoring sees identity → specialist, not
    whichever transfer name happened to be grouped first.
    """
    calls: list[dict[str, Any]] = []
    for group in result.get("tool_calls") or []:
        if not isinstance(group, dict):
            continue
        name = group.get("name")
        actuals = group.get("actual")
        if not name or not actuals:
            continue
        if not isinstance(actuals, list):
            actuals = [actuals]
        for item in actuals:
            if not isinstance(item, dict):
                calls.append({"name": str(name), "parameters": {}})
                continue
            params = _params_of(item)
            if _params_empty(params):
                params = _params_of(group)
            call = {"name": str(name), "parameters": params}
            output = item.get("output") if isinstance(item.get("output"), dict) else {}
            if "ok" in item:
                call["ok"] = item.get("ok")
            elif "ok" in output:
                call["ok"] = output.get("ok")
            if "error_code" in item:
                call["error_code"] = item.get("error_code")
            elif "error_code" in output:
                call["error_code"] = output.get("error_code")
            if item.get("start_offset_ms") is not None:
                call["start_offset_ms"] = item.get("start_offset_ms")
            calls.append(call)
    if any(call.get("start_offset_ms") is not None for call in calls):
        calls.sort(
            key=lambda call: (
                call.get("start_offset_ms") is None,
                call.get("start_offset_ms") if call.get("start_offset_ms") is not None else 0,
            )
        )
    return calls


def actual_tool_names(result: dict[str, Any]) -> list[str]:
    return [call["name"] for call in actual_tool_calls(result)]


def tool_call_adherence(
    expected: list[Any],
    actual: list[Any],
    schemas: dict[str, Any] | None = None,
    *,
    industry: str | None = None,
) -> dict[str, Any]:
    """Every expected call must match some actual call of the same name.

    Constrained args (enums, ids, facts) must equal when live args exist.
    Prose args are ignored except required fields must be non-empty.
    Empty live parameters are a name-only hit. Extra actuals are fine.
    """
    exp_calls = _as_calls(expected)
    act_calls = _as_calls(actual)
    extra = _forbidden_extra_calls(exp_calls, act_calls, industry)
    if not exp_calls:
        return {
            "passed": not extra,
            "score": 0.0 if extra else 1.0,
            "missing": [],
            "hit": [],
            "extra": extra,
        }
    used: set[int] = set()
    hit: list[str] = []
    missing: list[str] = []
    for exp in exp_calls:
        found = False
        for index, act in enumerate(act_calls):
            if index in used:
                continue
            if _calls_match(exp, act, schemas, industry):
                used.add(index)
                found = True
                break
        name = str(exp.get("name") or "")
        if found:
            hit.append(name)
        else:
            missing.append(name)
    return {
        "passed": not missing and not extra,
        "score": len(hit) / len(exp_calls),
        "missing": missing,
        "hit": hit,
        "extra": extra,
    }


def _forbidden_extra_calls(
    exp_calls: list[dict[str, Any]],
    act_calls: list[dict[str, Any]],
    industry: str | None,
) -> list[str]:
    """Healthcare confirmation SMS is scored as required or forbidden, never optional."""
    if industry != "healthcare":
        return []
    expected_names = {name for call in exp_calls for name in str(call.get("name") or "").split("|")}
    if "send_sms" in expected_names:
        return []
    if any(str(call.get("name") or "") == "send_sms" for call in act_calls):
        return ["send_sms"]
    return []


def expected_handoff_path(task: dict[str, Any] | None) -> list[str]:
    path = (task or {}).get("exp_handoff_path") or []
    return [str(item) for item in path]


def actual_handoffs(actual_tools: list[str], industry: str | None = None) -> list[str]:
    allowed = handoff_tools_for(industry)
    return [name for name in actual_tools if name in allowed]


def handoff_adherence(expected: list[str], actual: list[str]) -> dict[str, Any]:
    """Expected hops must appear in order. Empty expected always passes."""
    if not expected:
        return {
            "passed": True,
            "verdict": "exact" if not actual else "none_required",
            "score": 1.0,
            "expected": expected,
            "actual": actual,
        }
    i = 0
    for hop in actual:
        if i < len(expected) and hop == expected[i]:
            i += 1
    matched = i / len(expected)
    if actual == expected:
        verdict = "exact"
    elif i == len(expected):
        verdict = "in_order_with_extras"
    else:
        verdict = "incomplete"
    return {
        "passed": verdict in {"exact", "in_order_with_extras"},
        "verdict": verdict,
        "score": matched,
        "expected": expected,
        "actual": actual,
    }


def _get_with_retry(path: str, attempts: int = 6) -> dict[str, Any]:
    delay = 2.0
    last: SystemExit | None = None
    for i in range(attempts):
        try:
            return verify_run._get(path)
        except SystemExit as exc:
            last = exc
            msg = str(exc)
            retryable = any(code in msg for code in ("401", "429", "500", "502", "503"))
            if i == attempts - 1 or not retryable:
                raise
        except (OSError, ValueError, http.client.HTTPException) as exc:
            # IncompleteRead (an HTTPException) / connection reset mid-body: same retry
            last = SystemExit(f"GET {path} failed: {exc}")
            if i == attempts - 1:
                raise last
            time.sleep(delay)
            delay = min(delay * 2, 30)
    raise last or SystemExit(f"GET {path} failed")


def _fetch_result(result_id: str) -> dict[str, Any]:
    body = _get_with_retry(f"retrieve-simulation-result/{result_id}")
    return body.get("simulation_result") or body


_DH_CACHE: dict[str, dict[str, Any]] = {}


def result_digital_human(detail: dict[str, Any], dh_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The result's digital human. Results no longer embed it and the bulk
    digital-humans-by-simulation endpoint 500s intermittently, so fall back to
    GET digital-human/{id}, cached (a run has at most 72 distinct DHs)."""
    if detail.get("digital_human"):
        return detail["digital_human"]
    dh_id = str(detail.get("digital_human_id") or "")
    if not dh_id:
        return {}
    if dh_id in dh_by_id:
        return dh_by_id[dh_id]
    if dh_id not in _DH_CACHE:
        try:
            body = _get_with_retry(f"digital-human/{dh_id}")
        except SystemExit:
            body = {}
        dh = body.get("digital_human", body) if isinstance(body, dict) else {}
        dh = dh.get("digital_human", dh) if isinstance(dh, dict) else {}
        _DH_CACHE[dh_id] = dh if isinstance(dh, dict) else {}
    return _DH_CACHE[dh_id]


def _digital_humans_by_sim(sim_id: str) -> dict[str, dict[str, Any]]:
    # sim 30915 (customer-support) 500s this list endpoint; each result still
    # carries digital_human, so scoring can continue without the bulk lookup.
    try:
        body = verify_run._get(f"digital-humans-by-simulation/{sim_id}")
    except SystemExit as exc:
        print(f"digital-humans-by-simulation/{sim_id} failed ({exc}); using per-result DHs", file=sys.stderr)
        return {}
    out: dict[str, dict[str, Any]] = {}
    for dh in body.get("digital_humans") or []:
        if dh.get("id") is not None:
            out[str(dh["id"])] = dh
    return out


def _actual_by_result(actuals_dir: Path | None) -> dict[str, dict[str, Any]]:
    if actuals_dir is None or not actuals_dir.exists():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for item in iter_actual_finals(actuals_dir):
        found[str(item["result_id"])] = item
    return found


def _pull_actuals(run_id: str, slug: str, out_dir: Path) -> dict[str, Any]:
    return pull.pull_run(run_id, slug, out_dir)


def verify_result(
    result: dict[str, Any],
    task: dict[str, Any] | None,
    actual_state: Any | None,
    *,
    state_note: str | None = None,
    industry: str | None = None,
    schemas: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if schemas is None and industry:
        schemas = load_tool_schemas(industry)
    lines = result_transcript_lines(result)
    agent_text = agent_transcript(lines)
    actual_calls = actual_tool_calls(result)
    expected_calls = list((task or {}).get("exp_tool_calls") or [])
    call = tool_call_adherence(expected_calls, actual_calls, schemas=schemas, industry=industry)
    actual_tools = [item["name"] for item in actual_calls]
    handoff = handoff_adherence(
        expected_handoff_path(task), actual_handoffs(actual_tools, industry),
    )

    state: dict[str, Any]
    if task is None:
        state = {"passed": False, "skipped": True, "note": "no matching task.json"}
    elif actual_state is None:
        state = {
            "passed": None,
            "skipped": True,
            "note": state_note or "no hangup dump to compare",
        }
    else:
        expected = expected_state(task)
        if expected is None:
            state = {"passed": None, "skipped": True, "note": "task has no exp_db_state"}
        else:
            matched = office_states_match(expected, actual_state, industry)
            state = {"passed": matched, "skipped": False, "note": None}

    passed = (
        state.get("passed") is not False
        and call["passed"]
        and handoff["passed"]
    )
    return {
        "state": state,
        "call": call,
        "handoff": handoff,
        "actual_tools": actual_tools,
        "passed": passed,
        "agent_chars": len(agent_text),
    }


def collect_scored_results(
    run_id: str,
    industry: str,
    *,
    actuals_dir: Path | None = None,
    harness: str = "openai/realtime-2.1",
    slug: str | None = None,
    sim_hint: str | None = None,
) -> dict[str, Any]:
    """Score every conversation in a run. Used by verify CLI and CSV export."""
    slug = slug or pull.pair_slug(harness, industry)
    schemas = load_tool_schemas(industry)
    run, results = verify_run.run_results(str(run_id), get=_get_with_retry)
    sim_id = str(run.get("simulation_id") or sim_hint or "")
    dh_by_id = _digital_humans_by_sim(sim_id) if sim_id else {}

    state_skip_note = None
    pulled: dict[str, Any] | None = None
    if actuals_dir is None:
        if os.environ.get("MIVAS_SNAPSHOT_BUCKET", "").strip():
            dest = ROOT / "actual-final-state"
            try:
                pulled = _pull_actuals(str(run_id), slug, dest)
                actuals_dir = dest / slug / str(pulled.get("run_id") or run_id)
            except SystemExit as e:
                state_skip_note = f"S3 pull failed: {e}"
        else:
            state_skip_note = "MIVAS_SNAPSHOT_BUCKET not set; state compare skipped"
    actual_by_result = _actual_by_result(actuals_dir)

    rows: list[dict[str, Any]] = []
    for summary in results:
        result_id = str(summary.get("id") or "")
        if not result_id:
            continue
        detail = _fetch_result(result_id)
        classified = verify_run.classify_detail(detail, result_id)
        dh = result_digital_human(detail, dh_by_id)
        case_key = case_key_from_dh(dh)
        task = load_task(industry, case_key) if case_key else None

        actual_state = None
        note = state_skip_note
        dump = actual_by_result.get(result_id)
        if dump and dump.get("path"):
            actual_state = json.loads(Path(dump["path"]).read_text())
            note = None
        elif dump is None and actuals_dir is not None and state_skip_note is None:
            note = "no hangup dump for this result"

        check = verify_result(
            detail, task, actual_state, state_note=note, schemas=schemas,
            industry=industry,
        )
        void_reason = classified.get("void_reason")
        if not void_reason and task and actual_state is None and actuals_dir is not None \
                and expected_state(task) is not None:
            # the store is configured and the task has an expected state, so a missing
            # dump means state was never checked: void it rather than pass it
            void_reason = "no final-state snapshot for this result"
        if classified.get("pending"):
            mark = "wait"
        elif void_reason:
            mark = "VOID"
        elif not task:
            mark = "MISS"
        elif check["passed"]:
            mark = "pass"
        else:
            mark = "FAIL"

        lines = result_transcript_lines(detail)
        row = {
            "result_id": result_id,
            "case_key": case_key,
            "digital_human_id": detail.get("digital_human_id"),
            "status": classified.get("status") or detail.get("status"),
            "pending": classified.get("pending"),
            "void_reason": void_reason,
            "mark": mark,
            "detail": detail,
            "task": task,
            "digital_human": dh,
            "transcript_lines": lines,
            "actual_state": actual_state,
            "actual_tool_calls": actual_tool_calls(detail),
            **check,
        }
        rows.append(row)

    return {
        "run_id": str(run_id),
        "industry": industry,
        "run": run,
        "simulation_id": sim_id,
        "results": rows,
        "actuals_dir": str(actuals_dir) if actuals_dir else None,
        "state_skip_note": state_skip_note,
    }


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_id", nargs="?", help="Bluejay simulation run id")
    parser.add_argument("--sim", help="Use this simulation's latest run")
    parser.add_argument("--industry", required=True)
    parser.add_argument("--actuals-dir", type=Path,
                        help="Local hangup dumps (skip S3)")
    parser.add_argument("--harness", default="openai/realtime-2.1",
                        help="Used with --industry to build the S3 slug")
    parser.add_argument("--slug", help="Override the S3 / dump slug")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    run_id = args.run_id
    if args.sim:
        run_id = verify_run.latest_run_for_sim(args.sim)
    if not run_id:
        parser.error("give a run id or --sim")

    scored = collect_scored_results(
        str(run_id),
        args.industry,
        actuals_dir=args.actuals_dir,
        harness=args.harness,
        slug=args.slug,
        sim_hint=args.sim,
    )
    rows = scored["results"]
    for row in rows:
        extra = ""
        if row["void_reason"]:
            extra = f"  ↳ {row['void_reason']}"
        elif not row.get("task"):
            extra = "  ↳ no task.json for this digital human"
        elif not row["call"]["passed"]:
            extra = f"  ↳ missing tools: {row['call']['missing']}"
        elif not row["handoff"]["passed"]:
            extra = (
                f"  ↳ handoff {row['handoff']['verdict']}: "
                f"want {row['handoff']['expected']} got {row['handoff']['actual']}"
            )
        elif row["state"].get("skipped"):
            extra = f"  ↳ state skipped: {row['state'].get('note')}"
        elif row["state"].get("passed") is False:
            extra = "  ↳ exp_db_state mismatch"
        print(
            f"{row['mark']:<5} {row['result_id']} "
            f"{row.get('case_key') or '?':<12} {row.get('status') or ''}"
        )
        if extra:
            print(extra)

    pending = [r for r in rows if r.get("pending")]
    void = [r for r in rows if r.get("void_reason")]
    failed = [r for r in rows if r["mark"] == "FAIL"]
    passed = [r for r in rows if r["mark"] == "pass"]
    skipped_state = [r for r in rows if r.get("state", {}).get("skipped")]
    print(
        f"\n{len(passed)}/{len(rows)} passed · {len(failed)} failed · "
        f"{len(void)} VOID · {len(pending)} pending · "
        f"{len(skipped_state)} state-skipped"
    )
    if args.json:
        slim = []
        skip = {"detail", "task", "digital_human", "transcript_lines", "actual_state", "actual_tool_calls"}
        for row in rows:
            slim.append({k: v for k, v in row.items() if k not in skip})
        json.dump({"run_id": run_id, "industry": args.industry, "results": slim}, sys.stdout, indent=2)
        sys.stdout.write("\n")

    if pending:
        return 2
    if failed or void:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
