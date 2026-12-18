"""Open cascaded baseline (Nemotron 3.5 Transcribe + Super VL + Magpie, OpenAI Realtime protocol) — cross with any industry agent_blueprint.json."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import (  # noqa: E402
    TOOL_SERVER_URL,
    build_agents,
    build_from_blueprint as _build_from_blueprint,
    industry_path,
)
from report import traced_run  # noqa: E402

MODEL = "nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-NVFP4"


def build_from_blueprint(industry_dir: str | Path):
    """Harness-local wrapper so callers don't need to pass MODEL."""
    return _build_from_blueprint(industry_dir, MODEL)


async def run(industry: str = "control-industry") -> None:
    industry_dir = os.environ.get("INDUSTRY_DIR") or str(industry_path(industry))
    runner = build_from_blueprint(industry_dir)
    name = Path(industry_dir).name
    async with traced_run(f"mivas-{name}-{MODEL}", model=MODEL) as tracer:
        ctx: dict = {}
        async with await runner.run(context=ctx) as session:
            ctx["session"] = session
            events = tracer.wrap(session) if tracer is not None else session
            async for event in events:
                print(event.type)


if __name__ == "__main__":
    industry = next((a for a in sys.argv[1:] if not a.startswith("-")), "control-industry")
    industry_dir = Path(os.environ.get("INDUSTRY_DIR", str(industry_path(industry))))
    if "--check" in sys.argv:
        start, agents = build_agents(industry_dir)
        build_from_blueprint(industry_dir)
        print(
            f"ok {industry_dir.name} × {MODEL} start={start.name} "
            f"agents={list(agents)} tool_server={TOOL_SERVER_URL}"
        )
    else:
        asyncio.run(run(industry))
