"""Industry pack → Smallest AI Hydra speech-to-speech session.

Hydra is one full-duplex WebSocket per call (`wss://api.smallest.ai/waves/v1/s2s`).
`session.configure` is one-shot: instructions and voice are frozen at handshake, and
`session.update` honours only `tools`. Hydra also ignores text conversation items, so a
new session per agent cannot be seeded with the earlier turns.

Multi-agent is therefore soft, on the one socket:
- the opening instructions are the entry stage's pack prompt plus a short note that a
  transfer result carries the next stage's instructions;
- a handoff tool (`handoff: true`) swaps the advertised tools with `session.update`
  and answers the call with `{"success": true, "transferred_to": <stage>,
  "instructions": <stage prompt>}`; the conversation (audio) history stays.

Industry tools are a dumb pipe to `POST {TOOL_SERVER_URL}/tools/{name}`. Session tools
(`session: true`: end_call, human escalation) hang up after playout.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx

for _root in (Path("/app"), *Path(__file__).resolve().parents):
    _runtime = _root / "runtime"
    if (_runtime / "call_id.py").is_file():
        if str(_runtime) not in sys.path:
            sys.path.insert(0, str(_runtime))
        break
from call_id import call_session, headers as tool_headers, set_call_id  # noqa: E402,F401
from pack_clock import today_clock_line, with_pack_clock  # noqa: E402

HARNESS_DIR = Path(__file__).resolve().parent
REPO_ROOT = HARNESS_DIR.parents[1] if len(HARNESS_DIR.parents) > 1 else HARNESS_DIR

MODEL = os.environ.get("HYDRA_MODEL", "hydra-v1.1")
VOICE = os.environ.get("HYDRA_VOICE", "aria")
DEFAULT_WS_URL = "wss://api.smallest.ai/waves/v1/s2s"
SAMPLE_RATE = 16_000  # CHIRP rate; Hydra input is 16 kHz and v1.1 output is set to match
TOOL_SERVER_URL = os.environ.get("TOOL_SERVER_URL", "http://127.0.0.1:8000").rstrip("/")
END_CALL_CLOSE_DELAY_S = float(os.environ.get("MIVAS_END_CALL_CLOSE_DELAY_S", "1.5"))

HANDOFF_NOTE = (
    "This call moves between stages, all spoken by you. You start in the {start} stage, "
    "whose instructions follow. When a transfer tool succeeds, its result names the new "
    "stage and carries that stage's instructions: from then on follow only those "
    "instructions and use only the tools then available."
)


def industry_path(name: str | Path) -> Path:
    path = Path(name)
    if path.is_dir():
        return path.resolve()
    env_dir = os.environ.get("INDUSTRY_DIR", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir).resolve()
    return (REPO_ROOT / "industries" / str(name)).resolve()


def load_blueprint(industry_dir: str | Path) -> dict[str, Any]:
    industry_dir = industry_path(industry_dir)
    blueprint = json.loads((industry_dir / "agent_blueprint.json").read_text())
    catalog = {t["name"]: t for t in json.loads((industry_dir / "tools.json").read_text())["tools"]}
    agents = {
        a["name"]: {
            "instructions": (industry_dir / a["system_prompt"]).read_text(),
            "tools": [t for t in a["tools"] if t["name"] in catalog],
        }
        for a in blueprint["agents"]
    }
    return {
        "industry_dir": industry_dir,
        "start": blueprint["agents"][0]["name"],
        "greeting": str(blueprint.get("greeting") or "").strip(),
        "agents": agents,
        "catalog": catalog,
    }


def api_key() -> str:
    key = os.environ.get("SMALLEST_API_KEY", "").strip()
    if not key:
        raise SystemExit("need SMALLEST_API_KEY")
    return key


def ws_url(model: str | None = None, *, with_key: bool = False) -> str:
    """Hydra takes the key as a query parameter; logs use with_key=False."""
    base = os.environ.get("HYDRA_WS_URL", DEFAULT_WS_URL).rstrip("/")
    url = f"{base}?model={model or MODEL}"
    return f"{url}&api_key={api_key()}" if with_key else url


def connect(model: str | None = None):
    import websockets

    return websockets.connect(ws_url(model, with_key=True), max_size=None)


def tool_names(bp: dict[str, Any], agent: str) -> list[str]:
    return [t["name"] for t in bp["agents"][agent]["tools"]]


def entry(bp: dict[str, Any], agent: str, tool: str) -> dict[str, Any] | None:
    return next((t for t in bp["agents"][agent]["tools"] if t["name"] == tool), None)


def tool_decl(spec: dict[str, Any]) -> dict[str, Any]:
    params = dict(spec.get("inputSchema") or {"type": "object"})
    params.pop("additionalProperties", None)
    params.setdefault("type", "object")
    params.setdefault("properties", {})
    return {
        "type": "function",
        "name": spec["name"],
        "description": spec.get("description") or spec["name"],
        "parameters": params,
    }


def tools_for(bp: dict[str, Any], agent: str) -> list[dict[str, Any]]:
    return [tool_decl(bp["catalog"][n]) for n in tool_names(bp, agent)]


def stage_instructions(bp: dict[str, Any], agent: str) -> str:
    return with_pack_clock(bp["agents"][agent]["instructions"], bp["industry_dir"])


def opening_instructions(bp: dict[str, Any]) -> str:
    text = HANDOFF_NOTE.format(start=bp["start"]) + "\n\n" + stage_instructions(bp, bp["start"])
    # Reception prompts say the branded greeting was already spoken; without the pack's own
    # greeting line the model opens with no brand or AI disclosure.
    if bp.get("greeting"):
        text += (
            "\n\nThe call just connected and nothing has been said yet. "
            f'Speak first, with exactly: "{bp["greeting"]}"'
        )
    return text


def configure_event(bp: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "session.configure",
        "session": {
            "instructions": opening_instructions(bp),
            "voice": VOICE,
            "tools": tools_for(bp, bp["start"]),
            "generate_initial_response": True,
            "output_audio_sample_rate": SAMPLE_RATE,
        },
    }


def tools_update_event(bp: dict[str, Any], agent: str) -> dict[str, Any]:
    return {"type": "session.update", "session": {"tools": tools_for(bp, agent)}}


def function_call_output(call_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "conversation.item.create",
        "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result)},
    }


async def post_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{os.environ.get('TOOL_SERVER_URL', TOOL_SERVER_URL).rstrip('/')}/tools/{name}",
            json={"arguments": args},
            headers=tool_headers(),
        )
    try:
        body = resp.json()
    except ValueError:
        body = {"success": False, "error": f"tool server {resp.status_code}: {resp.text[:200]}"}
    return body if isinstance(body, dict) else {"result": body}


async def run_tool(
    bp: dict[str, Any], state: dict[str, Any], name: str, arguments: str | dict, *, call_id: str | None = None
) -> tuple[dict[str, Any], str | None, bool]:
    """Execute one Hydra function call. Returns (result for the model, handoff target, hang up)."""
    from report import finish_tool_span, tool_span

    if isinstance(arguments, str):
        try:
            args = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            args = {}
    else:
        args = dict(arguments or {})
    stage = state["agent"]
    spec = entry(bp, stage, name)
    target = None
    hangup = False
    with tool_span(name, args, call_id=call_id, parent=state.get("_otel_root")) as span:
        try:
            if spec is None:
                result = {"success": False, "error": f"{name} is not available in the {stage} stage"}
            elif spec.get("handoff") and spec.get("handoff_to") in bp["agents"]:
                target = spec["handoff_to"]
                state["agent"] = target
                result = {"success": True, "transferred_to": target}
            elif name == "end_call":
                result, hangup = {"success": True}, True
            else:
                result = await post_tool(name, args)
                hangup = bool(spec.get("session"))
            # tool servers answer {"ok": true}; only transfer_*/end_call use "success"
            ok = bool(result.get("ok") or result.get("success"))
        except Exception as e:  # noqa: BLE001 — a dead tool must not kill the call
            result, ok = {"success": False, "error": f"{type(e).__name__}: {e}"}, False
        finish_tool_span(span, result, ok=ok)
    if target:
        result = {**result, "instructions": stage_instructions(bp, target)}
    return result, target, hangup


def demo() -> None:
    import asyncio

    for ind in ("control-industry", "healthcare", "legal", "customer-support"):
        if not (REPO_ROOT / "industries" / ind).is_dir():
            continue
        bp = load_blueprint(ind)
        cfg = configure_event(bp)["session"]
        assert cfg["output_audio_sample_rate"] == SAMPLE_RATE and cfg["generate_initial_response"]
        assert [t["name"] for t in cfg["tools"]] == tool_names(bp, bp["start"])
        assert today_clock_line(bp["industry_dir"]) in cfg["instructions"]
        assert bp["agents"][bp["start"]]["instructions"].strip()[:200] in cfg["instructions"]
        if bp["greeting"]:
            assert bp["greeting"] in cfg["instructions"]
        for agent in bp["agents"]:
            upd = tools_update_event(bp, agent)["session"]
            assert list(upd) == ["tools"]  # Hydra rejects any other session.update field
            assert [t["name"] for t in upd["tools"]] == tool_names(bp, agent)
            assert all("additionalProperties" not in t["parameters"] for t in upd["tools"])
        hand = next((t for t in bp["agents"][bp["start"]]["tools"] if t.get("handoff")), None)
        if hand:
            state = {"agent": bp["start"]}
            res, target, hangup = asyncio.run(run_tool(bp, state, hand["name"], "{}"))
            assert res["success"] and target == hand["handoff_to"] == state["agent"] and not hangup
            assert today_clock_line(bp["industry_dir"]) in res["instructions"]
            again, t2, _ = asyncio.run(run_tool(bp, state, "no_such_tool", {}))
            assert not again["success"] and t2 is None and state["agent"] == target
        res, _, hangup = asyncio.run(run_tool(bp, {"agent": bp["start"]}, "end_call", {}))
        assert hangup and res == {"success": True}
    assert "api_key" not in ws_url()
    print(f"hydra self-check ok model={MODEL} voice={VOICE} ws={ws_url()}")


if __name__ == "__main__":
    demo()
