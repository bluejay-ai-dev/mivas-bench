"""Muse Realtime Voice (`muse-realtime-voice-1.0`) WebSocket session.

Wire contract: https://dev.meta.ai/docs/muse-realtime-voice. Transport-neutral: audio in
and out are raw 24 kHz PCM bytes; whoever owns the caller leg plugs in.

One session per call with client-side delegation:

  conversation.delegation.created → run the active stage on the backend (muse_backend.py),
      tools included, until it answers in text
  conversation.item.create(delegation_output) + response.create → the voice says it

A handoff is a backend stage swap plus a developer instruction, never a new session: the
API has no session.update, and a new session cannot delegate a request that arrives in
its preseeded history, so a reconnect would strand the caller's pending request.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from muse_backend import BACKEND_MODEL, Backend, BackendError, function_calls, output_text
from muse_pack import Pack, Stage, today_line

log = logging.getLogger("mivas.muse")

MODEL = "muse-realtime-voice-1.0"
VOICE_URL = os.environ.get("MUSE_VOICE_URL", "wss://api.meta.ai/v1/voice/realtime")
VOICE = os.environ.get("MUSE_VOICE", "jade")  # the API's default voice
SAMPLE_RATE = 24_000  # the only rate the API documents
ENDPOINTING_MS = int(os.environ.get("MUSE_ENDPOINTING_MS", "600"))  # the guide's value

OPEN_TIMEOUT_S = 30.0
MAX_STEPS = 20
# Text items are capped at 1,024 tokens and an oversized one is dropped whole, so the
# caller would hear nothing. ~3 chars/token keeps a safe margin.
ITEM_MAX_CHARS = 3000
# After end_call: how long to wait for the farewell to start, and for the whole goodbye.
END_CALL_GRACE_S = float(os.environ.get("MUSE_END_CALL_GRACE_S", "6"))
END_CALL_MAX_S = float(os.environ.get("MUSE_END_CALL_MAX_S", "30"))

ToolRunner = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass
class FunctionCall:
    call_id: str
    name: str
    arguments: dict[str, Any]
    response_id: str | None


@dataclass
class Line:
    role: str  # "user" | "assistant"
    text: str = ""
    start_ns: int = 0


class Observer:
    """No-op hooks. muse_tracing.Tracer implements them."""

    def session_started(self, session: dict[str, Any]) -> None: ...
    def utterance(self, role: str, text: str, start_ns: int, end_ns: int) -> None: ...
    def response_created(self, response_id: str, delegation_id: str | None) -> None: ...
    def response_done(self, response: dict[str, Any], delegation_id: str | None) -> None: ...
    def backend_text(self, response_id: str | None, text: str) -> None: ...
    def tool_start(self, call: FunctionCall) -> None: ...
    def tool_end(self, call: FunctionCall, result: dict[str, Any]) -> None: ...
    def handoff(self, from_stage: str, to_stage: str) -> None: ...
    def error(self, error: dict[str, Any]) -> None: ...
    def closed(self, reason: str, usage_seconds: float | None) -> None: ...


class AudioOut:
    """Where reply audio goes. The caller leg implements it."""

    def push(self, pcm: bytes) -> None: ...
    def clear(self) -> None: ...
    async def drained(self) -> None: ...


def _event(kind: str, **fields: Any) -> str:
    return json.dumps(
        {"event_id": f"evt_{uuid.uuid4().hex}", "type": kind, "message": {"type": kind, **fields}},
        separators=(",", ":"),
    )


class VoiceSession:
    def __init__(
        self,
        pack: Pack,
        *,
        api_key: str,
        audio: AudioOut,
        run_tool: ToolRunner,
        observer: Observer | None = None,
        backend: Backend | None = None,
        clock: str | None = None,
    ) -> None:
        self.pack = pack
        self.stage: Stage = pack.stages[pack.start]
        self.clock = clock or today_line()
        self.audio = audio
        self.run_tool = run_tool
        self.obs = observer or Observer()
        self.backend = backend or Backend(api_key=api_key)
        self._api_key = api_key
        self._ws: Any = None
        self._lines: list[Line] = []
        self._seen = 0  # lines already given to the backend
        self._by_item: dict[str, Line] = {}
        self._user: Line | None = None
        self._reply: Line | None = None
        self._dropping = False  # caller barged in: discard until the next response.created
        self._backend_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._ending = False
        self._hangup_started = False
        self._replies_started = 0
        self._reply_active = False
        self._closed = asyncio.Event()
        self._opened_mono = 0.0
        self.session_tag = str(uuid.uuid4())
        self.usage_seconds: float | None = None
        self.close_reason: str | None = None

    # ---- lifecycle ---------------------------------------------------------

    def session_config(self) -> dict[str, Any]:
        pcm = {"type": "audio/pcm", "rate": SAMPLE_RATE}
        return {
            "instructions": self.pack.live_instructions(self.clock),
            "audio": {
                "input": {
                    "format": pcm,
                    "turn_detection": {
                        "create_response": True,
                        "vad_settings": {"type": "native_vad", "endpointing_delay_ms": ENDPOINTING_MS},
                    },
                },
                "output": {"format": pcm, "voice": VOICE},
            },
            "delegation": {"type": "CLIENT"},
            "delegation_instructions": self.pack.delegation_instructions(),
        }

    async def open(self) -> None:
        """Connect, send the handshake, wait for ``session.created``."""
        self._ws = await connect(
            f"{VOICE_URL}?session_id={self.session_tag}",
            max_size=None,
            open_timeout=OPEN_TIMEOUT_S,
            ping_interval=20,
            ping_timeout=20,
        )
        self._opened_mono = time.monotonic()
        await self._ws.send(
            json.dumps(
                {
                    "model": MODEL,
                    "authorization": {"access_token": self._api_key},
                    "session": self.session_config(),
                }
            )
        )
        first = json.loads(await asyncio.wait_for(self._ws.recv(), OPEN_TIMEOUT_S))
        if first.get("type") != "session.created":
            raise RuntimeError(f"handshake failed: {json.dumps(first)[:500]}")
        session = (first.get("message") or {}).get("session") or {}
        self.obs.session_started({"id": self.session_tag, **session})
        log.info(
            "session.created tag=%s model=%s voice=%s stage=%s backend=%s effort=%s",
            self.session_tag, session.get("model"),
            ((session.get("audio") or {}).get("output") or {}).get("voice"),
            self.stage.name, self.backend.model, self.backend.effort or "default",
        )
        self._spawn(self._pump(), name="pump")

    async def speak_first(self) -> None:
        await self._instruct(self.pack.speak_first_prompt())
        await self._send("response.create")

    async def send_audio(self, pcm: bytes) -> None:
        if pcm and not self._closed.is_set():
            await self._send("input_audio_buffer.append", audio=base64.b64encode(pcm).decode("ascii"))

    async def wait_closed(self) -> None:
        await self._closed.wait()

    async def hang_up(self, reason: str) -> None:
        self._finish(reason)
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()

    async def aclose(self) -> None:
        await self.hang_up(self.close_reason or "harness")
        me = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not me]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._user is not None:
            self._end_user(self._user)
        if self._reply is not None:
            self._end_reply()
        await self.backend.aclose()

    def _finish(self, reason: str) -> None:
        if self._closed.is_set():
            return
        self.close_reason = reason
        if self._opened_mono:
            # Billed from the handshake until the socket closes; the API reports no usage.
            self.usage_seconds = round(time.monotonic() - self._opened_mono, 3)
        self.obs.closed(reason, self.usage_seconds)
        self._closed.set()

    def _spawn(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ---- sending -----------------------------------------------------------

    async def _send(self, kind: str, **fields: Any) -> None:
        with contextlib.suppress(ConnectionClosed):
            await self._ws.send(_event(kind, **fields))

    async def _instruct(self, text: str) -> None:
        """Developer instruction. Silent unless a response.create follows."""
        await self._send(
            "conversation.item.create",
            item={
                "type": "instruction",
                "role": "developer",
                "content": [{"type": "input_text", "text": text[:ITEM_MAX_CHARS]}],
            },
        )

    # ---- receiving ---------------------------------------------------------

    async def _pump(self) -> None:
        reason = "transport_closed"
        try:
            async for raw in self._ws:
                try:
                    await self._handle(json.loads(raw))
                except Exception:
                    log.exception("event handler failed")
        except ConnectionClosed:
            pass
        code = getattr(self._ws, "close_code", None)
        if code not in (None, 1000):
            reason = f"provider_closed_{code}"
            log.error("provider closed code=%s reason=%s", code, getattr(self._ws, "close_reason", ""))
        self._finish(reason)

    async def _handle(self, ev: dict[str, Any]) -> None:
        kind = ev.get("type") or ""
        m = ev.get("message") or {}
        if kind == "response.output_audio.delta":
            if not self._dropping:
                self.audio.push(base64.b64decode(m["delta"]))
        elif kind == "input_audio_buffer.speech_started":
            self._dropping = True
            self.audio.clear()
            self._user = self._new_line("user")
        elif kind == "conversation.item.input_audio_transcription.delta":
            self._user_line(m).text += m.get("delta") or ""
        elif kind == "conversation.item.input_audio_transcription.completed":
            line = self._user_line(m)
            line.text = m.get("transcript") or line.text
            self._end_user(line)
        elif kind == "response.created":
            self._dropping = False
            self._reply_active = True
            self._replies_started += 1
            self._reply = self._new_line("assistant")
        elif kind == "response.output_audio_transcript.delta":
            if self._reply is not None:
                self._reply.text += m.get("delta") or ""
        elif kind == "response.output_audio_transcript.done":
            if self._reply is not None and m.get("transcript"):
                self._reply.text = m["transcript"]
        elif kind == "response.done":
            self._reply_active = False
            status = m.get("status") or (m.get("response") or {}).get("status")
            if status not in (None, "completed", "cancelled"):
                log.warning("response.done status=%s %s", status, json.dumps(m)[:300])
            self._end_reply()
        elif kind == "conversation.delegation.created":
            log.info("delegation %s stage=%s", m.get("delegation_id"), self.stage.name)
            self._spawn(self._delegate(m["delegation_id"]), name="delegate")
        elif kind in ("error", "safety_violation"):
            err = m.get("error") or m
            self.obs.error(err if isinstance(err, dict) else {"message": str(err)})
            log.error("%s %s", kind, json.dumps(m)[:500])
        elif log.isEnabledFor(logging.DEBUG):
            log.debug("<- %s", json.dumps(ev)[:600])

    # ---- transcript --------------------------------------------------------

    def _new_line(self, role: str) -> Line:
        line = Line(role, start_ns=time.time_ns())
        self._lines.append(line)
        return line

    def _user_line(self, m: dict[str, Any]) -> Line:
        """A final transcript can land after the next turn has started, so match by item."""
        item = m.get("item_id")
        line = self._by_item.get(item) if item else None
        if line is None:
            line = self._user or self._new_line("user")
            self._user = line
            if item:
                self._by_item[item] = line
        return line

    def _end_user(self, line: Line) -> None:
        self.obs.utterance("user", line.text, line.start_ns, time.time_ns())
        if self._user is line:
            self._user = None

    def _end_reply(self) -> None:
        line, self._reply = self._reply, None
        if line is not None:
            self.obs.utterance("assistant", line.text, line.start_ns, time.time_ns())

    def _new_transcript(self) -> str:
        fresh, self._seen = self._lines[self._seen :], len(self._lines)
        said = [
            f"{'Caller' if x.role == 'user' else 'Voice assistant'}: {x.text.strip()}"
            for x in fresh
            if x.text.strip()
        ]
        return "\n".join(said) or "(nothing new was said)"

    # ---- delegation --------------------------------------------------------

    async def _delegate(self, delegation_id: str) -> None:
        # ponytail: one delegation at a time. A correction made while work is running is
        # handled by its own delegation next, not merged into the running one.
        async with self._backend_lock:
            try:
                text = await self._run_backend(delegation_id)
            except BackendError as e:
                log.error("backend failed: %s", e)
                self.obs.error({"type": "backend", "message": str(e)})
                text = "The request could not be completed because of a system error."
            replies_before = self._replies_started
            await self._send(
                "conversation.item.create",
                item={
                    "type": "commentary",
                    "role": "delegation_output",
                    "delegation_id": delegation_id,
                    "content": [{"type": "input_text", "text": text[:ITEM_MAX_CHARS]}],
                },
            )
            await self._send("response.create")
        if self._ending and not self._hangup_started:
            self._hangup_started = True
            self._spawn(self._hang_up_after_farewell(replies_before), name="hangup")

    async def _run_backend(self, delegation_id: str) -> str:
        self.backend.add_user("Conversation since the last update:\n" + self._new_transcript())
        for _ in range(MAX_STEPS):
            step_id = f"step_{uuid.uuid4().hex[:12]}"
            self.obs.response_created(step_id, delegation_id)
            response: dict[str, Any] = {"status": "failed", "error": "no response"}
            try:
                response = await self.backend.step(
                    self.stage.backend_instructions(self.clock), self.stage.responses_tools()
                )
                text = output_text(response)
                if text:
                    self.obs.backend_text(step_id, text)
            finally:
                self.obs.response_done({**response, "id": step_id}, delegation_id)
            calls = function_calls(response)
            if not calls:
                if not text:
                    log.warning("backend returned no text and no calls: %s", response.get("status"))
                return text or "There is no new information. Continue the conversation."
            handoff: str | None = None
            for item in calls:
                call = _parse(item, step_id)
                result, target = await self._execute(call)
                handoff = target or handoff
                self.backend.add_output(call.call_id, result)
            if handoff:
                await self._handoff(handoff)
        log.error("backend hit %s steps without an answer", MAX_STEPS)
        return "The request could not be completed."

    async def _execute(self, call: FunctionCall) -> tuple[dict[str, Any], str | None]:
        tool = self.stage.tool(call.name)
        target: str | None = None
        self.obs.tool_start(call)
        log.info("tool %s(%s) stage=%s", call.name, json.dumps(call.arguments), self.stage.name)
        try:
            if tool is None:
                result: dict[str, Any] = {"success": False, "error": f"unknown tool: {call.name}"}
            elif tool.is_handoff:
                target = tool.handoff_to
                result = {
                    "success": True,
                    "to_agent": target,
                    "note": (
                        f"Transfer complete. You are now the {target} stage and "
                        "your instructions have been replaced. The caller is still on the line "
                        "with the same request; continue it per your new instructions and "
                        "return what the voice assistant should say next."
                    ),
                }
            elif call.name == "end_call":
                result = {"success": True}
                self._ending = True
            else:
                result = await self.run_tool(call.name, call.arguments)
                self._ending = self._ending or tool.session
        except Exception as e:  # never leave a function call unanswered
            log.exception("tool %s failed", call.name)
            result = {"success": False, "error": f"{type(e).__name__}: {e}"}
        self.obs.tool_end(call, result)
        return result, target

    async def _handoff(self, target: str) -> None:
        prev, self.stage = self.stage, self.pack.stages[target]
        for item in self.stage.handoff_notice(ITEM_MAX_CHARS):
            await self._instruct(item)
        self.obs.handoff(prev.name, target)
        log.info("handoff %s → %s", prev.name, target)

    async def _hang_up_after_farewell(self, replies_before: int) -> None:
        """end_call → the voice speaks the backend's closing line → it plays out → close.

        A caller who talks over the goodbye cuts it off, so the call stays up until the
        voice has answered them."""
        now = time.monotonic
        deadline = now() + END_CALL_MAX_S
        quiet_since = now()
        while not self._closed.is_set() and now() < deadline:
            if self._reply_active:
                quiet_since = now()
            elif self._replies_started > replies_before and not self._dropping:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.audio.drained(), max(0.1, deadline - now()))
                await asyncio.sleep(0.3)  # a queued reply can start right behind this one
                if not self._reply_active and not self._dropping:
                    break
            elif now() - quiet_since > END_CALL_GRACE_S:
                log.warning("no farewell after end_call")
                break
            await asyncio.sleep(0.05)
        await self.hang_up("end_call")


def _parse(item: dict[str, Any], response_id: str) -> FunctionCall:
    try:
        args = json.loads(item.get("arguments") or "{}")
    except json.JSONDecodeError:
        args = {}
    return FunctionCall(
        item["call_id"], item.get("name") or "", args if isinstance(args, dict) else {}, response_id
    )


__all__ = ["MODEL", "BACKEND_MODEL", "SAMPLE_RATE", "AudioOut", "FunctionCall", "Observer", "VoiceSession"]
