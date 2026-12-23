"""Shared blueprint → RealtimeRunner builder for OpenAI Realtime harnesses.

Tool kinds (from agent_blueprint.json):
  - industry (default): the harness is a dumb pipe — every industry tool is
    POSTed to {TOOL_SERVER_URL}/tools/{name} with {"arguments": {...}} and the
    server's JSON envelope goes back to the model verbatim
  - handoff: provider handoff API
  - session: the tool ends the call. `end_call` is harness-local; human-transfer
    session tools (`escalate_to_human`, `transfer_to_human`) still POST so the
    industry records the escalation, then the realtime session closes.

Handoff tools and `end_call` never hit the tool server.

Callers must pass a mutable context into RealtimeRunner.run and stash the
session on it (`context["session"] = session`) so session tools can hang up.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import httpx
from agents import FunctionTool
from agents.realtime import (
    RealtimeAgent,
    RealtimeModelSendRawMessage,
    RealtimeRunner,
    realtime_handoff,
)
from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel
from pydantic import Field, create_model

from report import register_handoff_tool_names

for _root in (Path("/app"), *Path(__file__).resolve().parents):
    _runtime = _root / "runtime"
    if (_runtime / "call_id.py").is_file():
        if str(_runtime) not in sys.path:
            sys.path.insert(0, str(_runtime))
        break
from call_id import headers as tool_headers, log_ws_accept, set_call_id  # noqa: E402
from pack_clock import today_clock_line, with_pack_clock  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_SERVER_URL = os.environ.get("TOOL_SERVER_URL", "http://127.0.0.1:8000").rstrip("/")
# Let farewell audio finish before tearing down Realtime after end_call.
END_CALL_CLOSE_DELAY_S = float(os.environ.get("MIVAS_END_CALL_CLOSE_DELAY_S", "2.5"))
# A server that paces audio in real time (Baseten) is still mid-goodbye after that delay,
# so also wait for the agent's audio to go quiet, up to a cap.
FAREWELL_QUIET_S = 1.5
FAREWELL_MAX_S = 20.0

# Session tools: name → handler. `end_call` is local; every other session tool
# POSTs (so Bluejay records the call) and then the session closes.
SessionMapper = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def dispatch_industry_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Generic dispatch: POST /tools/{name}; the server's envelope is the result."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{TOOL_SERVER_URL}/tools/{name}",
            json={"arguments": args},
            headers=tool_headers(),
        )
        return resp.json()


async def _end_call_local(args: dict[str, Any]) -> dict[str, Any]:
    _ = args.get("reason", "")
    return {"success": True}


def _session_handler(name: str) -> SessionMapper:
    if name == "end_call":
        return _end_call_local

    async def _post_then_hangup(args: dict[str, Any]) -> dict[str, Any]:
        return await dispatch_industry_tool(name, args)

    return _post_then_hangup


def industry_path(name: str | Path) -> Path:
    path = Path(name)
    if path.is_dir():
        return path.resolve()
    # Docker/k8s mounts the selected industry at INDUSTRY_DIR (/app/industry).
    env_dir = os.environ.get("INDUSTRY_DIR", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir).resolve()
    return (REPO_ROOT / "industries" / name).resolve()


def _tool_catalog(industry_dir: Path) -> dict[str, dict]:
    data = json.loads((industry_dir / "tools.json").read_text())
    return {t["name"]: t for t in data["tools"]}


def _handoff_input_type(spec: dict[str, Any]) -> type[Any] | None:
    """Build a pydantic model from a tools.json handoff inputSchema, if any."""
    props = (spec.get("inputSchema") or {}).get("properties") or {}
    if not props:
        return None
    required = set((spec.get("inputSchema") or {}).get("required") or [])
    fields: dict[str, Any] = {}
    for name, prop in props.items():
        desc = (prop or {}).get("description") or ""
        enum_vals = tuple(str(v) for v in ((prop or {}).get("enum") or []))
        py_type: Any = Literal.__getitem__(enum_vals) if enum_vals else str
        if name in required:
            fields[name] = (py_type, Field(description=desc))
        else:
            fields[name] = (py_type | None, Field(default=None, description=desc))
    return create_model(f"{spec['name']}HandoffInput", **fields)


def _session_from_ctx(tool_ctx: Any) -> Any:
    ctx = getattr(tool_ctx, "context", None)
    if isinstance(ctx, dict):
        return ctx.get("session")
    return getattr(ctx, "session", None)


async def _close_session_soon(session: Any, ctx: Any = None) -> None:
    """Hang up once farewell audio has finished playing.

    Awaiting close inside the tool deadlocks SDK cleanup; closing immediately
    cuts off the model's goodbye and races Chirp inbound send_audio.
    """
    deadline = time.monotonic() + FAREWELL_MAX_S
    await asyncio.sleep(END_CALL_CLOSE_DELAY_S)
    while isinstance(ctx, dict) and time.monotonic() < deadline:
        if time.monotonic() - ctx.get("last_audio_at", 0.0) >= FAREWELL_QUIET_S:
            break
        await asyncio.sleep(0.1)
    with contextlib.suppress(Exception):
        await session.close()


def _fn_tool(spec: dict, *, session_tool: bool = False) -> FunctionTool:
    name = spec["name"]
    schema = {**spec["inputSchema"], "additionalProperties": False}
    schema.setdefault("properties", {})

    if session_tool:
        handler = _session_handler(name)
    else:
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            return await dispatch_industry_tool(name, args)

    async def on_invoke(tool_ctx: Any, raw: str) -> str:
        args = json.loads(raw or "{}")
        result = await handler(args)
        if session_tool:
            session = _session_from_ctx(tool_ctx)
            if session is not None:
                asyncio.create_task(
                    _close_session_soon(session, getattr(tool_ctx, "context", None))
                )
        return json.dumps(result)

    return FunctionTool(
        name=name,
        description=spec.get("description", name),
        params_json_schema=schema,
        on_invoke_tool=on_invoke,
        # strict mode rewrites the schema so every optional field is required, which
        # contradicts the packs: they mark optional fields by leaving them out of `required`.
        strict_json_schema=False,
    )


def build_agents(industry_dir: str | Path) -> tuple[RealtimeAgent, dict[str, RealtimeAgent]]:
    industry_dir = industry_path(industry_dir)
    blueprint = json.loads((industry_dir / "agent_blueprint.json").read_text())
    catalog = _tool_catalog(industry_dir)

    start_name = blueprint["agents"][0]["name"]
    # Stage prompts assume the opening line was already spoken; nothing else says
    # it, so the starting agent has to. Without this the model improvises a bare
    # "What can I help you with?" with no brand and no AI disclosure.
    greeting = str(blueprint.get("greeting") or "").strip()

    agents: dict[str, RealtimeAgent] = {}
    for entry in blueprint["agents"]:
        instructions = with_pack_clock(
            (industry_dir / entry["system_prompt"]).read_text(), industry_dir
        )
        if greeting and entry["name"] == start_name:
            instructions = (
                instructions.rstrip()
                + "\n\nThe call just connected and the caller has said nothing yet. "
                + f'Speak first. Your first words are exactly: "{greeting}" '
                + "Say it once, then wait for the caller."
            )
        agents[entry["name"]] = RealtimeAgent(
            name=entry["name"],
            instructions=instructions,
            tools=[
                _fn_tool(catalog[t["name"]], session_tool=bool(t.get("session")))
                for t in entry["tools"]
                if not t.get("handoff") and t["name"] in catalog
            ],
        )

    for entry in blueprint["agents"]:
        handoffs = []
        for t in entry["tools"]:
            if not t.get("handoff"):
                continue
            spec = catalog.get(t["name"], {})
            desc = spec.get("description", f"Hand off to {t['handoff_to']}")
            input_type = _handoff_input_type(spec) if spec else None
            target = t["handoff_to"]
            register_handoff_tool_names({target: t["name"]})
            if input_type is not None:
                # the SDK requires on_handoff to take exactly (context, input),
                # so bind the target via a factory rather than a default arg
                def _make_on_handoff(handoff_target: str) -> Callable[[Any, Any], None]:
                    def _on_handoff(ctx: Any, data: Any) -> None:
                        # history already carries the tool args for the next agent;
                        # stash on context for harness/debug use.
                        payload = data.model_dump() if hasattr(data, "model_dump") else data
                        context = getattr(ctx, "context", None)
                        if isinstance(context, dict):
                            context["last_handoff"] = {"to": handoff_target, "input": payload}

                    return _on_handoff

                handoffs.append(
                    realtime_handoff(
                        agents[target],
                        tool_name_override=t["name"],
                        tool_description_override=desc,
                        input_type=input_type,
                        on_handoff=_make_on_handoff(target),
                    )
                )
            else:
                handoffs.append(
                    realtime_handoff(
                        agents[target],
                        tool_name_override=t["name"],
                        tool_description_override=desc,
                    )
                )
        if handoffs:
            agents[entry["name"]].handoffs = handoffs

    return agents[blueprint["agents"][0]["name"]], agents


def backend_model() -> str:
    """Larger model the served LLM can hand tool use to (Baseten `x_delegation`), or ""."""
    return os.environ.get("REALTIME_BACKEND_MODEL", "").strip()


class DelegatingRealtimeModel(OpenAIRealtimeWebSocketModel):
    """Adds the vendor's session fields, which the SDK cannot express, to each `session.update`
    that sets an agent up (not the tracing-only one the SDK sends next).

    Either model can call a tool. The backend speaks on its own once it has the result; the
    served model waits for `response.create`. Only the served model's responses carry usage,
    and its `response.done` can land before or after the tool result goes out."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._awaiting_result: set[str] = set()  # served-model calls, result not sent yet
        self._awaiting_done: set[str] = set()  # results sent before their response.done

    async def _send_raw_message(self, event: Any) -> None:
        if event.type != "session.update":
            return await super()._send_raw_message(event)
        assert self._websocket is not None, "Not connected"
        payload = event.model_dump(mode="json", exclude_unset=True)
        if "instructions" in payload["session"]:
            with_backend(payload["session"])
        await self._websocket.send(json.dumps(payload))

    async def _send_tool_output(self, event: Any) -> None:
        call_id = event.tool_call.call_id
        ask = call_id in self._awaiting_result
        self._awaiting_result.discard(call_id)
        if not ask:
            self._awaiting_done.add(call_id)
        await super()._send_tool_output(dataclasses.replace(event, start_response=ask))

    async def _handle_ws_event(self, event: dict[str, Any]) -> None:
        await super()._handle_ws_event(event)
        if event.get("type") != "response.done":
            return
        response = event.get("response") or {}
        calls = {
            i.get("call_id") for i in response.get("output") or [] if i.get("type") == "function_call"
        }
        answered = calls & self._awaiting_done
        self._awaiting_done -= calls
        if response.get("usage"):
            self._awaiting_result |= calls - answered
            if answered:
                await self.send_event(
                    RealtimeModelSendRawMessage(message={"type": "response.create"})
                )


def with_backend(session: dict[str, Any]) -> None:
    session.update(
        temperature=0.0,
        max_output_tokens=1024,
        chat_template_kwargs={"enable_thinking": False},
        x_backchannel=False,
        x_delegation={
            "model": backend_model(),
            "api_key": os.environ.get(os.environ.get("REALTIME_API_KEY_ENV", ""), ""),
            "reasoning_effort": os.environ.get("REALTIME_BACKEND_EFFORT") or "medium",
            "max_tokens": int(os.environ.get("REALTIME_BACKEND_MAX_TOKENS") or 4096),
        },
    )
    audio_in = (session.get("audio") or {}).get("input")
    if audio_in:
        audio_in["transcription"] = {"model": "default"}
        if audio_in.get("turn_detection"):
            audio_in["turn_detection"]["prefix_padding_ms"] = 300


def build_from_blueprint(industry_dir: str | Path, model: str) -> RealtimeRunner:
    start, _ = build_agents(industry_dir)
    industry_name = Path(industry_path(industry_dir)).name
    # Realtime session.tracing.workflow_name: ^[A-Za-z0-9_ -]+$
    workflow = f"mivas {industry_name} {model}".replace(".", "-").replace("/", " ")
    return RealtimeRunner(
        starting_agent=start,
        model=DelegatingRealtimeModel() if backend_model() else None,
        config={
            "model_settings": {
                "model_name": model,
                "audio": {
                    "input": {
                        "format": "pcm16",
                        # User audio → text for the instrumentor's prompt buffer.
                        "transcription": {"model": "gpt-4o-mini-transcribe"},
                        "turn_detection": {
                            "type": os.environ.get("REALTIME_TURN_DETECTION") or "semantic_vad",
                            "interrupt_response": True,
                        },
                    },
                    "output": {
                        "format": "pcm16",
                        "voice": os.environ.get("REALTIME_VOICE") or "ash",
                    },
                },
                "tool_choice": "auto",
                # Realtime API server-side traces → OpenAI dashboard.
                "tracing": {
                    "workflow_name": workflow,
                    "metadata": {
                        "mivas.industry": industry_name,
                        "mivas.model": model,
                    },
                },
            }
        },
    )


if __name__ == "__main__":
    from agents.tool_context import ToolContext

    async def _check() -> None:
        closed = False

        class FakeSession:
            async def close(self) -> None:
                nonlocal closed
                closed = True

        tool = _fn_tool(
            {
                "name": "end_call",
                "description": "end",
                "inputSchema": {
                    "type": "object",
                    "properties": {"reason": {"type": "string"}},
                    "required": ["reason"],
                },
            },
            session_tool=True,
        )
        tool_ctx: ToolContext[dict[str, Any]] = ToolContext(
            context={"session": FakeSession()},
            tool_name="end_call",
            tool_call_id="test",
            tool_arguments='{"reason": "done"}',
        )
        out = await tool.on_invoke_tool(tool_ctx, '{"reason": "done"}')
        await asyncio.sleep(END_CALL_CLOSE_DELAY_S + 0.05)
        assert out == '{"success": true}'
        assert closed

        # audio still arriving holds the hangup open; quiet releases it
        closed = False
        ctx = {"last_audio_at": time.monotonic() + END_CALL_CLOSE_DELAY_S}
        task = asyncio.create_task(_close_session_soon(FakeSession(), ctx))
        await asyncio.sleep(END_CALL_CLOSE_DELAY_S + 0.5)
        assert not closed, "hung up mid-goodbye"
        await task
        assert closed

        start, agents = build_agents("control-industry")
        assert any(t.name == "end_call" for t in start.tools)
        assert any(t.name == "schedule_appointment" for t in agents["scheduler"].tools)

        # the blueprint greeting must reach the starting agent only
        hc_start, hc_agents = build_agents("healthcare")
        line = json.loads(
            (industry_path("healthcare") / "agent_blueprint.json").read_text()
        )["greeting"]
        assert line in hc_start.instructions, "starting agent lost the greeting"
        assert all(
            line not in a.instructions for n, a in hc_agents.items() if n != hc_start.name
        ), "greeting leaked into a downstream stage"
        clock = today_clock_line("healthcare")
        assert clock in hc_start.instructions, "starting agent lost the pack clock"
        assert all(clock in a.instructions for a in hc_agents.values()), (
            "downstream agent lost the pack clock"
        )
        assert "August 19, 2026" in clock

        # every shipped industry builds without per-tool harness handlers
        for industry in ("healthcare", "legal", "customer-support"):
            ind_start, ind_agents = build_agents(industry)
            assert ind_agents, industry
        print(f"ok session tools start={start.name} agents={list(agents)}")

    asyncio.run(_check())
