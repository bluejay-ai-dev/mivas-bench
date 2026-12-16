# syntax=docker/dockerfile:1
# MIVAS image for openai/realtime-fish-1-mini.
# Build from repo root:
#   docker build -f voice-agent-harnesses/openai/realtime-fish-1-mini/Dockerfile \
#     --build-arg INDUSTRY=control-industry \
#     -t mivas-bench:openai-realtime-fish-1-mini-control-industry .
#
# Copies the whole openai/ tree (shared harness.py) and runs this runtime.

FROM python:3.12-slim

ARG INDUSTRY=control-industry

COPY --from=ghcr.io/astral-sh/uv:0.9.26 /uv /usr/local/bin/uv

ENV HARNESS=openai/realtime-fish-1-mini \
    INDUSTRY=${INDUSTRY} \
    APP_ROOT=/app \
    INDUSTRY_DIR=/app/industry \
    HARNESS_FAMILY=openai \
    HARNESS_RUNTIME=realtime-fish-1-mini \
    HARNESS_FAMILY_DIR=/app/harness \
    HARNESS_DIR=/app/harness/realtime-fish-1-mini \
    PYTHONPATH=/app/harness \
    MIVAS_DB_PATH=/data/industry.db \
    TOOL_SERVER_PORT=8000 \
    TOOL_SERVER_URL=http://127.0.0.1:8000 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1 \
    UV_COMPILE_BYTECODE=1 \
    BLUEJAY_SERVICE_NAME=mivas-openai \
    OPENAI_API_KEY="" \
    FISH_API_KEY="" \
    REALTIME_URL="wss://api.fish.audio/v1/realtime?model=realtime-1-mini" \
    REALTIME_API_KEY_ENV=FISH_API_KEY \
    OPENAI_REALTIME_MODEL=realtime-1-mini \
    CHIRP_PORT=8766 \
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
COPY voice-agent-harnesses/openai/requirements.txt /tmp/harness-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv pip install --system \
      -r /tmp/industry-requirements.txt \
      -r /tmp/harness-requirements.txt

COPY industries/${INDUSTRY}/ /app/industry/
COPY voice-agent-harnesses/openai/ /app/harness/
COPY runtime/ /app/runtime/
RUN chmod +x /app/runtime/entrypoint.sh \
    && mkdir -p /data \
    && test -f "${HARNESS_DIR}/agent.py"

EXPOSE 8000 8765

CMD ["/app/runtime/entrypoint.sh"]
