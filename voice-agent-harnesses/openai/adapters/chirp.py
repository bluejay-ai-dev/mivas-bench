"""CHIRP (16 kHz pcm_s16le) ↔ OpenAI Realtime (24 kHz).

Tracing: Realtime session events are proxied through ``report.RealtimeEventTracer``
into a LangSmith-shaped Bluejay OTel ``realtime_session`` → ``turn`` tree
(user_message / model / tools). Turn boundaries come from OpenAI's own events, so
CHIRP ``speech.*`` frames are not traced here.
"""

from __future__ import annotations

import argparse
import audioop
import asyncio
import base64
import contextlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

from agents.realtime import RealtimeModelSendRawMessage
from websockets.asyncio.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "runtime"))  # repo runtime/ when not in-pod
from chirp_health import process_request as _health  # noqa: E402
from harness import backend_model, build_from_blueprint, industry_path, log_ws_accept, set_call_id  # noqa: E402
from report import traced_run  # noqa: E402

W, R_IN, R_OUT = 2, 16_000, 24_000


def _auth() -> str | None:
    u, p = os.environ.get("CHIRP_USER", "").strip(), os.environ.get("CHIRP_PASS", "").strip()
    return f"Basic {base64.b64encode(f'{u}:{p}'.encode()).decode()}" if u and p else None


def _event(t: str, data: dict) -> str:
    return json.dumps(
        {"type": t, "id": str(uuid.uuid4()), "ts_ms": int(time.time() * 1000), "data": data},
        separators=(",", ":"),
    )


def _simulation_result_id(ws) -> str | None:
    """Bluejay sends this on the CHIRP WebSocket upgrade request."""
    headers = getattr(getattr(ws, "request", None), "headers", None)
    if headers is None:
        return None
    val = headers.get("X-Simulation-Result-Id") or headers.get("x-simulation-result-id")
    return str(val) if val else None


# Makes the agent open the call: `semantic_vad` only responds to caller audio, so a
# digital human with `speaks_first: false` deadlocks both sides into silence. Bare, with
# no conversation item, so the greeting comes from the agent's own instructions and no
# phantom user item / `customer.speech` span lands in the trace. A raw message the SDK
# can't validate is dropped with a log line, not an error — test_nudge_greeting.py is the
# check that this one still converts.
NUDGE_GREETING = RealtimeModelSendRawMessage(message={"type": "response.create"})

# One nudge is a race. `run()` returns before the Realtime socket is necessarily ready,
# and a raw message that arrives early is DROPPED with a log line rather than an error —
# so the agent never opens, the digital human (speaks_first: false) waits for a greeting
# that will not come, and the call sits at zero turns until something kills it. Serialised
# smoke tests hide this; at 20 concurrent sessions setup is slow enough that it bit 19 of
# 31 calls in run 230926. Re-nudge until the agent actually produces audio.
NUDGE_RETRY_DELAY_S = float(os.environ.get("MIVAS_NUDGE_RETRY_DELAY_S", "3"))
NUDGE_MAX_ATTEMPTS = int(os.environ.get("MIVAS_NUDGE_MAX_ATTEMPTS", "5"))
# Audio the model emits before `outbound()` is draining the event stream is lost,
# so nudging too early truncates the greeting's head — run 244543 opened calls on
# "With." / "You with.". Wait for the consumer, then let the media path settle.
NUDGE_INITIAL_DELAY_S = float(os.environ.get("MIVAS_NUDGE_INITIAL_DELAY_S", "1.0"))


async def _nudge_until_open(session, opened: asyncio.Event, draining: asyncio.Event) -> None:
    """Re-send the opening nudge until the agent speaks (or attempts run out)."""
    await draining.wait()
    await asyncio.sleep(NUDGE_INITIAL_DELAY_S)
    for _ in range(NUDGE_MAX_ATTEMPTS):
        if opened.is_set() or getattr(session, "_closed", False):
            return
        with contextlib.suppress(Exception):
            await session.model.send_event(NUDGE_GREETING)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(opened.wait(), timeout=NUDGE_RETRY_DELAY_S)
        if opened.is_set():
            return



def _is_unknown_tool(error) -> bool:
    msg = str(error.get("message") or "") if isinstance(error, dict) else ""
    return msg.startswith("Tool ") and msg.endswith(" not found")


def _model_config(workflow: str, sim_id: str | None) -> dict | None:
    """Per-session model config. REALTIME_URL / REALTIME_API_KEY_ENV point an
    OpenAI-Realtime-compatible vendor (Fish Audio, Baseten) at its own endpoint and key;
    REALTIME_AUTH_SCHEME replaces `Bearer` when the vendor wants another scheme."""
    cfg: dict = {}
    if os.environ.get("REALTIME_URL"):
        cfg["url"] = os.environ["REALTIME_URL"]
    key_env = os.environ.get("REALTIME_API_KEY_ENV")
    if key_env and os.environ.get(key_env):
        cfg["api_key"] = os.environ[key_env]
        if scheme := os.environ.get("REALTIME_AUTH_SCHEME"):
            # explicit headers replace the SDK's default Bearer header
            cfg["headers"] = {"Authorization": f"{scheme} {os.environ[key_env]}"}
    if sim_id:
        cfg["initial_model_settings"] = {
            "tracing": {
                "workflow_name": workflow,
                "group_id": str(sim_id),
                "metadata": {"bluejay.simulation_result_id": str(sim_id)},
            }
        }
    return cfg or None


async def _bridge(ws, model: str, industry: str) -> None:
    industry_dir = industry_path(industry)
    # Must match Realtime tracing.workflow_name pattern ^[A-Za-z0-9_ -]+$
    workflow = f"mivas {Path(industry_dir).name} {model}".replace(".", "-").replace("/", " ")
    sim_id = _simulation_result_id(ws)
    resolved = set_call_id(sim_id)
    log_ws_accept(resolved)
    async with traced_run(workflow, simulation_result_id=sim_id, model=model) as tracer:
        ctx: dict = {}
        up = down = None
        utt: str | None = None
        async with await build_from_blueprint(industry_dir, model).run(
            context=ctx,
            model_config=_model_config(workflow, sim_id),
        ) as session:
            ctx["session"] = session
            events = tracer.wrap(session) if tracer is not None else session
            opened = asyncio.Event()
            draining = asyncio.Event()

            async def inbound() -> None:
                nonlocal up
                try:
                    async for msg in ws:
                        if getattr(session, "_closed", False):
                            break
                        if isinstance(msg, bytes) and msg:
                            pcm, up = audioop.ratecv(msg, W, 1, R_IN, R_OUT, up)
                            if not pcm:
                                continue
                            try:
                                await session.send_audio(pcm)
                            except Exception as e:
                                if type(e).__name__.startswith("ConnectionClosed"):
                                    break
                                raise
                            continue
                        # CHIRP speech.* frames no longer drive tracing; turn spans
                        # come from OpenAI's input_audio_buffer.speech_started.
                finally:
                    if not getattr(session, "_closed", False):
                        asyncio.create_task(session.close())

            async def outbound() -> None:
                nonlocal down, utt
                draining.set()
                try:
                    async for event in events:
                        if event.type == "audio":
                            opened.set()
                            ctx["last_audio_at"] = time.monotonic()
                            if utt is None:
                                utt = f"u_{uuid.uuid4().hex[:12]}"
                                await ws.send(
                                    _event("speech.started", {"utterance_id": utt})
                                )
                            pcm, down = audioop.ratecv(
                                event.audio.data, W, 1, R_OUT, R_IN, down
                            )
                            if pcm:
                                await ws.send(pcm)
                        elif event.type in {"audio_end", "audio_interrupted"} and utt:
                            await ws.send(
                                _event("speech.completed", {"utterance_id": utt})
                            )
                            utt = None
                        elif (
                            event.type == "error"
                            and _is_unknown_tool(event.error)
                            and not backend_model()  # the delegating model asks when needed
                        ):
                            # The SDK returns "Tool X not found" to the model without
                            # asking for a response, which leaves the line silent.
                            await session.model.send_event(NUDGE_GREETING)
                finally:
                    if utt is not None:
                        with contextlib.suppress(Exception):
                            await ws.send(
                                _event("speech.completed", {"utterance_id": utt})
                            )
                        utt = None
                    with contextlib.suppress(Exception):
                        await ws.close(1000)

            tasks = [asyncio.create_task(inbound()), asyncio.create_task(outbound())]
            nudge_task = asyncio.create_task(_nudge_until_open(session, opened, draining))
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            opened.set()  # release the nudge watchdog before teardown
            nudge_task.cancel()
            await asyncio.gather(nudge_task, return_exceptions=True)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                if t.cancelled():
                    continue
                exc = t.exception()
                if isinstance(exc, BaseException) and not type(exc).__name__.startswith(
                    "ConnectionClosed"
                ):
                    raise exc


async def _handler(ws, model: str, industry: str) -> None:
    expected = _auth()
    if expected and ws.request.headers.get("Authorization") != expected:
        await ws.close(1008, "unauthorized")
        return
    try:
        await _bridge(ws, model, industry)
    except Exception as e:
        if type(e).__name__.startswith("ConnectionClosed"):
            return
        print(f"chirp bridge error: {type(e).__name__}: {e}", flush=True)
        raise


def main(model: str | None = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default=model or os.environ.get("OPENAI_REALTIME_MODEL"))
    p.add_argument("--industry", default=os.environ.get("INDUSTRY", "control-industry"))
    p.add_argument("--host", default=os.environ.get("CHIRP_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("CHIRP_PORT", "8765")))
    a = p.parse_args()
    key_env = os.environ.get("REALTIME_API_KEY_ENV") or "OPENAI_API_KEY"
    if not a.model or not os.environ.get(key_env):
        raise SystemExit(f"need --model/OPENAI_REALTIME_MODEL and {key_env}")
    print(f"ws↔OpenAI {a.model} × {a.industry} :{a.port} auth={bool(_auth())}", flush=True)

    async def run() -> None:
        async with serve(lambda ws: _handler(ws, a.model, a.industry), a.host, a.port, process_request=_health):
            await asyncio.Future()

    asyncio.run(run())


if __name__ == "__main__":
    main()
