"""Optional tool fields must reach the model as optional, exactly as the pack's tools.json has them."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(Path(__file__).resolve().parent), str(ROOT)]

from harness import _tool_catalog, build_agents  # noqa: E402


@pytest.mark.parametrize("industry", ["healthcare", "legal", "customer-support"])
def test_required_fields_match_the_pack(industry: str) -> None:
    catalog = _tool_catalog(ROOT / "industries" / industry)
    _, agents = build_agents(ROOT / "industries" / industry)
    seen = 0
    for agent in agents.values():
        for tool in agent.tools:
            want = catalog[tool.name]["inputSchema"].get("required", [])
            assert tool.params_json_schema.get("required", []) == want, (agent.name, tool.name)
            seen += 1
    assert seen
