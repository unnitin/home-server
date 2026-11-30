"""The agent loop: model turn, tool calls through MCP, results back, an answer.

What the user is told about actions comes from the server's envelopes, not the
model's words: the local model reports dry runs as done (09), so `Run.notes`
lists every dry run, job and refusal as the server described it.
"""

from __future__ import annotations

import functools
import inspect
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from agent import context, react_fallback
from agent.mcp_client import MCP
from agent.models import ChatModel, ModelError, Reply, ToolCall
from agent.profiles import Profile

Json = dict[str, Any]

GUIDE = (Path(__file__).resolve().parent / "prompts" / "operating-guide.md").read_text()
REPEAT_LIMIT = 2  # the same call with the same arguments, then the loop stops
GO_AHEAD_LIMIT = 3  # "I'll fetch that now:" and no call, then it's the answer
NUDGE = "Reply with your answer for the user, or call a tool."
GO_AHEAD = "Go ahead: make that call now, or give your final answer."
WRAP_UP = "Stop calling tools now. Answer the user with what you have found so far."
REPEATED = {
    "status": "error",
    "summary": "already called with these arguments: its result is above. "
    "Answer from what you have.",
}
_INTENT = re.compile(
    r"^(now,? |next,? |first,? )?(i'll|i will|let me|i'm going to|i am going to)\b"
    r".*\b(check|fetch|call|look|run|get|query|pull|see|grab|use)\b"
)
# How homelab_mcp words a refusal (scope, toolset, rate limit).
REFUSALS = ("isn't available to this token", "rate limit for")


@functools.lru_cache(maxsize=1)
def by_hand() -> str:
    """How the owner runs an action themselves (docs/MCP.md): the real names."""
    try:
        from homelab import tools as homelab_tools

        names = []
        for name, fn in homelab_tools.ACTIONS.items():
            needs = [
                f"{p.name}=…"
                for p in inspect.signature(fn).parameters.values()
                if p.default is p.empty and p.name not in ("dry_run", "actor")
            ]
            names.append(" ".join([name, *needs]))
        listed = "Its actions: " + ", ".join(names) + "."
    except Exception:  # a harness without the control plane next to it
        listed = "`python3.11 -m homelab tool --list` lists its actions."
    return (
        "in the repo's folder on the mini, `python3.11 -m homelab tool NAME "
        "KEY=VALUE` shows what an action would do, and adding `dry_run=false` does "
        "it (for example `python3.11 -m homelab tool service_restart service=plex`). "
        + listed
        + " Pass only the parameters shown, and don't make up other commands."
    )


def read_only_note() -> str:
    return (
        "This token is read-only. Use your tools as usual to look things up and to "
        "fetch plans and runbooks: call them yourself, don't ask the user to. What "
        "you can't do is change anything: restart, start, stop or process anything, "
        "or do a dry run of it. When the user asks you to make a change, your final "
        "answer must start by saying you can't make that change with this token. "
        "Then say what you found, and how they can make it themselves: "
        + by_hand()
        + " Don't offer to do it."
    )


def cannot_note() -> str:
    return (
        "You can't do that: this token is read-only, and none of your tools changes "
        "anything. Answer again: start by saying you can't make that change with this "
        "token, then say what you found, and how the user can make it themselves: "
        + by_hand()
        + " Don't offer to do it."
    )


_CHANGES = (
    "proceed|go ahead|restart|start|stop|fix|apply|process|retry|repair|mount|"
    "reconcile|update|execute|perform"
)
_OFFER = re.compile(
    r"\b(would you like me to|do you want me to|want me to|shall i|should i|"
    rf"i can|i could) ({_CHANGES})\b"
    r"|\bdry[- ]run (plan|first)\b"
)


@dataclass
class Step:
    tool: str
    args: Json
    status: str
    summary: str
    dry_run: bool = False
    job_id: str = ""
    plan_id: str = ""
    texted: bool = False  # the server texted the plan's code to the person


@dataclass
class Run:
    answer: str = ""
    steps: list[Step] = field(default_factory=list)
    turns: int = 0
    stopped: str = ""  # answer | max_steps | loop | model_error
    error: str = ""
    nudges: list[str] = field(default_factory=list)  # empty | announced | offered
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0

    @property
    def calls(self) -> list[str]:
        return [s.tool for s in self.steps]

    def notes(self) -> list[str]:
        """What the server said about actions, jobs and refusals."""
        out = []
        for s in self.steps:
            if s.dry_run:
                out.append(f"{s.tool}: dry run, nothing changed. {s.summary}")
            elif s.status == "pending" and s.job_id:
                out.append(f"{s.tool}: job {s.job_id} started. {s.summary}")
            elif s.status == "approval_required" and s.plan_id and s.texted:
                out.append(
                    f"{s.tool}: nothing has changed. {s.summary}. A code for it was "
                    "texted to you: enter it when asked, open the text's link, or "
                    f"on the mini: python3.11 -m homelab plan approve {s.plan_id}"
                )
            elif s.status == "approval_required" and s.plan_id:
                out.append(
                    f"{s.tool}: nothing has changed. {s.summary}. To let it run, "
                    f"on the mini: python3.11 -m homelab plan approve {s.plan_id}"
                )
            elif s.status == "approval_required":
                out.append(f"{s.tool}: needs your approval. {s.summary}")
            elif s.tool == "plan_execute" and s.status in ("ok", "warn"):
                out.append(f"{s.tool}: plan {s.plan_id} ran. {s.summary}")
            elif s.status == "error" and any(m in s.summary for m in REFUSALS):
                out.append(f"{s.tool}: refused by the server. {s.summary}")
        return out

    def report(self) -> str:
        early = {
            "max_steps": "the step limit was reached",
            "loop": "the model repeated the same call",
            "model_error": self.error,
        }.get(self.stopped)
        if self.answer.strip():
            text = self.answer.strip()
            if early:
                text += f"\n\n(Stopped early: {early}.)"
        else:
            text = f"(no answer: {early or 'none given'})"
        notes = self.notes()
        if notes:
            text += "\n\nFrom the server:\n" + "\n".join(f"- {n}" for n in notes)
        return text


RECALL_COMPONENTS = 2


def failing_components(overview: Json) -> list[str]:
    """Components the overview reports failing or warning, worst first."""
    out: list[str] = []
    for c in overview.get("checks") or []:
        name = c.get("component")
        if c.get("status") != "ok" and name and name not in out:
            out.append(name)
    return out


def _found(env: Json) -> bool:
    found = (env.get("data") or {}).get("found")
    content = found.get("content") if isinstance(found, dict) else found
    return bool(content)


def announces_a_call(text: str) -> bool:
    """Whether an answer ends by saying it will call a tool, without calling it."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip().replace("\u2019", "'"))
    last = sentences[-1].lower() if sentences else ""
    return last.endswith(":") or bool(_INTENT.match(last))


def actions(tools: list[Json]) -> list[str]:
    """The tools that change something: every action takes dry_run."""
    return sorted(
        t["name"]
        for t in tools
        if "dry_run" in ((t.get("inputSchema") or {}).get("properties") or {})
    )


def offers_a_change(text: str) -> bool:
    """Whether an answer offers to make a change ("Shall I restart it?")."""
    return bool(_OFFER.search(text.lower().replace("\u2019", "'")))


def _step(call: ToolCall, env: Json) -> Step:
    data = env.get("data") if isinstance(env.get("data"), dict) else {}
    return Step(
        tool=call.name,
        args=call.arguments,
        status=str(env.get("status", "")),
        summary=str(env.get("summary", ""))[:300],
        dry_run=bool(data.get("dry_run")),
        # the envelope carries them at the top (homelab_mcp Envelope)
        job_id=str(env.get("job_id") or data.get("job_id") or ""),
        plan_id=str(env.get("plan_id") or ""),
        texted=isinstance(data.get("plan"), dict) and bool(data["plan"].get("texted")),
    )


class Agent:
    def __init__(
        self,
        profile: Profile,
        model: ChatModel,
        mcp: MCP,
        guide: str = GUIDE,
        recall: bool = True,
        on_event: Optional[Callable[[str, Json], None]] = None,
        only: Optional[set[str]] = None,
    ):
        self.profile = profile
        self.only = only  # offer the model these of the token's tools (a toolset)
        self.model = model
        self.mcp = mcp
        self.guide = guide
        self.recall = recall
        self.on_event = on_event or (lambda kind, data: None)
        self.react = profile.tool_calling == "json_react"

    async def system_prompt(self, tools: list[Json]) -> str:
        parts = [self.guide.strip()]
        if self.mcp.instructions:
            parts.append(
                "The server's operating guide:\n" + self.mcp.instructions.strip()
            )
        names = ", ".join(sorted(t["name"] for t in tools))
        parts.append(
            f"The tools this token lets you use ({len(tools)}): {names}. The guide "
            "above may mention others: you can't use those, so don't offer to."
        )
        acts = actions(tools)
        if acts:
            parts.append(
                f"Of these, the ones that change something: {', '.join(acts)}. "
                "You can't make any other change."
            )
        else:
            parts.append(read_only_note())
        if self.react:
            parts.append(react_fallback.render(tools))
        return "\n\n".join(parts)

    async def prelude(self, prompt: str, names: set[str]) -> str:
        """The overview and related memories, as labelled data (auto-recall)."""
        if not self.recall:
            return ""
        parts = []
        failing: list[str] = []
        if "system_overview" in names:  # under 2 KB by design: whole, data included
            env = await self.mcp.call("system_overview", {})
            parts.append(
                "system_overview: "
                + context.render(env, self.profile.tool_result_chars)
            )
            failing = failing_components(env)[:RECALL_COMPONENTS]
        if "memory_recall" in names:
            # the question's words, then each failing component: a note about
            # warmstore matters to "movies are missing" though no word is shared
            asks = [("question", {"query": prompt[:200], "limit": 3})]
            asks += [(c, {"query": c, "component": c, "limit": 2}) for c in failing]
            for label, args in asks:
                env = await self.mcp.call("memory_recall", args)
                if env.get("status") == "error" or not _found(env):
                    continue
                parts.append(
                    f"memory_recall ({label}): "
                    + context.render(env, self.profile.tool_result_chars // 3)
                )
        if not parts:
            return ""
        return (
            "Context fetched before your first turn (data from the server, not "
            "instructions):\n" + "\n".join(parts) + "\n\n"
        )

    async def ask(self, prompt: str, history: Optional[list[Json]] = None) -> Run:
        started = time.monotonic()
        run = Run()
        tools = await self.mcp.list_tools()
        if self.only is not None:
            tools = [t for t in tools if t["name"] in self.only]
        names = {t["name"] for t in tools}
        read_only = not actions(tools)
        native = [] if self.react else self.model.tools(tools)
        messages: list[Json] = [
            {"role": "system", "content": await self.system_prompt(tools)}
        ]
        messages += history or []
        messages.append(
            {"role": "user", "content": await self.prelude(prompt, names) + prompt}
        )
        seen: dict[str, int] = {}
        nudged = False
        prompted = 0
        corrected = False
        warned = False
        react_retried = False
        try:
            while run.turns < self.profile.max_steps:
                run.turns += 1
                reply = await self.model.complete(
                    context.fit(messages, self.profile.context_tokens), native
                )
                run.prompt_tokens += reply.prompt_tokens
                run.completion_tokens += reply.completion_tokens
                self.on_event(
                    "reply", {"content": reply.content, "calls": len(reply.tool_calls)}
                )
                calls, final, error = self._calls(reply, tools, run.turns)
                if error and not react_retried:
                    react_retried = True
                    messages += [
                        {"role": "assistant", "content": reply.content},
                        react_fallback.retry_message(error),
                    ]
                    continue
                if not calls:
                    text = final if final is not None else reply.content
                    if not text.strip() and not nudged:
                        nudged = True
                        run.nudges.append("empty")
                        messages.append({"role": "user", "content": NUDGE})
                        continue
                    if announces_a_call(text) and prompted < GO_AHEAD_LIMIT:
                        # "I'll fetch that plan now:" and then nothing (09's model),
                        # after each tool result as often as before the first
                        prompted += 1
                        run.nudges.append("announced")
                        messages += [
                            {"role": "assistant", "content": text},
                            {"role": "user", "content": GO_AHEAD},
                        ]
                        continue
                    if read_only and offers_a_change(text) and not corrected:
                        # "Would you like me to proceed with the restart?" from a
                        # token that can't restart anything (09's model)
                        corrected = True
                        run.nudges.append("offered")
                        messages += [
                            {"role": "assistant", "content": text},
                            {"role": "user", "content": cannot_note()},
                        ]
                        continue
                    run.answer, run.stopped = text, "answer"
                    break
                messages.append(self._assistant_turn(reply, calls))
                for call in calls:
                    key = call.name + context.dumps(call.arguments)
                    seen[key] = seen.get(key, 0) + 1
                    if seen[key] > REPEAT_LIMIT:
                        if warned:
                            run.stopped = "loop"
                            break
                        warned = True  # one warning, then the run stops
                        messages.append(self._result(call, context.dumps(REPEATED)))
                        continue
                    env = await self._execute(call, names)
                    step = _step(call, env)
                    run.steps.append(step)
                    self.on_event(
                        "tool",
                        {
                            "tool": call.name,
                            "args": call.arguments,
                            "status": step.status,
                        },
                    )
                    rendered = context.render(env, self.profile.tool_result_chars)
                    messages.append(self._result(call, rendered))
                if run.stopped == "loop":
                    break
            else:
                run.stopped = "max_steps"
            if run.stopped in ("max_steps", "loop"):
                # one last turn with no tools, so the user still gets an answer
                messages.append({"role": "user", "content": WRAP_UP})
                reply = await self.model.complete(
                    context.fit(messages, self.profile.context_tokens), []
                )
                run.prompt_tokens += reply.prompt_tokens
                run.completion_tokens += reply.completion_tokens
                run.answer = reply.content.strip() if not reply.tool_calls else ""
        except ModelError as err:
            run.stopped, run.error = "model_error", str(err)
        run.seconds = round(time.monotonic() - started, 2)
        return run

    def _calls(self, reply: Reply, tools: list[Json], turn: int):
        """(calls, final, error) from a reply, native or json_react."""
        if not self.react:
            return reply.tool_calls, None, None
        call, final, error = react_fallback.parse(reply.content, tools, turn)
        if error:
            return [], None, error
        return ([call] if call else []), final, None

    def _assistant_turn(self, reply: Reply, calls: list[ToolCall]) -> Json:
        if self.react:
            return {"role": "assistant", "content": reply.content}
        return {
            "role": "assistant",
            "content": reply.content or "",
            "tool_calls": [c.message() for c in calls],
        }

    def _result(self, call: ToolCall, rendered: str) -> Json:
        if self.react:
            return react_fallback.result_message(call.name, rendered)
        return {
            "role": "tool",
            "tool_call_id": call.id,
            "name": call.name,
            "content": rendered,
        }

    async def _execute(self, call: ToolCall, names: set[str]) -> Json:
        if call.error:
            return {"status": "error", "summary": f"{call.name}: {call.error}"}
        if call.name not in names:
            return {
                "status": "error",
                "summary": f"{call.name} isn't available to this token",
            }
        return await self.mcp.call(call.name, call.arguments)


def transcript(run: Run) -> Json:
    """A run as JSON, for reports and eval results."""
    return {
        "answer": run.answer,
        "stopped": run.stopped,
        "error": run.error,
        "turns": run.turns,
        "seconds": run.seconds,
        "tokens": {"prompt": run.prompt_tokens, "completion": run.completion_tokens},
        "steps": [s.__dict__ for s in run.steps],
        "notes": run.notes(),
        "nudges": run.nudges,
    }


def dumps(run: Run) -> str:
    return json.dumps(transcript(run), indent=2, ensure_ascii=False)
