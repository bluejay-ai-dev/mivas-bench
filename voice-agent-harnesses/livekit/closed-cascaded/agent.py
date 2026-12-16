"""MIVAS LiveKit runtime — closed cascaded baseline:
AssemblyAI STT 3.7 Realtime Agent + GPT-6 Sol (low) + Cartesia Sonic 3.6.

Each leg calls its vendor directly: ASSEMBLYAI_API_KEY, OPENAI_API_KEY, CARTESIA_API_KEY.
AssemblyAI decides when the caller's turn ends; Silero only drives interruptions.

    python closed-cascaded/agent.py dev      # local worker, picks up Bluejay SIP dispatch
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[3] / ".env")
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=True)

from livekit.agents import AgentSession  # noqa: E402
from livekit.plugins import assemblyai, cartesia, openai, silero  # noqa: E402

import harness  # noqa: E402

AGENT_NAME = "mivas-livekit-closed-cascaded"
MODEL = "gpt-6-sol"


def build_session(_bp):
    return AgentSession(
        # The plugin ends a turn after 100 ms of silence, which cuts callers off at "Thanks."
        stt=assemblyai.STT(
            model="assemblyai-stt-3-7-realtime-agent", language_codes="en", min_turn_silence=400
        ),
        # Responses API: OpenAI rejects function tools + reasoning effort on chat completions.
        # store=False sends the full history each turn. Chaining on previous_response_id dies with
        # the socket on a zero-data-retention org, and an interruption closes the socket.
        llm=openai.responses.LLM(model=MODEL, reasoning={"effort": "low"}, store=False),
        tts=cartesia.TTS(model="sonic-3.6", voice="9626c31c-bec5-4cca-baa8-f8ba9e84c8bc"),
        vad=silero.VAD.load(),
        # The STT already waits for end of turn; LiveKit's 0.5 s on top would be dead air.
        turn_handling={"turn_detection": "stt", "endpointing": {"min_delay": 0.0}},
        # LiveKit defaults to 3; one user turn can chain several tools.
        max_tool_steps=16,
    )


if __name__ == "__main__":
    if "--check" in sys.argv:
        harness.load_blueprint()
        print("ok")
    else:
        harness.serve(
            AGENT_NAME,
            build_session=build_session,
            build_agent=lambda bp, hangup: harness.BlueprintAgent(bp, bp["start"], hangup),
            model=MODEL,
            greet="pack",
        )
