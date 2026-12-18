"""Bluejay CHIRP ↔ Muse Realtime Voice. Everything Bluejay-specific lives here.

CHIRP: binary frames are PCM16 mono 16 kHz both ways; JSON ``speech.started`` /
``speech.completed`` frames bracket utterances. Muse speaks 24 kHz and sends a reply
faster than real time, so audio is resampled with kept state and paced out at playback
speed. Only Muse's own ``speech_started`` clears queued reply audio; Bluejay's speech
markers also fire on agent echo and are ignored. Caller audio is always forwarded.
"""

from __future__ import annotations

import argparse
import asyncio
import audioop
import base64
import contextlib
import json
import logging
import os
import sys
import time
import uuid
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from muse_backend import BACKEND_MODEL  # noqa: E402
from muse_live import MODEL, SAMPLE_RATE, AudioOut, VoiceSession  # noqa: E402
from muse_pack import load_pack  # noqa: E402
from muse_pcm import PcmPacer  # noqa: E402
from muse_tools import call_session, run_tool, set_call_id  # noqa: E402
from muse_tracing import Tracer, post_trace_ids, provider  # noqa: E402
import call_id as _call_id  # noqa: E402  (runtime/, on sys.path via muse_tools)
from chirp_health import process_request  # noqa: E402

log = logging.getLogger("mivas.muse.chirp")

CHIRP_RATE = 16_000
AUDIBLE_PEAK = 300
# The agent utterance marker closes after this much inaudible output.
UTTERANCE_QUIET_S = float(os.environ.get("MUSE_CHIRP_UTTERANCE_QUIET_S", "0.6"))


def _auth() -> str | None:
    u, p = os.environ.get("CHIRP_USER", "").strip(), os.environ.get("CHIRP_PASS", "").strip()
    return f"Basic {base64.b64encode(f'{u}:{p}'.encode()).decode()}" if u and p else None


def _simulation_result_id(ws) -> str | None:
    val = ws.request.headers.get("X-Simulation-Result-Id")
    return str(val).strip() if val else None


class _CallFilter(logging.Filter):
    """Stamp every record with the result id: calls overlap on one pod."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.call = _call_id.current() or "-"
        return True


class ChirpOut(AudioOut):
    """24 kHz reply audio → paced 16 kHz frames + utterance markers."""

    def __init__(self, ws) -> None:
        self.ws = ws
        self.accepted = time.monotonic()
        self.pacer = PcmPacer(self._emit)
        self.utt: str | None = None
        self.last_audible = 0.0
        self.bytes_out = 0
        self._rate_state = None

    def push(self, pcm: bytes) -> None:
        out, self._rate_state = audioop.ratecv(pcm, 2, 1, SAMPLE_RATE, CHIRP_RATE, self._rate_state)
        self.pacer.push(out)

    def clear(self) -> None:
        self.pacer.clear()

    async def drained(self) -> None:
        await self.pacer.wait_until_idle()

    async def _marker(self, kind: str, utterance: str) -> None:
        await self.ws.send(
            json.dumps(
                {"type": kind, "id": str(uuid.uuid4()), "ts_ms": int(time.time() * 1000),
                 "data": {"utterance_id": utterance}},
                separators=(",", ":"),
            )
        )

    async def _emit(self, frame: bytes) -> None:
        with contextlib.suppress(ConnectionClosed):
            if audioop.max(frame, 2) >= AUDIBLE_PEAK:
                self.last_audible = time.monotonic()
                if self.utt is None:
                    self.utt = f"u_{uuid.uuid4().hex[:12]}"
                    log.info("agent speech start +%dms", (self.last_audible - self.accepted) * 1000)
                    await self._marker("speech.started", self.utt)
            await self.ws.send(frame)
            self.bytes_out += len(frame)

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            if self.utt and time.monotonic() - self.last_audible >= UTTERANCE_QUIET_S:
                await self.end()

    async def end(self) -> None:
        if self.utt:
            utt, self.utt = self.utt, None
            with contextlib.suppress(Exception):
                await self._marker("speech.completed", utt)


async def _bridge(ws, industry: str) -> None:
    sim_id = _simulation_result_id(ws)
    set_call_id(sim_id)
    pack = load_pack(industry)
    tracer = Tracer(sim_id, model=MODEL, backend_model=BACKEND_MODEL) if provider() else None
    out = ChirpOut(ws)
    log.info("chirp accept sim=%s industry=%s", sim_id or "-", pack.industry)
    if tracer:
        tracer.open()
    voice = VoiceSession(
        pack, api_key=os.environ["META_API_KEY"], audio=out, run_tool=run_tool, observer=tracer
    )
    bytes_in = 0

    async def inbound() -> None:
        nonlocal bytes_in
        state = None
        with contextlib.suppress(ConnectionClosed):
            async for msg in ws:
                if isinstance(msg, bytes):
                    if not bytes_in:
                        log.info("first caller audio +%dms", (time.monotonic() - out.accepted) * 1000)
                    bytes_in += len(msg)
                    pcm, state = audioop.ratecv(msg, 2, 1, CHIRP_RATE, SAMPLE_RATE, state)
                    await voice.send_audio(pcm)
        await voice.hang_up("caller_hung_up")

    tasks: list[asyncio.Task] = []
    try:
        async with call_session(sim_id):
            await voice.open()
            await voice.speak_first()
            tasks = [asyncio.create_task(c) for c in (out.pacer.run(), out.watch(), inbound())]
            await voice.wait_closed()
            await out.end()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await voice.aclose()
        with contextlib.suppress(Exception):
            await ws.close(1000)
        log.info(
            "call done sim=%s session=%s reason=%s in=%dB out=%dB voice_seconds=%s",
            sim_id, voice.session_tag, voice.close_reason, bytes_in, out.bytes_out, voice.usage_seconds,
        )
        if tracer:
            tracer.close()
            if sim_id and tracer.trace_id:
                await post_trace_ids(sim_id, tracer.trace_id)


async def _handler(ws, industry: str) -> None:
    expected = _auth()
    if expected and ws.request.headers.get("Authorization") != expected:
        await ws.close(1008, "unauthorized")
        return
    if _simulation_result_id(ws) == "preflight":
        await ws.close(1000)  # upgrade probe: no provider session, no trace
        return
    try:
        await _bridge(ws, industry)
    except Exception:
        log.exception("bridge failed")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--industry", default=os.environ.get("INDUSTRY", "control-industry"))
    p.add_argument("--host", default=os.environ.get("CHIRP_HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("CHIRP_PORT", "8775")))
    p.add_argument("--model", default=MODEL, help="must name this runtime's model")
    a = p.parse_args()
    if a.model and a.model != MODEL:
        raise SystemExit(f"this runtime speaks {MODEL} only (got --model {a.model})")
    if not os.environ.get("META_API_KEY"):
        raise SystemExit("META_API_KEY required")
    logging.basicConfig(
        level=os.environ.get("MUSE_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(name)s %(levelname)s [%(call)s] %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    for handler in logging.getLogger().handlers:
        handler.addFilter(_CallFilter())
    log.info("chirp↔%s backend=%s × %s :%s auth=%s", MODEL, BACKEND_MODEL, a.industry, a.port, bool(_auth()))

    async def run() -> None:
        async with serve(
            lambda ws: _handler(ws, a.industry), a.host, a.port, max_size=None, process_request=process_request
        ):
            await asyncio.Future()

    asyncio.run(run())


if __name__ == "__main__":
    main()
