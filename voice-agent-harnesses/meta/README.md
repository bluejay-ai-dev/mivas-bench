# meta

Meta realtime voice harnesses. Each subfolder is one runtime.

| Folder | Model |
|---|---|
| `muse-realtime-voice/` | [`muse-realtime-voice-1.0`](https://dev.meta.ai/docs) voice session with a text backend |
| `muse-realtime-voice@ember-max` | backend `muse-ember-1.1` at `max` reasoning effort (`variants.json`) |

The voice model never calls tools itself. It delegates, and this harness answers (client-side delegation):

- `muse_live.py`: one websocket session per call. Each `conversation.delegation.created` runs the backend loop, and its answer goes back as a `delegation_output` item.
- `muse_backend.py`: stateless Responses API loop with the active stage's prompt and tools. Reasoning items are replayed encrypted.
- Handoffs swap the backend stage and send the voice model a role-change note, so call history stays.
- Industry tools → industry state API (`TOOL_SERVER_URL`); `end_call` is harness-local and hangs up after the farewell.
- Speak-first: pack greeting as a developer item, then `response.create`.
- Clock: pack `TODAY`, not the wall clock.
- Audio: Muse PCM 24 kHz ↔ CHIRP 16 kHz `pcm_s16le`, paced at playback speed.
- Tracing: `voice.call` carries connected seconds (`mivas.live.usage_seconds`), because the API reports no usage; each backend step is a `chat` span with tokens.

```bash
# META_API_KEY in root .env
uv run python run.py --harness meta/muse-realtime-voice@ember-max --industry control-industry --check
uv run pytest -q voice-agent-harnesses/meta/muse-realtime-voice
```

## Env

| var | use |
|---|---|
| `META_API_KEY` | Meta Model API key (voice session and backend) |
| `MUSE_BACKEND_MODEL` / `MUSE_REASONING_EFFORT` | backend model and effort (set by the variant) |
| `MUSE_MAX_OUTPUT_TOKENS` | per backend step, default 8192 |
| `MUSE_VOICE` | default `jade` |
| `MUSE_ENDPOINTING_MS` | 200, 400, 600 (default), 800 or 1000 |
| `TOOL_SERVER_URL` | industry state API |
| `CHIRP_USER` / `CHIRP_PASS` / `CHIRP_PORT` | Bluejay websocket auth (default port `8775`) |
