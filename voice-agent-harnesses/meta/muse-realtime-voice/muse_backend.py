"""The agent behind the voice: a Muse reasoning model running the pack's active stage.

Stateless Responses API loop (``store: false`` with encrypted reasoning replay), so the
whole call is one ``input`` list that survives a handoff: only ``instructions`` and
``tools`` change with the stage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from typing import Any

import httpx

log = logging.getLogger("mivas.muse.backend")

BASE_URL = os.environ.get("META_BASE_URL", "https://api.meta.ai/v1").rstrip("/")
BACKEND_MODEL = os.environ.get("MUSE_BACKEND_MODEL", "muse-ember-1.1")
# Unset → field omitted, i.e. the model's own default.
REASONING_EFFORT = os.environ.get("MUSE_REASONING_EFFORT", "").strip()
# The API reserves the output limit against the tokens-per-minute quota when a request
# starts, so leaving it unset makes parallel calls hit 429 early.
MAX_OUTPUT_TOKENS = int(os.environ.get("MUSE_MAX_OUTPUT_TOKENS", "8192"))
ATTEMPTS = 4
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}


class BackendError(RuntimeError):
    pass


class Backend:
    def __init__(
        self,
        *,
        api_key: str,
        model: str = BACKEND_MODEL,
        effort: str = REASONING_EFFORT,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.model = model
        self.effort = effort
        self.input: list[dict[str, Any]] = []
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=10.0))
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def request(self, instructions: str, tools: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "model": self.model,
            "instructions": instructions,
            "input": self.input,
            "tools": tools,
            "tool_choice": "auto",
            "parallel_tool_calls": False,
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "store": False,
            "include": ["reasoning.encrypted_content"],
            **({"reasoning": {"effort": self.effort}} if self.effort else {}),
        }

    def add_user(self, text: str) -> None:
        self.input.append({"role": "user", "content": [{"type": "input_text", "text": text}]})

    def add_output(self, call_id: str, result: dict[str, Any]) -> None:
        self.input.append(
            {"type": "function_call_output", "call_id": call_id, "output": json.dumps(result)}
        )

    async def step(self, instructions: str, tools: list[dict[str, Any]]) -> dict[str, Any]:
        """One model call. Its output items join the history before this returns."""
        body = self.request(instructions, tools)
        for attempt in range(ATTEMPTS):
            last = attempt == ATTEMPTS - 1
            try:
                r = await self._client.post(f"{BASE_URL}/responses", json=body, headers=self._headers)
            except httpx.TransportError as e:
                if last:
                    raise BackendError(f"transport: {e!r}") from e
                wait = 0.5 * 2**attempt
            else:
                if r.status_code < 400:
                    break
                detail = r.text[:400]
                if last or r.status_code not in RETRY_STATUS:
                    raise BackendError(f"HTTP {r.status_code}: {detail}")
                log.warning("backend HTTP %s (%s/%s): %s", r.status_code, attempt + 1, ATTEMPTS, detail)
                wait = _retry_after(r) or 0.5 * 2**attempt
            await asyncio.sleep(wait + random.random() * 0.25)
        response = r.json()
        if response.get("status") == "failed":
            raise BackendError(f"response failed: {response.get('error')}")
        self.input.extend(_replayable(response.get("output") or []))
        return response

    async def aclose(self) -> None:
        await self._client.aclose()


def _retry_after(r: httpx.Response) -> float | None:
    try:
        # A caller is on the line: never sit out a full 60 s window.
        return min(float(r.headers["retry-after"]), 5.0)
    except (KeyError, ValueError):
        return None


def _replayable(output: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Output items as input items. The API rejects a reasoning item that is not followed
    by a message or a function call, which is what a cut-off response ends with."""
    items = [dict(i) for i in output if i.get("type") in ("reasoning", "message", "function_call")]
    while items and items[-1].get("type") == "reasoning":
        items.pop()
    for item in items:
        if item.get("type") == "reasoning":
            item.setdefault("summary", [])
    return items


def function_calls(response: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        i
        for i in response.get("output") or []
        if i.get("type") == "function_call" and i.get("status") in (None, "completed")
    ]


def output_text(response: dict[str, Any]) -> str:
    return " ".join(
        c.get("text", "")
        for i in response.get("output") or []
        if i.get("type") == "message"
        for c in i.get("content") or []
        if c.get("type") == "output_text"
    ).strip()
