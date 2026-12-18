# Open cascaded baseline

An STT / LLM / TTS cascade built only from open-weights models:

| Leg | Model |
|---|---|
| STT | Nemotron 3.5 Transcribe |
| LLM | Nemotron 3.5 Super VL 120B A12B (NVFP4 + MTP) |
| TTS | Magpie Multilingual, voice `EN-US.Mia` |

The whole cascade is served by Baseten behind one OpenAI Realtime-compatible WebSocket, so this
runtime reuses the shared `openai/` harness (soft handoff via `session.update`) and only
repoints it. The optional GLM backend (`x_delegation`) is left off.

```bash
uv run python run.py --harness openai/realtime-open-cascaded --industry control-industry --check
```

| Env | Value |
|---|---|
| `BASETEN_OPEN_CASCADED_API_KEY` | secret |
| `REALTIME_URL` | the deployment's `/environments/production/websocket` URL |
| `REALTIME_AUTH_SCHEME` | `Api-Key` (not `Bearer`) |
| `REALTIME_TURN_DETECTION` | `server_vad`, the only mode served (450 ms silence) |
| `REALTIME_VOICE` | `Magpie-Multilingual.EN-US.Mia` |

- The deployment scales to zero after 15 idle minutes and a cold start can take 20 minutes. Open
  one session and wait for `session.created` before queuing calls.
- One replica, 32 concurrent LLM requests. Keep concurrent calls well under that.
- Usage is text tokens for the LLM leg only.
