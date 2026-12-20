"""A scripted model for harness tests: no model is ever called."""

from __future__ import annotations

from typing import Any, Callable, Union

from agent.models import Reply, ToolCall

Json = dict[str, Any]


Turn = Union[Reply, Callable[[list[Json]], Reply]]


class Scripted:
    """Plays the model: each turn is a Reply, or a function of the messages."""

    def __init__(self, *turns: Turn):
        self.turns = list(turns)
        self.seen: list[list[Json]] = []
        self.tool_lists: list[list[Json]] = []

    def tools(self, mcp_tools: list[Json]) -> list[Json]:
        from agent import schemas

        return schemas.function_tools(mcp_tools, "ollama")

    async def complete(self, messages: list[Json], tools: list[Json]) -> Reply:
        self.seen.append([dict(m) for m in messages])
        self.tool_lists.append(tools)
        if not self.turns:
            return Reply(content="(script ended)")
        turn = self.turns.pop(0)
        return turn(messages) if callable(turn) else turn


def call(name: str, n: int = 0, **args: Any) -> Reply:
    return Reply(tool_calls=[ToolCall(f"call_{n}", name, args)])


def say(text: str) -> Reply:
    return Reply(content=text)
