"""CHIRP (16 kHz pcm_s16le) ↔ Smallest AI Hydra (16 kHz PCM16 both ways).

One Hydra WebSocket per call, opened on the CHIRP accept. `session.configure` goes out
once the first caller frame arrives (Bluejay's media path is up), with
`generate_initial_response` so Hydra speaks the pack greeting first.

- Caller audio is always forwarded (Hydra's server VAD and turn detector need the silence
  too). Bluejay `speech.*` from CHIRP is tracing only.
- Hydra streams reply audio several times faster than realtime; a 20 ms pacer plays it
  out. Hydra's own `input_audio_buffer.speech_started` is the barge-in: the queued reply
  is dropped, as in Hydra's reference client.
- Function calls: run the tool, post `function_call_output`, then one `response.create`
  ~200 ms after the last output of the turn (Hydra's multi-tool debounce). A handoff
  first swaps the advertised tools with `session.update`.
- end_call / session tools: wait for the reply to finish and play out, then close.

Logs: HYDRA_CHIRP_LOG=full|audio|off (default full).
"""

from __future__ import annotations

import argparse
import asyncio
import audioop
import base64
import contextlib
import json
import os
import random
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from websockets.asyncio.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "runtime"))  # repo runtime/ when not in-pod
from chirp_health import process_request as _health  # noqa: E402
from harness import (  # noqa: E402
    END_CALL_CLOSE_DELAY_S,
    MODEL,
    call_session,
    configure_event,
    connect,
    function_call_output,
    industry_path,
    load_blueprint,
    run_tool,
    set_call_id,
    tools_update_event,
    ws_url,
)
from pcm import PcmPacer  # noqa: E402
from report import handle_event, traced_run  # noqa: E402

W = 2
MEDIA_WAIT_S = float(os.environ.get("HYDRA_MEDIA_WAIT_S", "3.0"))
RESPONSE_DEBOUNCE_S = float(os.environ.get("HYDRA_RESPONSE_DEBOUNCE_S", "0.2"))
CONNECT_RETRY_S = float(os.environ.get("HYDRA_CONNECT_RETRY_S", "20"))

_LOG_LEVEL = (os.environ.get("HYDRA_CHIRP_LOG") or "full").strip().lower()
_LOG_ON = _LOG_LEVEL not in {"0", "off", "false", "no"}
_LOG_AUDIO = _LOG_LEVEL in {"audio", "pcm", "all"}
_QUIET = {"response.output_audio.delta", "response.function_call_arguments.delta", "turn_detection.state"}


class _Log:
    def __init__(self) -> None:
        self.t0 = time.monotonic()

    def __call__(self, msg: str) -> None:
        if _LOG_ON:
            print(f"t+{int((time.monotonic() - self.t0) * 1000)}ms {msg}", flush=True)


def _auth() -> str | None:
    u, p = os.environ.get("CHIRP_USER", "").strip(), os.environ.get("CHIRP_PASS", "").strip()
    return f"Basic {base64.b64encode(f'{u}:{p}'.encode()).decode()}" if u and p else None


def _chirp_event(t: str, data: dict) -> str:
    return json.dumps(
        {"type": t, "id": str(uuid.uuid4()), "ts_ms": int(time.time() * 1000), "data": data},
        separators=(",", ":"),
    )


def _simulation_result_id(ws) -> str | None:
    headers = getattr(getattr(ws, "request", None), "headers", None)
    val = headers.get("X-Simulation-Result-Id") if headers is not None else None
    return str(val).strip() if val else None


async def _open_hydra(model: str, log: _Log):
    """Connect and wait for session.created; retry server_full (1013) with jitter."""
    deadline = time.monotonic() + CONNECT_RETRY_S
    attempt = 0
    while True:
        attempt += 1
        cm = connect(model)
        try:
            hydra = await cm.__aenter__()
            while True:
                ev = json.loads(await asyncio.wait_for(hydra.recv(), timeout=15))
                if ev.get("type") == "session.created":
                    log(f"hydra session.created id={ev.get('session_id')} attempt={attempt}")
                    return hydra, cm
                if ev.get("type") == "error":
                    raise RuntimeError(f"hydra {(ev.get('error') or {}).get('code')}: {(ev.get('error') or {}).get('message')}")
                log(f"hydra pre-session {ev.get('type')} {json.dumps(ev)[:200]}")
        except Exception as e:  # noqa: BLE001
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)
            if time.monotonic() > deadline:
                raise
            log(f"hydra connect retry {attempt}: {type(e).__name__}: {str(e)[:160]}")
            await asyncio.sleep(0.5 + random.random() * 1.5)


async def _bridge(ws, industry: str, model: str) -> None:
    log = _Log()
    bp = load_blueprint(industry)
    state: dict[str, Any] = {"agent": bp["start"]}
    sim_id = _simulation_result_id(ws)
    set_call_id(sim_id)
    log(f"chirp sim_result_id={sim_id} hydra={ws_url(model)} agents={list(bp['agents'])}")

    end = asyncio.Event()
    media_live = asyncio.Event()
    configured = asyncio.Event()
    stats = {"in": 0, "out": 0, "dropped": 0, "barge": 0, "responses": 0}

    workflow = f"mivas-{industry_path(industry).name}-{model}"
    async with traced_run(workflow, simulation_result_id=sim_id, model=model) as otel_root, call_session(sim_id):
        state["_otel_root"] = otel_root
        hydra, hydra_cm = await _open_hydra(model, log)
        try:
            agent_utt: dict[str, Any] = {"id": None}

            async def speech_start() -> None:
                if agent_utt["id"] is None:
                    agent_utt["id"] = f"u_{uuid.uuid4().hex[:12]}"
                    await ws.send(_chirp_event("speech.started", {"utterance_id": agent_utt["id"]}))

            async def speech_end(why: str) -> None:
                if agent_utt["id"] is not None:
                    uid, agent_utt["id"] = agent_utt["id"], None
                    with contextlib.suppress(Exception):
                        await ws.send(_chirp_event("speech.completed", {"utterance_id": uid}))
                    log(f"agent.speech END {uid} why={why}")

            async def paced_send(frame: bytes) -> None:
                await speech_start()
                stats["out"] += len(frame)
                await ws.send(frame)

            pacer = PcmPacer(paced_send)
            pacer_task = asyncio.create_task(pacer.run())

            turn: dict[str, Any] = {"text": [], "pending_tools": 0, "debounce": None, "hangup": False, "resp_open": False}

            async def send(ev: dict) -> None:
                with contextlib.suppress(Exception):
                    await hydra.send(json.dumps(ev))

            def schedule_response_create() -> None:
                if turn["debounce"] is not None:
                    turn["debounce"].cancel()

                async def fire() -> None:
                    await asyncio.sleep(RESPONSE_DEBOUNCE_S)
                    if turn["pending_tools"] == 0 and not end.is_set():
                        await send({"type": "response.create"})
                        log(f"response.create → {state['agent']}")

                turn["debounce"] = asyncio.create_task(fire())

            async def hang_up(why: str) -> None:
                # The reply that carried the tool call may still be streaming: wait for its
                # response.done, then for the pacer to play it out.
                for _ in range(100):
                    if not turn["resp_open"]:
                        break
                    await asyncio.sleep(0.1)
                await pacer.wait_until_idle()
                await asyncio.sleep(END_CALL_CLOSE_DELAY_S)
                log(f"hang up why={why}")
                end.set()
                with contextlib.suppress(Exception):
                    await hydra.close()
                with contextlib.suppress(Exception):
                    await ws.close(1000)

            async def on_function_call(ev: dict) -> None:
                name, call_id = ev.get("name") or "", ev.get("call_id") or uuid.uuid4().hex
                turn["pending_tools"] += 1
                try:
                    stage = state["agent"]
                    result, target, hangup = await run_tool(bp, state, name, ev.get("arguments") or "{}", call_id=call_id)
                    log(f"tool[{stage}] {name} args={str(ev.get('arguments'))[:200]} -> "
                        f"{json.dumps({k: v for k, v in result.items() if k != 'instructions'})[:300]}")
                    if target:
                        await send(tools_update_event(bp, target))
                        log(f"handoff {stage} → {target}")
                    if hangup:
                        turn["hangup"] = True
                        asyncio.create_task(hang_up(name))
                        return
                    await send(function_call_output(call_id, result))
                finally:
                    turn["pending_tools"] -= 1
                if not turn["hangup"]:
                    schedule_response_create()

            async def inbound() -> None:
                try:
                    async for msg in ws:
                        if end.is_set():
                            break
                        if isinstance(msg, bytes):
                            if not msg:
                                continue
                            media_live.set()
                            stats["in"] += len(msg)
                            if not configured.is_set():
                                continue  # Hydra drops audio before session.configure
                            await send({"type": "input_audio_buffer.append", "audio": base64.b64encode(msg).decode("ascii")})
                            continue
                        with contextlib.suppress(json.JSONDecodeError, AttributeError):
                            ev = json.loads(msg)
                            if ev.get("type") in {"speech.started", "speech.completed"}:
                                log(f"CHIRP {ev['type']} (trace only)")
                finally:
                    end.set()

            async def outbound() -> None:
                try:
                    async for raw in hydra:
                        if end.is_set():
                            break
                        ev = json.loads(raw)
                        et = ev.get("type")
                        handle_event(ev)
                        if et == "response.output_audio.delta":
                            pcm = base64.b64decode(ev.get("delta") or "")
                            if pcm:
                                pacer.push(pcm)
                                if _LOG_AUDIO:
                                    log(f"agent→chirp bytes={len(pcm)} rms={audioop.rms(pcm, W)}")
                            continue
                        if et == "response.output_audio_transcript.delta":
                            turn["text"].append((ev.get("delta") or "").strip())
                            continue
                        if et in _QUIET:
                            continue
                        if et == "session.configured":
                            s = ev.get("session") or {}
                            log(f"hydra configured voice={s.get('voice')} rate={s.get('output_audio_sample_rate')} "
                                f"tools={len(s.get('tools') or [])}")
                        elif et == "input_audio_buffer.speech_started":
                            # Hydra's VAD heard the caller: drop what is still queued, as the
                            # reference client does. Hydra cancels its own in-flight reply.
                            queued = len(pacer._buf)
                            if queued or agent_utt["id"] is not None:
                                stats["barge"] += 1
                                stats["dropped"] += queued
                                pacer.clear()
                                await speech_end("barge_in")
                            log(f"hydra speech_started at={ev.get('audio_start_ms')}ms dropped={queued}B")
                        elif et == "input_audio_buffer.speech_stopped":
                            log(f"hydra speech_stopped at={ev.get('audio_end_ms')}ms")
                        elif et == "response.created":
                            turn["resp_open"] = True
                            turn["text"] = []
                            stats["responses"] += 1
                        elif et == "response.done":
                            resp = ev.get("response") or {}
                            turn["resp_open"] = False
                            text = " ".join(t for t in turn["text"] if t)
                            log(f"agent[{state['agent']}] {resp.get('status')} "
                                f"{(resp.get('status_details') or {}).get('reason') or ''} "
                                f"usage={(resp.get('usage') or {}).get('total_tokens')} text={text[:300]!r}")
                            asyncio.create_task(_end_when_played())
                        elif et == "response.function_call_arguments.done":
                            asyncio.create_task(on_function_call(ev))
                        elif et == "conversation.item.done":
                            item = ev.get("item") or {}
                            if item.get("role") == "user" and item.get("status") == "incomplete":
                                log("hydra discarded user turn (incomplete)")
                        elif et == "session.updated":
                            log(f"hydra session.updated tools={len((ev.get('session') or {}).get('tools') or [])}")
                        elif et in {"error", "warning"}:
                            err = ev.get("error") or ev
                            log(f"hydra {et} code={err.get('code')} msg={str(err.get('message'))[:300]}")
                        elif et not in {"conversation.item.added", "response.output_audio.done", "conversation.item.done"}:
                            log(f"hydra {et}")
                finally:
                    end.set()

            async def _end_when_played() -> None:
                await pacer.wait_until_idle()
                if not turn["resp_open"]:
                    await speech_end("played")

            async def configure_when_live() -> None:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(media_live.wait(), timeout=MEDIA_WAIT_S)
                if end.is_set():
                    return
                await send(configure_event(bp))
                configured.set()
                log(f"session.configure sent media_live={media_live.is_set()} start={bp['start']}")

            tasks = [asyncio.create_task(inbound()), asyncio.create_task(outbound())]
            cfg_task = asyncio.create_task(configure_when_live())
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            end.set()
            cfg_task.cancel()
            pacer.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(pacer_task, timeout=5)
            await speech_end("close")
            log(f"CALL END stage={state['agent']} responses={stats['responses']} in={stats['in']}B "
                f"out={stats['out']}B barge={stats['barge']} dropped={stats['dropped']}B")
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                exc = None if t.cancelled() else t.exception()
                if exc is not None and not type(exc).__name__.startswith("ConnectionClosed"):
                    raise exc
        finally:
            with contextlib.suppress(Exception):
                await hydra_cm.__aexit__(None, None, None)


async def _handler(ws, industry: str, model: str) -> None:
    expected = _auth()
    if expected and ws.request.headers.get("Authorization") != expected:
        await ws.close(1008, "unauthorized")
        return
    try:
        await _bridge(ws, industry, model)
    except Exception as e:  # noqa: BLE001
        if type(e).__name__.startswith("ConnectionClosed"):
            return
        print(f"chirp bridge error: {type(e).__name__}: {e}", flush=True)
        with contextlib.suppress(Exception):
            await ws.close(1011, "bridge error")


def main(model: str | None = None) -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--industry", default=os.environ.get("INDUSTRY", "control-industry"))
    p.add_argument("--host", default=os.environ.get("CHIRP_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("CHIRP_PORT", "8779")))
    p.add_argument("--model", default=model or MODEL)
    a = p.parse_args()
    industry_path(a.industry)
    print(f"ws↔Hydra {a.model} × {a.industry} chirp=:{a.port} upstream={ws_url(a.model)} "
          f"auth={bool(_auth())} log={_LOG_LEVEL}", flush=True)

    async def run() -> None:
        async with serve(lambda ws: _handler(ws, a.industry, a.model), a.host, a.port,
                         process_request=_health, max_size=None):
            await asyncio.Future()

    asyncio.run(run())


if __name__ == "__main__":
    main()
