"""muse-realtime-voice harness entry: offline --check of pack → session shapes."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from muse_backend import Backend  # noqa: E402
from muse_live import ITEM_MAX_CHARS, MODEL, AudioOut, VoiceSession  # noqa: E402
from muse_pack import industry_path, load_pack, today_line  # noqa: E402


async def _noop_tool(_n: str, _a: dict) -> dict:
    return {"success": True}


def check(industry: str | Path) -> None:
    pack = load_pack(industry)
    voice = VoiceSession(pack, api_key="check", audio=AudioOut(), run_tool=_noop_tool)
    cfg = voice.session_config()
    json.dumps(cfg)
    start = pack.stages[pack.start]
    assert start.prompt.strip() in cfg["instructions"] and today_line() in cfg["instructions"]
    # Documented caps: 16,384 tokens of instructions, 4,096 of delegation instructions.
    assert len(cfg["instructions"]) < 16_384 * 3, "voice instructions too long"
    assert len(cfg["delegation_instructions"]) < 4_096 * 3, "delegation instructions too long"
    assert len(pack.speak_first_prompt()) < ITEM_MAX_CHARS
    for name, stage in pack.stages.items():
        req = Backend(api_key="check").request(stage.backend_instructions(voice.clock), stage.responses_tools())
        json.dumps(req)
        assert {t["name"] for t in req["tools"]} == {t.name for t in stage.tools}
        assert all(len(x) <= ITEM_MAX_CHARS for x in stage.handoff_notice(ITEM_MAX_CHARS)), f"{name} handoff notice would be cut"
        if name != pack.start:
            assert stage.prompt.strip() not in cfg["instructions"], f"{name} prompt leaked into the voice prompt"
    print(
        f"ok {pack.industry} × {MODEL} start={pack.start} stages={list(pack.stages)} "
        f"backend={voice.backend.model} voice_prompt_chars={len(cfg['instructions'])}"
    )


if __name__ == "__main__":
    industry = next((a for a in sys.argv[1:] if not a.startswith("-")), "control-industry")
    if "--check" not in sys.argv:
        raise SystemExit("run adapters/chirp.py for a live bridge; agent.py only supports --check")
    check(Path(os.environ.get("INDUSTRY_DIR") or industry_path(industry)))
