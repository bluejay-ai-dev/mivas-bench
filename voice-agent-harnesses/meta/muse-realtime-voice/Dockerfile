# syntax=docker/dockerfile:1
# MIVAS image for meta/muse-realtime-voice.
# Build from repo root:
#   docker build -f voice-agent-harnesses/meta/muse-realtime-voice/Dockerfile \
#     --build-arg INDUSTRY=control-industry \
#     -t mivas-bench:meta-muse-realtime-voice-control-industry .
#
# Self-contained runtime: copies only this folder.

FROM python:3.12-slim

ARG INDUSTRY=control-industry

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /usr/local/bin/uv

ENV HARNESS=meta/muse-realtime-voice \
    INDUSTRY=${INDUSTRY} \
    APP_ROOT=/app \
    INDUSTRY_DIR=/app/industry \
    HARNESS_FAMILY=meta \
    HARNESS_RUNTIME=muse-realtime-voice \
    HARNESS_FAMILY_DIR=/app/harness \
    HARNESS_DIR=/app/harness/muse-realtime-voice \
    PYTHONPATH=/app/harness \
    MIVAS_DB_PATH=/data/industry.db \
    TOOL_SERVER_PORT=8000 \
    TOOL_SERVER_URL=http://127.0.0.1:8000 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1 \
    UV_COMPILE_BYTECODE=1 \
    BLUEJAY_SERVICE_NAME=mivas-meta-muse-realtime-voice \
    META_API_KEY="" \
    MUSE_BACKEND_MODEL=muse-ember-1.1 \
    CHIRP_PORT=8765 \
    CHIRP_USER="" \
    CHIRP_PASS="" \
    BLUEJAY_API_KEY="" \
    BLUEJAY_API_URL="" \
    BLUEJAY_OTLP_ENDPOINT=""

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY industries/${INDUSTRY}/requirements.txt /tmp/industry-requirements.txt
COPY voice-agent-harnesses/meta/muse-realtime-voice/requirements.txt /tmp/harness-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system \
      -r /tmp/industry-requirements.txt \
      -r /tmp/harness-requirements.txt

COPY industries/${INDUSTRY}/ /app/industry/
COPY voice-agent-harnesses/meta/muse-realtime-voice/ /app/harness/muse-realtime-voice/
COPY runtime/ /app/runtime/
RUN chmod +x /app/runtime/entrypoint.sh \
    && mkdir -p /data \
    && test -f "${HARNESS_DIR}/agent.py"

EXPOSE 8000 8765

CMD ["/app/runtime/entrypoint.sh"]
