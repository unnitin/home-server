"""Context budget: how tool results reach the model, and compaction.

Every tool returns the same envelope (02), so an older result can shrink to
its status, summary, worst checks and hints without losing what it said.
"""

from __future__ import annotations

import json
from typing import Any

Json = dict[str, Any]

KEEP_FULL = 2  # the latest tool results stay whole
CHARS_PER_TOKEN = 4  # a rough count: good enough to stay inside a budget


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def summary_only(env: Json) -> Json:
    out: Json = {"status": env.get("status"), "summary": env.get("summary", "")}
    checks = [c for c in env.get("checks") or [] if c.get("status") != "ok"][:5]
    if checks:
        out["checks"] = checks
    if env.get("hints"):
        out["hints"] = list(env["hints"])[:3]
    data = env.get("data") or {}
    for key in ("dry_run", "job_id", "plan_id"):  # what the loop's notes rely on
        if key in data:
            out.setdefault("data", {})[key] = data[key]
    return out


def render(env: Json, limit: int) -> str:
    """The envelope as the model sees it, within `limit` characters."""
    text = dumps(env)
    if len(text) <= limit:
        return text
    short = summary_only(env)
    short[
        "data_omitted"
    ] = f"{len(text)} characters; ask for less (a component, a smaller limit)"
    text = dumps(short)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tokens(messages: list[Json]) -> int:
    return sum(len(dumps(m)) for m in messages) // CHARS_PER_TOKEN


def fit(messages: list[Json], budget: int) -> list[Json]:
    """Compact older tool results once the conversation passes 75% of budget."""
    if tokens(messages) <= budget * 0.75:
        return messages
    results = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    older = set(results[:-KEEP_FULL]) if len(results) > KEEP_FULL else set()
    out = []
    for i, m in enumerate(messages):
        if i in older:
            m = dict(m)
            try:
                m["content"] = dumps(summary_only(json.loads(m["content"])))
            except (json.JSONDecodeError, TypeError, AttributeError):
                m["content"] = str(m.get("content", ""))[:300]
        out.append(m)
    return out
