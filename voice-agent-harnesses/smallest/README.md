# smallest

Smallest AI speech-to-speech harness.

| Folder | Model |
|---|---|
| `hydra/` (`smallest/hydra@v1.1`) | [Hydra](https://docs.smallest.ai/models/speech-to-speech/overview) `hydra-v1.1`, pinned in `hydra/variants.json` |

Shared builder: `harness.py`. Bridge: `hydra/adapters/chirp.py`. Tracing: `report.py`
(`BLUEJAY_SERVICE_NAME=mivas-smallest`, provider `smallest`).

## Wire contract

- One WebSocket per call: `wss://api.smallest.ai/waves/v1/s2s?model=hydra-v1.1&api_key=…`
  (the key is a query parameter; logs print the URL without it). JSON text frames only.
- `session.created` → one `session.configure` (instructions, voice, tools,
  `generate_initial_response: true`, `output_audio_sample_rate: 16000`). Audio sent before
  it is dropped by the server, so the bridge configures once the first CHIRP frame arrives.
- Audio: PCM16 16 kHz both ways (CHIRP's rate), so no resampling. Caller audio goes in as
  `input_audio_buffer.append` and is never gated. Reply audio arrives several times faster
  than realtime; a 20 ms pacer plays it out.
- Turn taking and barge-in are Hydra's: on `input_audio_buffer.speech_started` the bridge
  drops the queued reply (Hydra cancels its own response). Bluejay `speech.*` is trace only.
- Hydra sends the agent transcript (`response.output_audio_transcript.delta`, phrases with no
  leading space) but no caller transcript.

## Multi-agent

`session.configure` is one-shot: instructions and voice are frozen at handshake,
`session.update` accepts only `tools` (it rejects `instructions`), and text conversation
items are ignored, so a new session per agent could not be seeded with the earlier turns.
Handoffs therefore stay on the one socket:

- The opening instructions are a short note ("a transfer result names the new stage and
  carries its instructions") plus the entry stage's pack prompt with the pack clock, and the
  pack greeting when it has one.
- A handoff tool (`handoff: true`) sends `session.update` with the target stage's tools, then
  answers the call with `{"success": true, "transferred_to": <stage>, "instructions": <stage
  prompt>}` and `response.create`. History is the model's own audio context.
- Each stage advertises only its own tools; a call to a tool outside the current stage is
  refused.

## Tools

Industry tools → `POST {TOOL_SERVER_URL}/tools/{name}` with `X-Mivas-Call-Id`, result returned
verbatim as `function_call_output`. One `response.create` goes out ~200 ms after the last
output of a turn (Hydra's multi-tool debounce). `end_call` and the human-escalation session
tools hang up once the reply has played out.

## Cost

Hydra bills per session minute; `usage` tokens on `response.done` are traced but not priced.
The voice.call root carries `mivas.audio.duration_s` and `s2s-model-pricing.json`
`per_minute_pricing["hydra-v1.1"]` prices it.

## Run locally

```bash
uv run python voice-agent-harnesses/smallest/harness.py                      # self-check
uv run python voice-agent-harnesses/smallest/hydra/agent.py healthcare --check
uv run python industries/healthcare/tool_server.py                           # :8000
CHIRP_USER=mivas CHIRP_PASS=mivas uv run python voice-agent-harnesses/smallest/hydra/adapters/chirp.py --industry healthcare --port 8779
```

## Env

| var | use |
|---|---|
| `SMALLEST_API_KEY` | Smallest AI API key |
| `HYDRA_MODEL` | default `hydra-v1.1` |
| `HYDRA_VOICE` | default `aria` (a `hydra-v1.1` voice) |
| `HYDRA_WS_URL` | override the WebSocket base |
| `TOOL_SERVER_URL` | industry state API |
| `BLUEJAY_API_KEY` | OTel + `update-simulation-result` |
| `CHIRP_USER` / `CHIRP_PASS` / `CHIRP_PORT` | Bluejay websocket auth (local default port `8779`) |

Concurrency: one session per socket; the account's WebSocket pool caps parallel calls
(`server_full` + close 1013 above it; the bridge retries with jitter for up to 20 s).
