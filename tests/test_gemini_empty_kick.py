"""gemini-live-1 sometimes answers a kick with an empty turn: kick once more."""

import os
import subprocess
import sys
from pathlib import Path

GEMINI = Path(__file__).resolve().parents[1] / "voice-agent-harnesses" / "gemini"

# own process: importing the agent patches the livekit plugin globally
CODE = """
import asyncio, importlib.util, sys
from types import SimpleNamespace as NS
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("agent38", sys.argv[1] + "/3.8-live/agent.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
RS, sent = m._lk_rt.RealtimeSession, []
m._orig_send = lambda self, e: sent.append(e.text)
m._orig_server_content = m._orig_tool_calls = lambda self, c: None
def content(text=None):
    return NS(turn_complete=not text, input_transcription=None, interaction_status=None,
              output_transcription=NS(text=text) if text else None)

class Fake:
    _current_generation, _msg_ch = None, NS(closed=False)
    _send_client_event = RS._send_client_event

async def kicked(then):
    rt = Fake(); sent.clear()
    m.harness.kick(NS(_activity=NS(_rt_session=rt)), "Speak.")
    then(rt); await asyncio.sleep(8)
    return len(sent)

async def main():
    n = await asyncio.gather(kicked(lambda rt: RS._handle_server_content(rt, content())))
    assert n == [2], n  # empty turn: once more, and only once
    assert await kicked(lambda rt: RS._handle_server_content(rt, content("Hi."))) == 1
    assert await kicked(lambda rt: RS._handle_tool_calls(rt, None)) == 1
asyncio.run(main())
"""


def test_empty_turn_after_a_kick_is_kicked_once_more():
    env = {**os.environ, "GEMINI_LIVE_MODEL": "gemini-live-1", "GEMINI_THINKING_LEVEL": "HIGH"}
    p = subprocess.run(
        [sys.executable, "-c", CODE, str(GEMINI)], env=env, capture_output=True, text=True
    )
    assert p.returncode == 0, p.stderr[-2000:]
