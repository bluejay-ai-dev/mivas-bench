"""Smallest AI Hydra harness: industry agent_blueprint.json over one Hydra WebSocket per call.

family/runtime = smallest/hydra. Docs: https://docs.smallest.ai/models/speech-to-speech/overview
`python agent.py <industry> --check` builds every stage offline.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from harness import MODEL, configure_event, demo, industry_path, load_blueprint, tool_names, ws_url  # noqa: E402

if __name__ == "__main__":
    industry = next((a for a in sys.argv[1:] if not a.startswith("-")), "control-industry")
    industry_dir = Path(os.environ.get("INDUSTRY_DIR", str(industry_path(industry))))
    if "--check" not in sys.argv:
        raise SystemExit("the CHIRP adapter runs calls: adapters/chirp.py")
    demo()
    bp = load_blueprint(industry_dir)
    cfg = configure_event(bp)["session"]
    per = {a: tool_names(bp, a) for a in bp["agents"]}
    print(f"ok {industry_dir.name} × smallest/hydra model={MODEL} start={bp['start']} "
          f"start_tools={[t['name'] for t in cfg['tools']]} per_agent={per} ws={ws_url()}")
