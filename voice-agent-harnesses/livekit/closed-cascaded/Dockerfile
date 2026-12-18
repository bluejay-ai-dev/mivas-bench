# syntax=docker/dockerfile:1
# MIVAS image for livekit/closed-cascaded.
# Build from repo root:
#   docker build -f voice-agent-harnesses/livekit/closed-cascaded/Dockerfile \
#     --build-arg INDUSTRY=control-industry \
#     -t mivas-bench:livekit-closed-cascaded-control-industry .
#
# Copies the whole livekit/ tree (shared harness.py) and runs this runtime.

FROM python:3.12-slim

ARG INDUSTRY=control-industry

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /usr/local/bin/uv

ENV HARNESS=livekit/closed-cascaded \
    INDUSTRY=${INDUSTRY} \
    APP_ROOT=/app \
    INDUSTRY_DIR=/app/industry \
    HARNESS_FAMILY=livekit \
    HARNESS_RUNTIME=closed-cascaded \
    HARNESS_FAMILY_DIR=/app/harness \
    HARNESS_DIR=/app/harness/closed-cascaded \
    PYTHONPATH=/app/harness \
    MIVAS_DB_PATH=/data/industry.db \
    TOOL_SERVER_PORT=8000 \
    TOOL_SERVER_URL=http://127.0.0.1:8000 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1 \
    UV_COMPILE_BYTECODE=1 \
    BLUEJAY_SERVICE_NAME=mivas-livekit \
    LIVEKIT_URL="" \
    LIVEKIT_API_KEY="" \
    LIVEKIT_API_SECRET="" \
    OPENAI_API_KEY="" \
    ASSEMBLYAI_API_KEY="" \
    CARTESIA_API_KEY="" \
    BLUEJAY_API_KEY="" \
    BLUEJAY_API_URL="" \
    BLUEJAY_OTLP_ENDPOINT=""

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY industries/${INDUSTRY}/requirements.txt /tmp/industry-requirements.txt
COPY voice-agent-harnesses/livekit/requirements.txt /tmp/harness-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system \
      -r /tmp/industry-requirements.txt \
      -r /tmp/harness-requirements.txt \
      "livekit-agents[assemblyai,cartesia,openai,silero]==1.9.3"

COPY industries/${INDUSTRY}/ /app/industry/
COPY voice-agent-harnesses/livekit/ /app/harness/
COPY runtime/ /app/runtime/
RUN chmod +x /app/runtime/entrypoint.sh \
    && mkdir -p /data \
    && test -f "${HARNESS_DIR}/agent.py"

EXPOSE 8000 8765

CMD ["/app/runtime/entrypoint.sh"]
