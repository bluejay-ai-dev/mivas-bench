"""With a backend model set, session.update carries it and tool results do not ask for a reply."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from agents.realtime import RealtimeModelSendToolOutput
from agents.realtime.model_events import RealtimeModelToolCallEvent
from agents.realtime.openai_realtime import OpenAIRealtimeWebSocketModel

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402

SETTINGS = {
    "model_name": "m",
    "instructions": "hi",
    "audio": {"input": {"format": "pcm16", "turn_detection": {"type": "server_vad"}}},
}


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


async def _drive(model: OpenAIRealtimeWebSocketModel) -> list[dict]:
    model._websocket = sock = FakeSocket()  # type: ignore[assignment]
    await model._update_session_config(SETTINGS)  # type: ignore[arg-type]
    await model._send_tracing_config({"workflow_name": "w"})
    call = RealtimeModelToolCallEvent(name="t", call_id="c1", arguments="{}")
    await model.send_event(RealtimeModelSendToolOutput(tool_call=call, output="{}", start_response=True))
    await asyncio.sleep(0.05)
    return sock.sent


def test_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REALTIME_BACKEND_MODEL", "zai-org/GLM-5.3-Fast")
    monkeypatch.setenv("REALTIME_API_KEY_ENV", "K")
    monkeypatch.setenv("K", "secret")
    sent = asyncio.run(_drive(harness.DelegatingRealtimeModel()))
    session = sent[0]["session"]
    assert session["x_delegation"] == {
        "model": "zai-org/GLM-5.3-Fast",
        "api_key": "secret",
        "reasoning_effort": "medium",
        "max_tokens": 4096,
    }
    assert session["temperature"] == 0.0 and session["max_output_tokens"] == 1024
    assert session["chat_template_kwargs"] == {"enable_thinking": False}
    assert session["instructions"] == "hi"
    assert session["audio"]["input"]["turn_detection"]["type"] == "server_vad"
    assert [m["type"] for m in sent] == [
        "session.update",
        "session.update",
        "conversation.item.create",
    ]
    assert "x_delegation" not in sent[1]["session"]


@pytest.mark.parametrize("done_first", [True, False])
@pytest.mark.parametrize(("usage", "asks"), [({"total_tokens": 1}, 1), (None, 0)])
def test_asks_for_a_reply_only_when_the_served_model_called(
    monkeypatch: pytest.MonkeyPatch, done_first: bool, usage: dict | None, asks: int
) -> None:
    monkeypatch.setenv("REALTIME_BACKEND_MODEL", "zai-org/GLM-5.3-Fast")

    async def drive() -> list[dict]:
        model = harness.DelegatingRealtimeModel()
        model._websocket = sock = FakeSocket()  # type: ignore[assignment]
        call = RealtimeModelToolCallEvent(name="t", call_id="c1", arguments="{}")
        done = {
            "type": "response.done",
            "event_id": "e",
            "response": {
                "id": "r",
                "usage": usage,
                "output": [{"type": "function_call", "call_id": "c1", "name": "t", "arguments": "{}"}],
            },
        }
        send = RealtimeModelSendToolOutput(tool_call=call, output="{}", start_response=True)
        if done_first:
            await model._handle_ws_event(done)
        await model.send_event(send)
        if not done_first:
            await model._handle_ws_event(done)
        await asyncio.sleep(0.05)
        return sock.sent

    assert [m["type"] for m in asyncio.run(drive())].count("response.create") == asks


def test_no_backend_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REALTIME_BACKEND_MODEL", raising=False)
    runner = harness.build_from_blueprint("control-industry", "m")
    assert type(runner._model) is OpenAIRealtimeWebSocketModel
    sent = asyncio.run(_drive(runner._model))
    assert "x_delegation" not in sent[0]["session"]
    assert sent[-1]["type"] == "response.create"
