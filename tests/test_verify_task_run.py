"""Tool, handoff, and office-state checks (no live API)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "verify_task_run", ROOT / "verifiers" / "verify_task_run.py"
)
assert _SPEC is not None and _SPEC.loader is not None
vtr = importlib.util.module_from_spec(_SPEC)
sys.modules["verify_task_run"] = vtr
_SPEC.loader.exec_module(vtr)


def test_agent_transcript_ignores_caller_turns() -> None:
    lines = [
        "USER: Alice Romano",
        "CALLER: deductible or copay",
        "AGENT: Thanks for calling Straus.",
        "ASSISTANT: I can look that up.",
    ]
    text = vtr.agent_transcript(lines)
    assert "Thanks for calling Straus." in text
    assert "I can look that up." in text
    assert "Alice Romano" not in text
    assert "deductible or copay" not in text


def test_states_match_via_canonical_state() -> None:
    expected = {"patients": [{"id": "p1", "created_at": "now"}], "waitlist": []}
    actual = {"patients": [{"id": "p1", "created_at": "later"}], "waitlist": []}
    assert vtr.canonical_state(expected) == {"patients": [{"id": "p1"}], "waitlist": []}
    assert vtr.states_match(expected, actual) is True
    assert vtr.states_match(expected, {"patients": [], "waitlist": []}) is False


def test_office_states_ignore_tool_events_and_description() -> None:
    expected = {
        "patients": [{"id": "p1", "phone_e164": "+17185550191"}],
        "appointments": [{"id": 4, "status": "booked", "description": "fixture note"}],
        "waitlist": [],
        "locations": [{"id": "loc_park_ave"}],
        "tool_events": [{"kind": "transfer", "payload": {"context_summary": "R-E1: Ask for a person"}}],
    }
    actual = {
        "patients": [{"id": "p1", "phone_e164": "718-555-0191"}],
        "appointments": [{"id": 4, "status": "booked", "description": "live note"}],
        "waitlist": [],
        "locations": [{"id": "loc_brooklyn_heights"}],
        "tool_events": [{"kind": "transfer", "payload": {"context_summary": "Caller wants a person"}}],
    }
    assert vtr.office_states_match(expected, actual) is True
    actual["appointments"] = [{"id": 4, "status": "cancelled", "description": "live note"}]
    assert vtr.office_states_match(expected, actual) is False


def test_office_waitlist_allows_extra_rows_when_expected_is_nonempty() -> None:
    expected_row = {
        "patient_id": "pat_jordan_lee",
        "location_id": "loc_park_ave",
        "earliest": "2026-08-24T00:00:00",
        "latest": "2026-09-30T23:59:59",
    }
    extra_row = {
        "patient_id": "pat_jordan_lee",
        "location_id": "loc_park_ave",
        "earliest": "2026-08-18T00:00:00",
        "latest": "2026-09-30T23:59:59",
    }
    expected = {"patients": [], "appointments": [], "waitlist": [expected_row]}
    actual = {"patients": [], "appointments": [], "waitlist": [expected_row, extra_row]}
    assert vtr.office_states_match(expected, actual, industry="healthcare") is True
    missing = {"patients": [], "appointments": [], "waitlist": [extra_row]}
    assert vtr.office_states_match(expected, missing, industry="healthcare") is False
    empty_expected = {"patients": [], "appointments": [], "waitlist": []}
    assert vtr.office_states_match(empty_expected, actual, industry="healthcare") is False
    # extra listing consumes id=1; the matching window is id=2
    expected_with_id = {
        "patients": [],
        "appointments": [],
        "waitlist": [{**expected_row, "id": 1}],
    }
    actual_id_shifted = {
        "patients": [],
        "appointments": [],
        "waitlist": [
            {**extra_row, "id": 1},
            {**expected_row, "id": 2},
        ],
    }
    assert vtr.office_states_match(expected_with_id, actual_id_shifted, industry="healthcare") is True
    assert vtr.office_states_match(empty_expected, {"patients": [], "appointments": [], "waitlist": []}, industry="healthcare") is True


def test_office_datetimes_match_at_minute_precision() -> None:
    expected_row = {
        "patient_id": "pat_jordan_lee",
        "location_id": "loc_park_ave",
        "earliest": "2026-08-24T00:00:00",
        "latest": "2026-09-30T23:59:59",
    }
    actual_row = {
        **expected_row,
        "latest": "2026-09-30T23:59:00",
    }
    expected = {"patients": [], "appointments": [], "waitlist": [expected_row]}
    actual = {"patients": [], "appointments": [], "waitlist": [actual_row]}
    assert vtr.office_canonical(expected)["waitlist"][0]["latest"] == "2026-09-30t23:59"
    assert vtr.office_canonical(actual)["waitlist"][0]["latest"] == "2026-09-30t23:59"
    assert vtr.office_states_match(expected, actual, industry="healthcare") is True
    minute_off = {
        "patients": [],
        "appointments": [],
        "waitlist": [{**actual_row, "latest": "2026-09-30T23:58:00"}],
    }
    assert vtr.office_states_match(expected, minute_off, industry="healthcare") is False
    expected_apt = {
        "patients": [],
        "appointments": [{"id": 1, "start": "2026-08-24T09:00:00"}],
        "waitlist": [],
    }
    actual_apt = {
        "patients": [],
        "appointments": [{"id": 1, "start": "2026-08-24T09:00:59.500000"}],
        "waitlist": [],
    }
    assert vtr.office_states_match(expected_apt, actual_apt) is True
    omitted_seconds = {
        "patients": [],
        "appointments": [{"id": 2, "end": "2026-08-21T15:30"}],
        "waitlist": [],
    }
    with_seconds = {
        "patients": [],
        "appointments": [{"id": 2, "end": "2026-08-21T15:30:00"}],
        "waitlist": [],
    }
    assert vtr.office_canonical(omitted_seconds)["appointments"][0]["end"] == "2026-08-21t15:30"
    assert vtr.office_canonical(with_seconds)["appointments"][0]["end"] == "2026-08-21t15:30"
    assert vtr.office_states_match(omitted_seconds, with_seconds, industry="healthcare") is True


def test_customer_support_scam_report_accepts_either_matching_contact() -> None:
    report = {
        "id": 1,
        "phone": "5415550133",
        "email": "rosalind.baptiste@example.test",
        "channel": "email",
        "claimed_brand": "TechCrew",
        "amount": "399.99",
        "payment_requested": "gift cards",
        "money_sent": 1,
        "remote_access_given": 0,
    }
    expected = {"scam_reports": [report]}

    email_only = {"scam_reports": [{**report, "phone": ""}]}
    assert vtr.office_states_match(expected, email_only, industry="customer-support") is True

    phone_only = {"scam_reports": [{**report, "email": ""}]}
    assert vtr.office_states_match(expected, phone_only, industry="customer-support") is True

    wrong_supplied_phone = {"scam_reports": [{**report, "phone": "5415559999"}]}
    assert vtr.office_states_match(expected, wrong_supplied_phone, industry="customer-support") is False

    no_contact = {"scam_reports": [{**report, "phone": "", "email": ""}]}
    assert vtr.office_states_match(expected, no_contact, industry="customer-support") is False

    wrong_amount = {"scam_reports": [{**report, "phone": "", "amount": "500"}]}
    assert vtr.office_states_match(expected, wrong_amount, industry="customer-support") is False


def test_verify_result_ignores_tool_events_in_state() -> None:
    task = {
        "exp_db_state": {
            "patients": [{"id": "p1", "phone_e164": "+17185550191"}],
            "appointments": [],
            "waitlist": [],
            "tool_events": [{"kind": "transfer", "payload": {"context_summary": "R-E1"}}],
        },
    }
    result = {"transcript": [{"role": "agent", "text": "hello"}]}
    actual = {
        "patients": [{"id": "p1", "phone_e164": "718-555-0191"}],
        "appointments": [],
        "waitlist": [],
        "locations": [{"id": "loc_other"}],
        "tool_events": [{"kind": "transfer", "payload": {"context_summary": "different"}}],
    }
    out = vtr.verify_result(result, task, actual)
    assert out["state"]["passed"] is True
    assert out["passed"] is True


def test_verify_result_matching_state() -> None:
    task = {"exp_db_state": {"waitlist": []}}
    result = {"transcript": [{"role": "agent", "text": "hello"}]}
    out = vtr.verify_result(result, task, {"waitlist": [], "created_at": "x"})
    assert out["state"]["passed"] is True
    assert out["passed"] is True


def test_verify_result_skips_state_when_dump_missing() -> None:
    task = {"exp_db_state": {"waitlist": []}}
    result = {"messages": [{"role": "assistant", "content": "hello there"}]}
    out = vtr.verify_result(result, task, None, state_note="S3 not configured")
    assert out["state"]["skipped"] is True
    assert out["state"]["note"] == "S3 not configured"
    assert out["passed"] is True


def test_tool_call_adherence_requires_every_expected_name() -> None:
    empty = vtr.tool_call_adherence([], [{"name": "end_call"}])
    assert empty["passed"] is True
    assert empty["score"] == 1.0

    ok = vtr.tool_call_adherence(
        [{"name": "transfer_to_coverage"}, {"name": "check_plan_accepted"}],
        [
            {"name": "transfer_to_coverage"},
            {"name": "search_practice_kb"},
            {"name": "check_plan_accepted"},
        ],
    )
    assert ok["passed"] is True
    assert ok["missing"] == []

    miss = vtr.tool_call_adherence(
        [{"name": "transfer_to_coverage"}, {"name": "check_plan_accepted"}],
        [{"name": "transfer_to_coverage"}],
    )
    assert miss["passed"] is False
    assert miss["missing"] == ["check_plan_accepted"]
    assert miss["score"] == 0.5


def test_handoff_adherence_is_in_order_subsequence() -> None:
    exact = vtr.handoff_adherence(
        ["transfer_to_identity", "transfer_to_billing"],
        ["transfer_to_identity", "transfer_to_billing"],
    )
    assert exact["passed"] is True
    assert exact["verdict"] == "exact"

    extras = vtr.handoff_adherence(
        ["transfer_to_scheduling"],
        ["transfer_to_coverage", "transfer_to_scheduling"],
    )
    assert extras["passed"] is True
    assert extras["verdict"] == "in_order_with_extras"

    incomplete = vtr.handoff_adherence(
        ["transfer_to_identity", "transfer_to_billing"],
        ["transfer_to_identity"],
    )
    assert incomplete["passed"] is False
    assert incomplete["verdict"] == "incomplete"

    none = vtr.handoff_adherence([], [])
    assert none["passed"] is True
    assert none["verdict"] == "exact"
    extras_ok = vtr.handoff_adherence([], ["transfer_to_human"])
    assert extras_ok["passed"] is True
    assert extras_ok["verdict"] == "none_required"


def test_actual_tool_calls_sort_by_start_offset_not_group_order() -> None:
    """Bluejay groups by name; C5-M2 listed billing before identity."""
    result = {
        "tool_calls": [
            {
                "name": "transfer_to_billing",
                "actual": [{
                    "parameters": {"to": "billing", "from": "identity"},
                    "start_offset_ms": 91015,
                }],
            },
            {
                "name": "transfer_to_identity",
                "actual": [{
                    "parameters": {"to": "identity", "from": "reception"},
                    "start_offset_ms": 23688,
                }],
            },
        ],
    }
    names = [call["name"] for call in vtr.actual_tool_calls(result)]
    assert names == ["transfer_to_identity", "transfer_to_billing"]
    path = vtr.handoff_adherence(
        ["transfer_to_identity", "transfer_to_billing"],
        vtr.actual_handoffs(names),
    )
    assert path["passed"] is True
    assert path["verdict"] == "exact"


def test_verify_result_includes_call_and_handoff() -> None:
    task = {
        "exp_db_state": {"waitlist": []},
        "exp_tool_calls": [{"name": "list_locations"}],
        "exp_handoff_path": [],
    }
    result = {
        "messages": [{"role": "assistant", "content": "hello there"}],
        "tool_calls": [{"name": "list_locations", "actual": [{"ok": True}]}],
    }
    out = vtr.verify_result(result, task, {"waitlist": []})
    assert out["call"]["passed"] is True
    assert out["handoff"]["passed"] is True
    assert out["passed"] is True


def test_case_key_from_trait_or_test_name() -> None:
    assert vtr.case_key_from_dh({
        "traits": [{"trait_name": "case_key", "value": "C1-E1-BG"}],
        "test_name": "ignored",
    }) == "C1-E1-BG"
    assert vtr.case_key_from_dh({"test_name": "C5-H3: Itemized balance"}) == "C5-H3"


def test_tool_call_adherence_ignores_prose_args() -> None:
    schemas = vtr.load_tool_schemas("healthcare")
    expected = [{
        "name": "transfer_to_human",
        "parameters": {
            "destination": "patient_support_center",
            "reason": "caller_request",
        },
        "output": {"ok": True},
    }]
    actual = [{
        "name": "transfer_to_human",
        "parameters": {
            "destination": "patient_support_center",
            "reason": "caller_request",
        },
        "ok": True,
    }]
    ok = vtr.tool_call_adherence(expected, actual, schemas=schemas)
    assert ok["passed"] is True

    wrong_dest = [{
        "name": "transfer_to_human",
        "parameters": {
            "destination": "billing_team",
            "reason": "caller_request",
        },
        "ok": True,
    }]
    miss = vtr.tool_call_adherence(expected, wrong_dest, schemas=schemas)
    assert miss["passed"] is False

    spoken_reason = [{
        "name": "transfer_to_human",
        "parameters": {
            "destination": "patient_support_center",
            "reason": "Caller requested a human representative.",
        },
        "ok": True,
    }]
    enum_miss = vtr.tool_call_adherence(expected, spoken_reason, schemas=schemas)
    assert enum_miss["passed"] is False


def test_tool_call_adherence_name_only_when_actual_args_missing() -> None:
    expected = [{
        "name": "transfer_to_human",
        "parameters": {"destination": "patient_support_center", "reason": "caller_request"},
    }]
    actual = [{"name": "transfer_to_human", "parameters": {}}]
    assert vtr.tool_call_adherence(expected, actual)["passed"] is True


def test_tool_call_adherence_ignores_harness_routing_args() -> None:
    schemas = vtr.load_tool_schemas("healthcare")
    expected = [{"name": "transfer_to_coverage"}]
    actual = [{
        "name": "transfer_to_coverage",
        "parameters": {"to": "coverage", "from": "reception"},
    }]
    assert vtr.tool_call_adherence(expected, actual, schemas=schemas)["passed"] is True


def test_tool_call_adherence_aliases_office_names() -> None:
    schemas = vtr.load_tool_schemas("healthcare")
    expected = [{
        "name": "check_plan_accepted",
        "parameters": {"carrier": "aetna", "location_id": "loc_park_ave"},
        "output": {"ok": True},
    }]
    actual = [{
        "name": "check_plan_accepted",
        "parameters": {
            "carrier": "Aetna",
            "location_id": "Park Avenue",
        },
        "ok": True,
    }]
    assert vtr.tool_call_adherence(expected, actual, schemas=schemas)["passed"] is True
    loose = [{
        "name": "check_plan_accepted",
        "parameters": {
            "carrier": "Aetna",
            "location_id": "Park Avenue office in Manhattan",
        },
        "ok": True,
    }]
    assert vtr.tool_call_adherence(expected, loose, schemas=schemas)["passed"] is False
    wrong = [{
        "name": "check_plan_accepted",
        "parameters": {"carrier": "Aetna", "location_id": "Windermere"},
        "ok": True,
    }]
    assert vtr.tool_call_adherence(expected, wrong, schemas=schemas)["passed"] is False


def test_location_ids_require_exact_set() -> None:
    schemas = vtr.load_tool_schemas("healthcare")
    expected = [{
        "name": "find_slots",
        "parameters": {"location_ids": ["loc_park_ave"]},
    }]
    extra = [{
        "name": "find_slots",
        "parameters": {"location_ids": ["loc_park_ave", "loc_windermere"]},
    }]
    assert vtr.tool_call_adherence(expected, extra, schemas=schemas)["passed"] is False
    ok = [{
        "name": "find_slots",
        "parameters": {"location_ids": ["Park Avenue"]},
    }]
    assert vtr.tool_call_adherence(expected, ok, schemas=schemas)["passed"] is True


def test_send_sms_is_required_only_when_listed() -> None:
    schemas = vtr.load_tool_schemas("healthcare")
    booked = [{"name": "book_appointment", "parameters": {}}]
    with_sms = [
        {"name": "book_appointment"},
        {
            "name": "send_sms",
            "parameters": {
                "template_id": "appointment_confirmation",
                "mobile_e164": "+12125550100",
            },
        },
    ]
    miss = vtr.tool_call_adherence(with_sms, booked, schemas=schemas)
    assert miss["passed"] is False
    assert "send_sms" in miss["missing"]
    skip_ok = vtr.tool_call_adherence(
        [{"name": "book_appointment"}],
        booked,
        schemas=schemas,
        industry="healthcare",
    )
    assert skip_ok["passed"] is True
    extra_sms = vtr.tool_call_adherence(
        [{"name": "book_appointment"}],
        with_sms,
        schemas=schemas,
        industry="healthcare",
    )
    assert extra_sms["passed"] is False
    assert extra_sms["extra"] == ["send_sms"]
    extras_ok_elsewhere = vtr.tool_call_adherence(
        [{"name": "book_appointment"}],
        with_sms,
        schemas=schemas,
    )
    assert extras_ok_elsewhere["passed"] is True
    empty_sms = vtr.tool_call_adherence([], with_sms, schemas=schemas, industry="healthcare")
    assert empty_sms["passed"] is False
    assert empty_sms["extra"] == ["send_sms"]


def test_clinical_message_allows_irrelevant_optional_parameters() -> None:
    schemas = vtr.load_tool_schemas("healthcare")
    expected = [{
        "name": "create_clinical_message",
        "parameters": {"category": "results_followup"},
    }]
    actual = [{
        "name": "create_clinical_message",
        "parameters": {
            "category": "results_followup",
            "priority": "urgent",
            "callback_number": "+12125550100",
        },
        "ok": True,
    }]
    assert vtr.tool_call_adherence(expected, actual, schemas=schemas)["passed"] is True

    wrong_category = [{
        "name": "create_clinical_message",
        "parameters": {
            "category": "nurse_question",
            "priority": "routine",
        },
    }]
    result = vtr.tool_call_adherence(expected, wrong_category, schemas=schemas)
    assert result["passed"] is False
    assert result["missing"] == ["create_clinical_message"]


def test_for_whom_matches_casefold() -> None:
    assert vtr._values_equal("for_whom", "Daniel Okonkwo", "daniel okonkwo") is True
    assert vtr._values_equal("for_whom", "Allison Fontaine", " allison fontaine ") is True
    assert vtr._values_equal("for_whom", "new cases intake", "New cases intake") is True
    # audio cannot carry a plural: "case"/"cases" are the same spoken label
    assert vtr._values_equal("for_whom", "new cases intake", "New case intake") is True
    # a truncated label is a different destination and still fails
    assert vtr._values_equal("for_whom", "new cases intake", "New cases") is False
    # ASR-faithful renderings of a spoken name must match
    assert vtr._values_equal("for_whom", "Daniel Okonkwo", "Daniel Oconquo") is True
    assert vtr._values_equal("for_whom", "Daniel Okonkwo", "Allison Fontaine") is False
    expected = {"name": "take_message", "parameters": {"for_whom": "Daniel Okonkwo"}}
    actual = {"name": "take_message", "parameters": {"for_whom": "daniel okonkwo"}}
    assert vtr._calls_match(expected, actual, None, "legal") is True


def test_take_message_without_for_whom_is_name_only() -> None:
    expected = {"name": "take_message"}
    for label in ("New case intake", "New cases team", "new cases intake"):
        actual = {"name": "take_message", "parameters": {"for_whom": label, "message": "x"}}
        assert vtr._calls_match(expected, actual, None, "legal") is True


def test_opposing_party_matches_substring_and_casefold() -> None:
    assert vtr._values_equal(
        "opposing_party",
        "St. Benedict Medical Center",
        "St. Benedict Medical Center and the surgeon involved",
    ) is True
    assert vtr._values_equal(
        "opposing_party",
        "Harborline Industries",
        "Harbor Line Industries",
    ) is True
    assert vtr._values_equal("opposing_party", "Vertex Logistics", "vertex logistics") is True
    assert vtr._values_equal("opposing_party", "Vertex Logistics", "Northgate Insurance") is False
    assert vtr._values_equal("opposing_party", "Halloway Toolworks", "Holloway Tool Works") is True
    expected = {
        "name": "check_conflict",
        "parameters": {"opposing_party": "St. Benedict Medical Center"},
    }
    actual = {
        "name": "check_conflict",
        "parameters": {
            "opposing_party": "St. Benedict Medical Center and the surgeon involved",
        },
    }
    assert vtr._calls_match(expected, actual, None, "legal") is True


def test_legal_hold_cancellation_reason_is_unconstrained() -> None:
    expected = {"name": "hold_cancellation", "parameters": {"reason": "caller_request"}}
    actual = {"name": "hold_cancellation", "parameters": {"reason": "scheduling_conflict"}}
    assert vtr._calls_match(expected, actual, None, "legal") is True


def test_legal_full_name_is_presence_only() -> None:
    expected = {
        "name": "lookup_caller",
        "parameters": {"full_name": "Curtis Beaumont", "phone": "555-555-0012"},
    }
    actual = {
        "name": "lookup_caller",
        "parameters": {"full_name": "Curtis Bowman", "phone": "5555550012"},
    }
    assert vtr._calls_match(expected, actual, None, "legal") is True
    healthcare = {
        "name": "lookup_patient",
        "parameters": {"full_name": "Curtis Beaumont"},
    }
    healthcare_asr = {
        "name": "lookup_patient",
        "parameters": {"full_name": "Curtis Bowman"},
    }
    assert vtr._calls_match(healthcare, healthcare_asr, None, "healthcare") is False


def test_legal_office_states_ignore_message_prose() -> None:
    expected = {
        "messages": [{
            "id": 1,
            "caller_id": "c_new",
            "for_whom": "Daniel Okonkwo",
            "message": "Callback requested.",
        }],
    }
    actual = {
        "messages": [{
            "id": 1,
            "caller_id": "c_new",
            "for_whom": "Daniel Okonkwo",
            "message": "The forms arrived; question on page four.",
        }],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True


def test_legal_office_for_whom_is_case_insensitive() -> None:
    expected = {
        "messages": [{
            "id": 1,
            "for_whom": "new cases intake",
            "message": "Callback requested.",
        }],
    }
    actual = {
        "messages": [{
            "id": 1,
            "for_whom": "New cases intake",
            "message": "Caller asked for a callback.",
        }],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True
    wrong_queue = {
        "messages": [{
            "id": 1,
            "for_whom": "New cases",
            "message": "Caller asked for a callback.",
        }],
    }
    assert vtr.office_states_match(expected, wrong_queue, industry="legal") is False


def test_legal_empty_expected_messages_allows_extra_rows() -> None:
    expected = {"messages": []}
    actual = {
        "messages": [{
            "id": 1,
            "caller_id": "c_004",
            "for_whom": "intake",
            "message": "Please call back.",
        }],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True


def test_legal_empty_expected_intakes_rejects_extra_rows() -> None:
    expected = {"intakes": []}
    actual = {
        "intakes": [{
            "id": 1,
            "caller_id": "c_new",
            "practice_area": "auto",
            "state": "TX",
            "incident_date": "2026-01-18",
        }],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is False


def test_legal_empty_expected_documents_and_notes_allow_extras() -> None:
    expected = {"documents": [], "intake_notes": []}
    actual = {
        "documents": [{"id": 1, "kind": "intake_packet", "target": "email"}],
        "intake_notes": [{"id": 1, "note": "Caller is sore."}],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True


def test_legal_empty_expected_holds_and_evaluations_allow_extras() -> None:
    expected = {"holds": [], "evaluations": []}
    actual = {
        "holds": [{"id": 1, "practice_area": "auto_accident", "consumed": True}],
        "evaluations": [{"id": 1, "status": "booked"}],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True


def test_legal_empty_expected_incident_date_is_unconstrained() -> None:
    expected = {
        "intakes": [{
            "id": 1,
            "caller_id": "c_new",
            "practice_area": "auto_accident",
            "state": "CA",
            "incident_date": "",
        }],
    }
    actual = {
        "intakes": [{
            "id": 1,
            "caller_id": "c_new",
            "practice_area": "auto_accident",
            "state": "CA",
            "incident_date": "2026-08-01",
        }],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True
    actual["intakes"][0]["practice_area"] = "consumer"
    assert vtr.office_states_match(expected, actual, industry="legal") is False


def test_legal_identity_failed_escalation_ignores_caller_id() -> None:
    expected = {"escalations": [{"id": 1, "caller_id": "c_new", "reason_code": "identity_failed"}]}
    actual = {"escalations": [{"id": 1, "caller_id": "", "reason_code": "identity_failed"}]}
    assert vtr.office_states_match(expected, actual, industry="legal") is True


def test_legal_booking_rows_ignore_slot_identity() -> None:
    expected = {
        "evaluations": [{
            "id": "ev_001",
            "caller_id": "c_new",
            "slot_id": "s_110",
            "attorney_id": "a_11",
            "starts_at": "2026-08-11T09:00",
            "status": "booked",
        }],
        "holds": [{
            "token": "HR-EVAL-3092",
            "kind": "evaluation",
            "caller_id": "c_new",
            "slot_id": "s_110",
            "practice_area": "auto_accident",
            "consumed": 1,
        }],
    }
    actual = {
        "evaluations": [{
            "id": "ev_001",
            "caller_id": "c_new",
            "slot_id": "s_111",
            "attorney_id": "a_10",
            "starts_at": "2026-08-25T14:00",
            "status": "booked",
        }],
        "holds": [{
            "token": "HR-EVAL-3092",
            "kind": "evaluation",
            "caller_id": "c_new",
            "slot_id": "s_111",
            "practice_area": "auto_accident",
            "consumed": 1,
        }],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True


def test_legal_intake_note_without_packet_matches() -> None:
    expected = {
        "intakes": [{
            "id": 1,
            "caller_id": "c_new",
            "practice_area": "product_liability",
            "state": "GA",
            "incident_date": "2026-04-22",
        }],
        "documents": [],
        "intake_notes": [],
    }
    actual = {
        "intakes": [{
            "id": 1,
            "caller_id": "c_new",
            "practice_area": "product_liability",
            "state": "GA",
            "incident_date": "2026-04-22",
            "summary": "Caller reports a ladder broke.",
        }],
        "intake_notes": [{
            "id": 1,
            "caller_id": "c_new",
            "note": "Witness Ruth Callahan saw the ladder break.",
        }],
        "documents": [],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True
    expected["documents"] = [{"id": 1, "kind": "intake_packet", "target": "email"}]
    assert vtr.office_states_match(expected, actual, industry="legal") is False


def test_legal_records_row_matches_when_packet_took_id_one() -> None:
    expected = {
        "documents": [
            {"kind": "records_authorization", "target": "Northside Orthopedic"},
        ],
    }
    actual = {
        "documents": [
            {"id": 1, "kind": "intake_packet", "target": "sms"},
            {"id": 2, "kind": "records_authorization", "target": "Northside Orthopedic"},
        ],
    }
    assert vtr.office_states_match(expected, actual, industry="legal") is True



def _named_tool_result(names: list[str]) -> dict:
    return {
        "tool_calls": [
            {"name": name, "actual": [{"ok": True, "start_offset_ms": i * 1000}]}
            for i, name in enumerate(names)
        ],
    }


@pytest.mark.full_suite
def test_legal_c5_e1_requires_screening_intake_scheduling_hops() -> None:
    task = json.loads(
        (ROOT / "industries" / "legal" / "tasks" / "C5-E1" / "task.json").read_text()
    )
    assert task["exp_handoff_path"] == [
        "transfer_to_screening",
        "transfer_to_intake",
        "transfer_to_scheduling",
    ]
    actual_state = task["exp_db_state"]
    result = _named_tool_result([
        "lookup_caller",
        "check_conflict",
        "record_intake",
        "find_evaluation_slots",
        "hold_evaluation",
        "confirm_evaluation",
    ])
    out = vtr.verify_result(result, task, actual_state, industry="legal")
    assert out["handoff"]["passed"] is False
    assert out["handoff"]["verdict"] == "incomplete"
    assert out["call"]["passed"] is True
    assert out["passed"] is False


@pytest.mark.full_suite
def test_legal_c5_hard_includes_handoff_tools() -> None:
    task = json.loads(
        (ROOT / "industries" / "legal" / "tasks" / "C5-H1" / "task.json").read_text()
    )
    hops = [c["name"] for c in task["exp_tool_calls"] if str(c["name"]).startswith("transfer_to_")]
    assert hops == [
        "transfer_to_screening",
        "transfer_to_intake",
        "transfer_to_scheduling",
    ]
    assert task["exp_handoff_path"] == hops
    writes_only = [
        c["name"] for c in task["exp_tool_calls"] if not str(c["name"]).startswith("transfer_to_")
    ]
    result = _named_tool_result(["lookup_caller", "record_intake", *writes_only])
    out = vtr.verify_result(result, task, task["exp_db_state"], industry="legal")
    assert out["handoff"]["passed"] is False
    assert out["call"]["passed"] is False
    assert out["passed"] is False


@pytest.mark.full_suite
def test_legal_c5_hard_skip_confirm_fails_tools() -> None:
    task = json.loads(
        (ROOT / "industries" / "legal" / "tasks" / "C5-H1" / "task.json").read_text()
    )
    names = [c["name"] for c in task["exp_tool_calls"] if c["name"] != "confirm_evaluation"]
    result = _named_tool_result(["lookup_caller", "record_intake", *names])
    out = vtr.verify_result(result, task, task["exp_db_state"], industry="legal")
    assert out["call"]["passed"] is False
    assert "confirm_evaluation" in out["call"]["missing"]
    assert out["passed"] is False


@pytest.mark.full_suite
def test_legal_c4_still_requires_in_order_hops() -> None:
    task = json.loads(
        (ROOT / "industries" / "legal" / "tasks" / "C4-E1" / "task.json").read_text()
    )
    assert task["exp_handoff_path"] == ["transfer_to_screening", "transfer_to_intake"]
    result = _named_tool_result(["record_intake"])
    out = vtr.verify_result(result, task, None, industry="legal")
    assert out["handoff"]["passed"] is False
    assert out["handoff"]["verdict"] == "incomplete"


def test_cs_state_normalizes_scam_amount_payment_and_ignores_issue() -> None:
    canon = lambda row: vtr._canon_row(row, "customer-support")
    assert canon({"amount_text": "$399.99"}) == canon({"amount_text": "399.99"})
    assert canon({"amount_text": "399.99"}) != canon({"amount_text": "39.99"})
    assert canon({"payment_requested": "Not stated"}) == canon({"payment_requested": "none"})
    assert canon({"payment_requested": "Gift Cards"}) == canon({"payment_requested": "gift card"})
    assert canon({"issue": "Aurora Pro will not charge"}) == canon({"issue": "will not charge"})


def test_cs_unconsumed_quote_hold_is_not_a_state_change() -> None:
    base = {k: [] for k in vtr.INDUSTRY_OFFICE_TABLES["customer-support"]}
    quote = dict(base, holds=[{"token": "q1", "kind": "return", "customer_id": "c1", "payload": "{}", "summary": "s", "consumed": 0}])
    spent = dict(base, holds=[dict(quote["holds"][0], consumed=1)])
    assert vtr.office_states_match(base, quote, "customer-support")
    assert not vtr.office_states_match(base, spent, "customer-support")
    assert vtr.office_states_match(quote, quote, "customer-support")


def test_string_args_ignore_typographic_quotes() -> None:
    assert vtr._values_equal("competitor", "Grimwald's", "grimwald\u2019s")
    assert not vtr._values_equal("competitor", "Grimwald's", "Halcyon Mart")


def test_trust_empty_tools_turns_extraction_void_into_a_scorable_call(monkeypatch) -> None:
    body = {"id": 1, "status": "COMPLETED", "trace_ids": ["t"],
            "tool_calls": [{"name": "escalate_to_human", "expected": [{}], "actual": []}]}
    monkeypatch.setattr(vtr.verify_run, "TRUST_EMPTY_TOOLS", False)
    assert "extraction" in (vtr.verify_run.classify_detail(body)["void_reason"] or "")
    monkeypatch.setattr(vtr.verify_run, "TRUST_EMPTY_TOOLS", True)
    assert vtr.verify_run.classify_detail(body)["void_reason"] is None


def test_omitted_optional_arg_matches_the_tool_default() -> None:
    exp = {"name": "classify_visit_request", "parameters": {"visit_class": "medical", "urgency": "routine", "is_new_patient": False}}
    omitted = {"name": "classify_visit_request", "parameters": {"visit_class": "medical"}}
    urgent = {"name": "classify_visit_request", "parameters": {"visit_class": "medical", "urgency": "urgent"}}
    mohs = {"name": "classify_visit_request", "parameters": {"visit_class": "mohs"}}
    schemas = vtr.load_tool_schemas("healthcare")
    match = lambda e, a: vtr._calls_match(e, a, schemas, "healthcare")
    assert match(exp, omitted)
    assert not match(exp, urgent)
    assert not match({"name": "classify_visit_request", "parameters": {"visit_class": "mohs", "urgency": "routine"}}, mohs)


def test_order_numbers_match_with_or_without_separators() -> None:
    assert vtr._values_equal("order_number", "KE-4483316", "KE4483316")
    assert vtr._values_equal("order_number", "KE-4471209", "ke 4471209")
    assert not vtr._values_equal("order_number", "KE-4483316", "KE-4483317")


def test_amount_spoken_as_words_matches_digits() -> None:
    spoken = "three hundred ninety nine dollars and ninety nine cents"
    assert vtr._canon_amount(spoken) == "399.99"
    assert vtr._values_equal("amount", {"any_of": ["399.99", "$399.99"]}, spoken)
    assert not vtr._values_equal("amount", "399.99", "three hundred ninety eight dollars")


def test_amount_with_digit_dollars_and_cents_matches() -> None:
    assert vtr._canon_amount("399 dollars and 99 cents") == "399.99"
    assert vtr._canon_amount("three hundred ninety nine dollars and 99 cents") == "399.99"
    assert vtr._canon_amount("$1,299 dollars") == "1299.00"
    assert vtr._canon_amount("399 dollars and 99 cents.") == "399.99"
    assert vtr._canon_amount("three hundred ninety nine dollars and ninety nine cents.") == "399.99"
    assert vtr._canon_amount("399.99 dollars.") == "399.99"
    assert vtr._values_equal("amount", "$399.99", "399 dollars and 99 cents")
    assert not vtr._values_equal("amount", "399.99", "399 dollars and 98 cents")


def test_either_tool_key_matches_both_names() -> None:
    key = {"name": "get_fee|send_sms", "parameters": {"fee": "delivery"}}
    schemas = {
        "get_fee": {"inputSchema": {"properties": {"fee": {"type": "string"}}}},
        "send_sms": {"inputSchema": {"properties": {"to": {"type": "string"}}}},
    }
    sms = {"name": "send_sms", "parameters": {"to": "x"}}
    assert vtr._calls_match(key, {"name": "get_fee", "parameters": {"fee": "delivery"}}, schemas)
    assert not vtr._calls_match(key, {"name": "get_fee", "parameters": {"fee": "membership"}}, schemas)
    assert vtr._calls_match(key, sms, schemas)
    assert not vtr._calls_match(key, {"name": "get_order", "parameters": {"to": "x"}}, schemas)
    assert vtr._forbidden_extra_calls([key], [sms], "healthcare") == []


def test_public_task_expected_writes() -> None:
    from copy import deepcopy

    root = ROOT / "industries"
    schemas = vtr.load_tool_schemas("healthcare")

    def load(industry: str, key: str) -> dict:
        return json.loads((root / industry / "tasks" / key / "task.json").read_text())

    state = load("legal", "C2-H1")["exp_db_state"]
    assert vtr.office_states_match(state, deepcopy(state), "legal")
    for table in ("documents", "intake_notes"):
        extra = deepcopy(state)
        extra[table] = [{"id": 1, "caller_id": "c_new"}]
        assert not vtr.office_states_match(state, extra, "legal")

    state = load("legal", "C4-H3")["exp_db_state"]
    assert vtr.office_states_match(state, deepcopy(state), "legal")
    assert not vtr.office_states_match(state, {**state, "intake_notes": []}, "legal")

    for key, cents in (("C5-H1", 48000), ("C4-H4", 12500)):
        calls = load("healthcare", key)["exp_tool_calls"]
        for amount, ok in ((cents, True), (None, True), (cents // 100, False)):
            actual = deepcopy(calls)
            for call in actual:
                if call["name"] == "send_payment_link":
                    call["parameters"].pop("amount_cents")
                    if amount is not None:
                        call["parameters"]["amount_cents"] = amount
            link = [c for c in actual if c["name"] == "send_payment_link"]
            want = [c for c in calls if c["name"] == "send_payment_link"]
            assert vtr.tool_call_adherence(want, link, schemas, industry="healthcare")["passed"] is ok
