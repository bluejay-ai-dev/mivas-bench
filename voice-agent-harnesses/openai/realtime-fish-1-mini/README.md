# Fish Realtime-1 Mini

Model: `realtime-1-mini` (Fish Audio, open-weight speech-to-speech, $1.20 per session hour).
Docs: https://docs.fish.audio/api-reference/endpoint/websocket/realtime

Fish serves the OpenAI Realtime GA protocol at `wss://api.fish.audio/v1/realtime`, so this
runtime reuses the shared `openai/` harness (OpenAI Agents SDK realtime, soft handoff via
`session.update`) and only repoints it: `REALTIME_URL` is the endpoint and
`REALTIME_API_KEY_ENV=FISH_API_KEY` names the env var holding the Bearer key.

From repo root:

```bash
uv run python run.py --harness openai/realtime-fish-1-mini --industry control-industry --check
```

Env: `FISH_API_KEY` (secret), `REALTIME_URL`, `REALTIME_API_KEY_ENV`, `OPENAI_REALTIME_MODEL=realtime-1-mini`.
Fish ignores `voice` (OpenAI names), `tracing` and the transcription model; audio is 24 kHz pcm16.
