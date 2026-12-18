"""Muse harness against a fake voice server and a fake Responses API (no network)."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx
import pytest
from websockets.asyncio.server import serve

sys.path.insert(0, str(Path(__file__).resolve().parent))
import muse_live  # noqa: E402
from muse_backend import Backend, BackendError, _replayable  # noqa: E402
from muse_live import AudioOut, Observer, VoiceSession  # noqa: E402
from muse_pack import REPO_ROOT, load_pack  # noqa: E402

CONTROL = REPO_ROOT / "industries" / "control-industry"


def _msg(text: str) -> dict:
    return {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}


def _call(call_id: str, name: str, args: dict | None = None) -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(args or {})}


def _backend(script: list, requests: list) -> Backend:
    def handler(req: httpx.Request) -> httpx.Response:
        requests.append(json.loads(req.content))
        step = script.pop(0)
        if isinstance(step, int):
            return httpx.Response(step, json={"error": {"message": "x"}}, headers={"retry-after": "0"})
        return httpx.Response(200, json={"status": "completed", "output": step, "usage": {"input_tokens": 5, "output_tokens": 2}})

    return Backend(api_key="k", model="m", effort="low", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


class Speaker(AudioOut):
    def __init__(self) -> None:
        self.pcm = b""
        self.cleared = 0

    def push(self, pcm: bytes) -> None:
        self.pcm += pcm

    def clear(self) -> None:
        self.cleared += 1


class Server:
    """Plays a caller: each entry is (caller text | None, delegate?)."""

    def __init__(self) -> None:
        self.handshake: dict = {}
        self.got: list[dict] = []
        self.ws = None

    async def run(self, ws) -> None:
        self.ws = ws
        self.handshake = json.loads(await ws.recv())
        await self.emit("session.created", session={"model": self.handshake["model"]})
        async for raw in ws:
            ev = json.loads(raw)
            assert ev["type"] == ev["message"]["type"] and ev["event_id"]
            self.got.append(ev["message"])
            if ev["type"] == "response.create":
                await self.reply("ok")

    async def emit(self, kind: str, **m) -> None:
        await self.ws.send(json.dumps({"event_id": "e", "type": kind, "message": {"type": kind, **m}}))

    async def reply(self, text: str) -> None:
        await self.emit("response.created")
        await self.emit("response.output_audio.delta", delta=base64.b64encode(b"\x01\x02" * 10).decode())
        await self.emit("response.output_audio_transcript.done", transcript=text)
        await self.emit("response.done", status="completed")

    async def caller(self, text: str, item: str, delegate: str | None) -> None:
        await self.emit("input_audio_buffer.speech_started")
        await self.emit("conversation.item.input_audio_transcription.delta", item_id=item, delta=text)
        if delegate:
            await self.emit("conversation.delegation.created", delegation_id=delegate)
        await self.emit("conversation.item.input_audio_transcription.completed", item_id=item, transcript=text)

    def results(self) -> list[dict]:
        return [m["item"] for m in self.got if m["type"] == "conversation.item.create" and m["item"]["role"] == "delegation_output"]

    def notes(self) -> list[str]:
        return [m["item"]["content"][0]["text"] for m in self.got if m["type"] == "conversation.item.create" and m["item"]["role"] == "developer"]


async def _until(cond, timeout: float = 3.0) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


def _run(monkeypatch, script: list, drive, observer: Observer | None = None, tools: list | None = None):
    requests: list = []
    tools = [] if tools is None else tools

    async def run_tool(name: str, args: dict) -> dict:
        tools.append((name, args))
        return {"success": True, "date": args.get("date")}

    async def go():
        srv, speaker = Server(), Speaker()
        async with serve(srv.run, "127.0.0.1", 0) as s:
            port = s.sockets[0].getsockname()[1]
            monkeypatch.setattr(muse_live, "VOICE_URL", f"ws://127.0.0.1:{port}")
            voice = VoiceSession(load_pack(CONTROL), api_key="key", audio=speaker, run_tool=run_tool,
                                 observer=observer, backend=_backend(script, requests))
            await voice.open()
            await voice.speak_first()
            await _until(lambda: speaker.pcm)
            await drive(srv, voice, speaker)
            await voice.aclose()
        return voice, srv, speaker, requests, tools

    return asyncio.run(go())


@pytest.mark.parametrize("industry", ["healthcare", "legal", "customer-support"])
def test_handoff_carries_the_whole_stage_script_within_item_limits(industry) -> None:
    for stage in load_pack(REPO_ROOT / "industries" / industry).stages.values():
        items = stage.handoff_notice(muse_live.ITEM_MAX_CHARS)
        assert all(len(x) <= muse_live.ITEM_MAX_CHARS for x in items), stage.name
        sent = "\n".join(items)
        missing = [ln for ln in stage.prompt.splitlines() if ln.strip() and ln.strip() not in sent]
        assert not missing, (stage.name, missing[:2])


def test_handshake_and_greeting(monkeypatch) -> None:
    async def drive(srv, voice, speaker): ...

    voice, srv, speaker, _, _ = _run(monkeypatch, [], drive)
    hs = srv.handshake
    assert hs["authorization"] == {"access_token": "key"}  # bare key, no Bearer
    assert hs["session"]["delegation"] == {"type": "CLIENT"}
    assert hs["session"]["delegation_instructions"].startswith("## Delegated Backend Capabilities")
    assert voice.pack.greeting in srv.notes()[0]
    assert [m["type"] for m in srv.got[:2]] == ["conversation.item.create", "response.create"]
    assert voice.usage_seconds and voice.usage_seconds > 0


def test_delegation_uses_the_live_transcript_then_hands_off_and_books(monkeypatch) -> None:
    script = [
        [{"type": "reasoning", "encrypted_content": "abc"}, _call("c1", "handoff_to_scheduler")],
        [_call("c2", "schedule_appointment", {"date": "12/21/2026"})],
        [_msg("Booked for December 21.")],
    ]

    async def drive(srv, voice, speaker):
        await srv.caller("Book me for December 21", "i1", "dlg_1")
        await _until(lambda: srv.results())

    voice, srv, _, requests, tools = _run(monkeypatch, script, drive)
    first, second, third = requests
    # the delegation arrives before the final transcript; the caller's words must still be there
    assert "Caller: Book me for December 21" in first["input"][0]["content"][0]["text"]
    assert {t["name"] for t in first["tools"]} == {"handoff_to_scheduler", "end_call"}
    assert {t["name"] for t in second["tools"]} == {"schedule_appointment", "end_call"}
    assert second["instructions"] != first["instructions"] and first["store"] is False
    assert [i.get("type", i.get("role")) for i in third["input"]] == [
        "user", "reasoning", "function_call", "function_call_output", "function_call", "function_call_output"]
    assert tools == [("schedule_appointment", {"date": "12/21/2026"})]  # the handoff never hits the tool server
    assert voice.stage.name == "scheduler" and any("scheduler" in n for n in srv.notes()[1:])
    # the voice model gets the new stage's own script, not just its tool list
    sent = "\n".join(srv.notes()[1:])
    assert all(ln.strip() in sent for ln in voice.stage.prompt.splitlines() if ln.strip())
    assert srv.results() == [{"type": "commentary", "role": "delegation_output", "delegation_id": "dlg_1",
                              "content": [{"type": "input_text", "text": "Booked for December 21."}]}]


def test_every_delegation_is_answered_in_order_and_only_new_speech_is_sent(monkeypatch) -> None:
    async def drive(srv, voice, speaker):
        await srv.caller("first", "i1", "dlg_1")
        await srv.caller("second", "i2", "dlg_2")
        await _until(lambda: len(srv.results()) == 2)

    _, srv, _, requests, _ = _run(monkeypatch, [[_msg("one")], [_msg("two")]], drive)
    assert [r["delegation_id"] for r in srv.results()] == ["dlg_1", "dlg_2"]
    assert requests[1]["input"][-1]["content"][0]["text"].count("first") == 0


def test_barge_in_drops_audio_until_the_next_reply(monkeypatch) -> None:
    async def drive(srv, voice, speaker):
        before = len(speaker.pcm)
        await srv.emit("input_audio_buffer.speech_started")
        await srv.emit("response.output_audio.delta", delta=base64.b64encode(b"\x05" * 20).decode())
        await _until(lambda: speaker.cleared)
        await asyncio.sleep(0.05)
        assert len(speaker.pcm) == before
        await srv.reply("again")
        await _until(lambda: len(speaker.pcm) > before)

    _run(monkeypatch, [], drive)


def test_end_call_hangs_up_after_the_farewell(monkeypatch) -> None:
    async def drive(srv, voice, speaker):
        await srv.caller("bye", "i1", "dlg_1")
        await asyncio.wait_for(voice.wait_closed(), 3)
        assert srv.results()[0]["content"][0]["text"] == "Goodbye."

    voice, _, _, _, tools = _run(monkeypatch, [[_call("c1", "end_call")], [_msg("Goodbye.")]], drive)
    assert voice.close_reason == "end_call" and tools == []


def test_talking_over_the_goodbye_does_not_hang_up_on_the_caller(monkeypatch) -> None:
    class Cut(Server):
        creates = 0

        async def reply(self, text: str) -> None:
            self.creates += 1
            if self.creates != 2:
                return await super().reply(text)
            await self.emit("response.created")  # the goodbye starts, the caller talks over it
            await self.emit("input_audio_buffer.speech_started")
            await self.emit("response.done", status="cancelled")

    monkeypatch.setattr(sys.modules[__name__], "Server", Cut)

    async def drive(srv, voice, speaker):
        await srv.caller("bye", "i1", "dlg_1")
        await _until(lambda: srv.creates == 2 and voice._dropping)
        await asyncio.sleep(0.6)
        assert not voice._closed.is_set()
        await srv.reply("We do not handle that. Goodbye.")  # the voice answers the caller
        await asyncio.wait_for(voice.wait_closed(), 3)

    voice, *_ = _run(monkeypatch, [[_call("c1", "end_call")], [_msg("Goodbye.")]], drive)
    assert voice.close_reason == "end_call"


def test_backend_failure_still_answers_the_caller(monkeypatch) -> None:
    errors: list = []

    class Obs(Observer):
        def error(self, error): errors.append(error)

    async def drive(srv, voice, speaker):
        await srv.caller("hi", "i1", "dlg_1")
        await _until(lambda: srv.results())

    _run(monkeypatch, [400], drive, observer=Obs())
    assert errors and errors[0]["type"] == "backend"


def test_backend_retries_rate_limits_but_not_bad_requests() -> None:
    async def go() -> None:
        requests: list = []
        b = _backend([429, [_msg("ok")]], requests)
        b.add_user("hi")
        assert (await b.step("i", []))["status"] == "completed" and len(requests) == 2
        with pytest.raises(BackendError, match="402"):
            await _backend([402], requests).step("i", [])
        assert len(requests) == 3

    asyncio.run(go())


def test_trailing_reasoning_is_not_replayed() -> None:
    assert _replayable([_msg("a"), {"type": "reasoning"}]) == [_msg("a")]
    assert _replayable([{"type": "reasoning"}, _msg("a")])[0]["summary"] == []


def test_tools_are_not_strict() -> None:
    for industry in ("control-industry", "healthcare", "legal", "customer-support"):
        for stage in load_pack(REPO_ROOT / "industries" / industry).stages.values():
            assert all(t["strict"] is False for t in stage.responses_tools())


def test_chirp_bridge_end_to_end(monkeypatch) -> None:
    """Bluejay side of the call: paced 16 kHz greeting with a marker, caller audio upsampled, clean hangup."""
    import importlib.util
    from types import SimpleNamespace

    from websockets.asyncio.client import connect

    spec = importlib.util.spec_from_file_location("muse_chirp", Path(__file__).parent / "adapters" / "chirp.py")
    chirp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chirp)
    for var in ("CHIRP_USER", "CHIRP_PASS", "BLUEJAY_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("META_API_KEY", "key")
    monkeypatch.setattr(chirp, "provider", lambda: None)
    tone = (b"\x00\x20" * 12 + b"\x00\xe0" * 12) * 500  # 0.5 s at 24 kHz, loud enough to be audible

    class Greeter(Server):
        async def reply(self, text: str) -> None:
            await self.emit("response.created")
            await self.emit("response.output_audio.delta", delta=base64.b64encode(tone).decode())
            await self.emit("response.done", status="completed")

    async def go() -> None:
        srv = Greeter()
        async with serve(srv.run, "127.0.0.1", 0) as muse, serve(
            lambda ws: chirp._handler(ws, "control-industry"), "127.0.0.1", 0
        ) as bridge:
            monkeypatch.setattr(muse_live, "VOICE_URL", f"ws://127.0.0.1:{muse.sockets[0].getsockname()[1]}")
            async with connect(f"ws://127.0.0.1:{bridge.sockets[0].getsockname()[1]}") as bluejay:
                audio, markers, t0 = 0, [], asyncio.get_running_loop().time()
                async with asyncio.timeout(5):
                    while "speech.completed" not in markers:
                        msg = await bluejay.recv()
                        if isinstance(msg, bytes):
                            audio += len(msg)
                        else:
                            markers.append(json.loads(msg)["type"])
                assert markers == ["speech.started", "speech.completed"]
                assert audio >= 15_500  # 0.5 s at 16 kHz, PCM16
                assert asyncio.get_running_loop().time() - t0 >= 0.4  # paced, not dumped
                await bluejay.send(b"\x00\x10" * 1600)  # 100 ms of caller audio at 16 kHz
                await _until(lambda: any(m["type"] == "input_audio_buffer.append" for m in srv.got))
            sent = next(m for m in srv.got if m["type"] == "input_audio_buffer.append")
            assert abs(len(base64.b64decode(sent["audio"])) - 4800) <= 4  # 100 ms at 24 kHz
            await asyncio.wait_for(srv.ws.wait_closed(), 3)  # hanging up closes the billed session

    asyncio.run(go())
