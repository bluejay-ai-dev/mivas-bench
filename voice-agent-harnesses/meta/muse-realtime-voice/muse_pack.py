"""Industry pack → Muse Realtime Voice session shapes.

Muse Realtime Voice is a voice model that never calls tools itself. It hands work to
"the agent you already run" (client-side delegation), and that agent is a Muse
reasoning model running the pack's active stage:

  * voice instructions = the starting stage's prompt verbatim + a delegation policy.
    Fixed for the session: the API has no session.update.
  * backend instructions for stage S = S's prompt verbatim inside a voice-conversation
    wrapper. Tools = S's tools only.
  * a handoff swaps the backend stage and posts a role-change developer instruction to
    the voice model. The voice session, and so the conversation, is never restarted.

The mapping matches openai/gpt-live-1, the other voice + backend harness. The harness
adds only the pack clock and the rule that the voice model delegates instead of calling
tools. No pack policy is authored here.
"""

from __future__ import annotations

import json
import sys as _sys
from pathlib import Path as _Path

_runtime = _Path(__file__).resolve().parents[3] / "runtime"
if _runtime.is_dir() and str(_runtime) not in _sys.path:
    _sys.path.insert(0, str(_runtime))
from pack_clock import today_clock_line  # noqa: E402
import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]

# --- Prompt scaffolding, same wording as openai/gpt-live-1 --------------------

BACKEND_HEADER = """## Voice conversation context
You are helping an assistant in a live voice conversation. Transcripts
can contain mistakes, unfinished phrases, and later corrections. Use
the latest context and verified records. If a needed detail is still
unclear, ask for that detail instead of guessing.

## Task instructions
"""

BACKEND_FOOTER = """
## Return the result
Return a short, clear plain-text answer for the voice assistant.
Say what happened, whether the task is complete, and what comes next.
Use confirmed values. Do not invent a successful action.
Keep raw tool output, JSON, and Markdown out of the spoken summary."""

LIVE_TEMPLATE = """Delegation policy:
You do not call tools yourself; the backend does. Wherever the instructions above say to call or use a tool, delegate that request to the backend instead.
Backend tools:
{capabilities}

Delegate to the backend when:
- The request needs a backend capability or careful reasoning.
- A correction changes the work already requested.
- The instructions above say to call, use, or hand off to a tool.

Do not delegate to the backend when:
- You can answer from the conversation or a still-current result.
- You need a brief clarification to understand the request.

Delegate before giving an answer that depends on backend work.
Do not guess the result while waiting."""

HANDOFF_NOTICE = """Role change: the "{target}" stage now runs this call. The previous stage's instructions no longer apply. Follow the "{target}" stage instructions sent next, in {parts} parts. You still do not call tools yourself: wherever they say to call or use a tool, delegate that request to the backend.
Backend tools:
{capabilities}
Continue the conversation from where it is. The caller already spoke with the previous stage; do not greet again or restart."""


def _chunks(text: str, limit: int) -> list[str]:
    """Split on blank lines, then lines, then hard, so no piece exceeds ``limit``."""
    out: list[str] = []
    for block in text.split("\n\n"):
        pieces = [block] if len(block) <= limit else [
            ln[i:i + limit] for ln in block.split("\n") for i in range(0, max(len(ln), 1), limit)]
        for piece in pieces:
            sep = "\n\n" if piece is block else "\n"
            if out and len(out[-1]) + len(sep) + len(piece) <= limit:
                out[-1] += sep + piece
            else:
                out.append(piece)
    return out


def _first_sentence(text: str, limit: int = 160) -> str:
    head = text.strip().split("\n", 1)[0]
    for sep in (". ", "; "):
        if sep in head:
            head = head.split(sep, 1)[0] + "."
            break
    return head if len(head) <= limit else head[: limit - 1].rstrip() + "…"


def today_line(day: date | None = None) -> str:
    # Pack clock, not wall clock: seeds and deadlines pin the industry TODAY.
    return today_clock_line(today=day)


def industry_path(name: str | Path) -> Path:
    path = Path(name)
    if path.is_dir():
        return path.resolve()
    env_dir = os.environ.get("INDUSTRY_DIR", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir).resolve()
    return (REPO_ROOT / "industries" / name).resolve()


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    handoff_to: str | None = None
    session: bool = False

    @property
    def is_handoff(self) -> bool:
        return self.handoff_to is not None

    def responses_function(self) -> dict[str, Any]:
        params = dict(self.parameters or {"type": "object"})
        params.setdefault("type", "object")
        params.setdefault("properties", {})
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": params,
            # The pack marks optional fields by leaving them out of `required`; strict
            # schemas would make every field required and the model would invent values.
            "strict": False,
        }


@dataclass(frozen=True)
class Stage:
    name: str
    prompt: str
    tools: tuple[Tool, ...]
    # Optional pack-authored live (FEM) prompt for this stage: system-prompts/<name>.live.md.
    # When present it replaces the verbatim stage prompt in the live instructions.
    live_prompt: str | None = None

    def tool(self, name: str) -> Tool | None:
        return next((t for t in self.tools if t.name == name), None)

    def capabilities(self) -> str:
        """One capability per tool in the pack's own words, without tool names."""
        return "\n".join(f"- {_first_sentence(t.description)}" for t in self.tools) or "- (none)"

    def backend_instructions(self, clock: str) -> str:
        return f"{BACKEND_HEADER}{self.prompt.strip()}\n\n{clock}\n{BACKEND_FOOTER}"

    def responses_tools(self) -> list[dict[str, Any]]:
        return [t.responses_function() for t in self.tools]

    def handoff_notice(self, limit: int = 3000) -> list[str]:
        """The new stage's prompt for the voice model, as developer items of at most ``limit``
        chars each: the API caps one text item at 1,024 tokens and session instructions at
        16,384, so a stage prompt cannot ride in one item or all stages in the session."""
        head = f'"{self.name}" stage instructions, part {{i}} of {{n}}:\n'
        parts = _chunks((self.live_prompt or self.prompt).strip(), limit - len(head) - 8)
        notice = HANDOFF_NOTICE.format(
            target=self.name, parts=len(parts), capabilities=self.capabilities())
        return [notice] + [head.format(i=i, n=len(parts)) + p for i, p in enumerate(parts, 1)]


@dataclass(frozen=True)
class Pack:
    industry: str
    start: str
    greeting: str
    stages: dict[str, Stage] = field(default_factory=dict)

    def live_instructions(self, clock: str) -> str:
        start = self.stages[self.start]
        template = LIVE_TEMPLATE.format(capabilities=start.capabilities())
        return f"{(start.live_prompt or start.prompt).strip()}\n\n{template}\n\n{clock}"

    def delegation_instructions(self) -> str:
        """Meta's documented structure for ``session.delegation_instructions``."""
        return (
            "## Delegated Backend Capabilities\n\nThe backend can use these tools:\n"
            + self.stages[self.start].capabilities()
        )

    def speak_first_prompt(self) -> str:
        text = (
            "The call has just connected and the caller has not spoken yet. "
            "Greet the caller in English now, without waiting for them to speak, "
            "then pause and listen."
        )
        if self.greeting:
            text += f"\n\nSay this welcome verbatim: {self.greeting}"
        return text


def load_pack(industry: str | Path) -> Pack:
    industry_dir = industry_path(industry)
    blueprint = json.loads((industry_dir / "agent_blueprint.json").read_text())
    catalog = {
        t["name"]: t for t in json.loads((industry_dir / "tools.json").read_text())["tools"]
    }
    stages: dict[str, Stage] = {}
    for entry in blueprint["agents"]:
        tools: list[Tool] = []
        for ref in entry["tools"]:
            spec = catalog.get(ref["name"])
            if spec is None:
                raise KeyError(f"{industry_dir.name}: tool {ref['name']!r} missing from tools.json")
            tools.append(
                Tool(
                    name=spec["name"],
                    description=spec.get("description", spec["name"]),
                    parameters=spec.get("inputSchema") or {"type": "object"},
                    handoff_to=ref.get("handoff_to") if ref.get("handoff") else None,
                    session=bool(ref.get("session")),
                )
            )
        prompt_path = industry_dir / entry["system_prompt"]
        live_path = prompt_path.with_suffix(".live.md")
        stages[entry["name"]] = Stage(
            name=entry["name"],
            prompt=prompt_path.read_text(),
            tools=tuple(tools),
            live_prompt=live_path.read_text() if live_path.is_file() else None,
        )
    return Pack(
        industry=industry_dir.name,
        start=blueprint["agents"][0]["name"],
        greeting=str(blueprint.get("greeting") or "").strip(),
        stages=stages,
    )
