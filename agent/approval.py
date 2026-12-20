"""Asking you about a plan a run made (docs/mcp-refactor/06, the agent loop's step 3).

A T2 tool changes nothing: it returns `approval_required` with a plan_id, and
the server texts you a code for that plan (homelab/notify.py). When a run
ends with such a plan and you're at the terminal, `settle` shows the plan as
the server describes it, not as the model told it, and asks for the code:

    Approve "Stop plex"? Plan p-20261129-101500-ab12, until 10:30.
      It will: Unload io.homelab.plex, so it isn't restarted; Quit Plex
    Code from the text (r and the code rejects it, Enter leaves it):

The code goes straight to the server's /approve endpoint (`MCP.decide`), never
into the model's conversation. Once it's approved, the harness runs the plan
itself (plan_execute) and reports what the server said: the model that asked
isn't relied on to run it, or to say that it ran. Enter leaves the plan
pending: it can still be approved from the text's link or on the mini until
it expires, and Enter after that runs it here.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Callable

from agent.loop import Run, Step

Json = dict[str, Any]
CODE = re.compile(r"^\d{6}$")
REJECT = re.compile(r"^r\s*(\d{6})$")
TRIES = 3  # here; the server rejects the plan after 5 wrong codes


def pending(run: Run) -> list[Step]:
    """The plans the run made, once each, in the order they were made."""
    seen: set[str] = set()
    out = []
    for s in run.steps:
        if s.status == "approval_required" and s.plan_id and s.plan_id not in seen:
            seen.add(s.plan_id)
            out.append(s)
    return out


def _clock(ts: str) -> str:
    try:
        when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return str(ts)
    return when.astimezone().strftime("%H:%M")


def describe(plan: Json, step: Step) -> str:
    if not plan:
        return f"Approve? {step.summary}"
    lines = [
        f'Approve "{plan.get("summary", step.summary)}"? Plan {step.plan_id}, '
        f"until {_clock(plan.get('expires', ''))}."
    ]
    for label, key in (
        ("It will", "steps"),
        ("What changes", "effects"),
        ("To undo", "rollback"),
    ):
        items = [str(i) for i in plan.get(key) or []]
        if items:
            lines.append(f"  {label}: " + "; ".join(items))
    return "\n".join(lines)


async def _plan(mcp, plan_id: str) -> Json:
    env = await mcp.call("plan_status", {"plan_id": plan_id})
    data = env.get("data") if isinstance(env.get("data"), dict) else {}
    plan = data.get("plan")
    return plan if isinstance(plan, dict) else {}


async def _run(mcp, plan_id: str, say: Callable[[str], None]) -> str:
    ran = await mcp.call("plan_execute", {"plan_id": plan_id})
    job = ran.get("job_id") or ""
    summary = str(ran.get("summary") or ran.get("status") or "")
    say(f"From the server: plan_execute: {summary}" + (f" (job {job})" if job else ""))
    return f"Plan {plan_id} was approved, and the harness ran it: {summary}"


async def settle_one(
    step: Step, mcp, ask: Callable[[str], str], say: Callable[[str], None]
) -> str:
    """Ask about one plan; returns a line for the chat history ('' if nothing)."""
    plan = await _plan(mcp, step.plan_id)
    say(describe(plan, step))
    texted = bool(plan.get("texted", step.texted))
    if texted:
        prompt = "Code from the text (r and the code rejects it, Enter leaves it): "
    else:
        prompt = (
            "Approve it on the mini (python3.11 -m homelab plan approve "
            f"{step.plan_id}), then press Enter to run it here, or n to leave it: "
        )
    for _ in range(TRIES):
        try:
            answer = ask(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"
        if answer in ("", "n"):
            if answer == "" and (await _plan(mcp, step.plan_id)).get("state") == (
                "approved"
            ):
                return await _run(mcp, step.plan_id, say)
            say(f"Left pending: {step.plan_id} can still be approved until it expires.")
            return ""
        rejecting = REJECT.match(answer)
        code = rejecting.group(1) if rejecting else answer
        if not texted or not CODE.match(code):
            say("A code is the 6 digits in the text." if texted else "Enter or n.")
            continue
        out = await mcp.decide(step.plan_id, code, approve=not rejecting)
        if not out.get("ok"):
            error = str(out.get("error") or "refused")
            say(f"From the server: {error}")
            if "rejected" in error or "expired" in error:
                return ""
            continue
        if rejecting:
            say(f"From the server: {step.plan_id} is rejected. Nothing changed.")
            return f"The person rejected plan {step.plan_id}. Nothing changed."
        return await _run(mcp, step.plan_id, say)
    say(f"Left pending: {step.plan_id}.")
    return ""


async def settle(
    run: Run,
    mcp,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> list[str]:
    """Ask about each plan the run made. Returns lines for the chat history."""
    lines = []
    for step in pending(run):
        line = await settle_one(step, mcp, ask, say)
        if line:
            lines.append(line)
    return lines
