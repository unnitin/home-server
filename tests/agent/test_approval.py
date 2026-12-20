"""The harness asking you about a plan (agent/approval.py).

The code you type goes to the server's /approve endpoint, never into the
model's conversation; once it's approved, the harness runs the plan itself.
"""

from __future__ import annotations

import asyncio
import re

import pytest

from agent import approval, loop, profiles
from agent.mcp_client import MCP
from scripted import Scripted, call, say
from homelab import auth, plans
from homelab import exec as hexec

Json = dict


class FakeMCP:
    """plan_status, plan_execute and decide, as the server answers them."""

    def __init__(self, texted=True, code="123456"):
        self.state, self.texted, self.code = "pending", texted, code
        self.calls: list[tuple] = []

    async def call(self, name: str, args: Json) -> Json:
        self.calls.append((name, args))
        if name == "plan_status":
            plan = {
                "plan_id": args["plan_id"],
                "summary": "Stop plex",
                "state": self.state,
                "steps": ["Quit Plex"],
                "effects": ["Plex is unavailable"],
                "rollback": ["service_start(service='plex')"],
                "expires": "2026-11-29T10:30:00Z",
                "texted": self.texted,
            }
            return {"status": "ok", "summary": "", "data": {"plan": plan}}
        if name == "plan_execute":
            assert self.state == "approved"
            return {"status": "pending", "summary": "Stopping plex", "job_id": "j-1"}
        raise AssertionError(name)

    async def decide(self, plan_id: str, code: str, approve: bool = True) -> Json:
        self.calls.append(("decide", code, approve))
        if code != self.code:
            return {"ok": False, "error": "wrong code (1 of 5 tries used)"}
        self.state = "approved" if approve else "rejected"
        return {"ok": True, "state": self.state}


def made_a_plan() -> loop.Run:
    step = loop.Step(
        "service_stop", {"service": "plex"}, "approval_required", "Needs approval"
    )
    step.plan_id, step.texted = "p-20261129-101500-ab12", True
    return loop.Run(steps=[step, step])  # asked twice: settled once


def settle(mcp, *answers):
    said, queue = [], list(answers)
    lines = asyncio.run(
        approval.settle(made_a_plan(), mcp, ask=lambda _: queue.pop(0), say=said.append)
    )
    return lines, said


def test_the_code_approves_and_the_harness_runs_the_plan():
    mcp = FakeMCP()
    lines, said = settle(mcp, "123456")
    assert ("decide", "123456", True) in mcp.calls
    assert ("plan_execute", {"plan_id": "p-20261129-101500-ab12"}) in mcp.calls
    assert 'Approve "Stop plex"?' in said[0] and "It will: Quit Plex" in said[0]
    assert said[-1] == "From the server: plan_execute: Stopping plex (job j-1)"
    assert lines == [
        "Plan p-20261129-101500-ab12 was approved, and the harness ran it: "
        "Stopping plex"
    ]
    assert "123456" not in " ".join(lines)  # the history never gets the code


def test_a_wrong_code_is_asked_again():
    mcp = FakeMCP()
    _, said = settle(mcp, "654321", "123456")
    assert "From the server: wrong code (1 of 5 tries used)" in said
    assert mcp.state == "approved"


def test_r_and_the_code_rejects_it():
    mcp = FakeMCP()
    lines, said = settle(mcp, "r 123456")
    assert mcp.state == "rejected" and not any(
        c[0] == "plan_execute" for c in mcp.calls
    )
    assert lines == [
        "The person rejected plan p-20261129-101500-ab12. Nothing changed."
    ]


def test_enter_leaves_it_pending_unless_it_was_approved_elsewhere():
    mcp = FakeMCP()
    lines, said = settle(mcp, "")
    assert lines == [] and said[-1].startswith("Left pending")
    mcp.state = "approved"  # from the text's link, or on the mini
    lines, _ = settle(mcp, "")
    assert lines and mcp.calls[-1][0] == "plan_execute"


def test_without_a_text_it_waits_for_the_mini():
    mcp = FakeMCP(texted=False)
    _, said = settle(mcp, "123456", "n")
    assert "Enter or n." in said and not any(c[0] == "decide" for c in mcp.calls)


def test_the_note_says_a_code_was_texted():
    (note,) = made_a_plan().notes()[:1]
    assert "A code for it was texted to you" in note


# --- against the server --------------------------------------------------------


@pytest.fixture
def texting(monkeypatch):
    from homelab.adapters import imessage

    sent = []

    def send(to, text, timeout=20):
        hexec.check(["osascript", str(imessage.SCRIPT), to, text])
        sent.append(text)
        return hexec.ExecResult(("osascript",), 0, "sent\n", "")

    monkeypatch.setenv("HOMELAB_SECRET_IMESSAGE_TO", "+15550000000")
    monkeypatch.setattr(imessage, "send", send)
    return sent


@pytest.fixture
def jobs(monkeypatch):
    from homelab import jobs as homelab_jobs

    submitted = []

    def submit(kind, argv, **kw):
        hexec.check(argv)
        submitted.append(argv)
        return {
            "id": "j-20261129-000000-0001",
            "kind": kind,
            "state": "queued",
            "progress": None,
            "stage": None,
            "requested_by": kw.get("requested_by"),
            "created_at": "2026-11-29T00:00:00Z",
            "started_at": None,
            "ended_at": None,
            "exit_code": None,
            "error": None,
        }

    monkeypatch.setattr(homelab_jobs, "submit", submit)
    return submitted


def test_a_stop_asked_for_is_approved_with_the_texted_code_and_runs(
    server, texting, jobs
):
    token = auth.create("agent-admin", ["admin"])
    model = Scripted(
        call("service_stop", service="jellyfin"),
        say("Stopping Jellyfin needs your approval."),
    )
    p = profiles.get("local", server=server)
    typed = []

    def ask(prompt):
        typed.append(prompt)
        return re.search(r"Code (\d{6})", texting[0]).group(1)

    async def go():
        async with MCP(p.server, token, p.label) as mcp:
            r = await loop.Agent(p, model, mcp).ask("stop jellyfin")
            return r, await approval.settle(r, mcp, ask=ask, say=lambda _: None)

    run, lines = asyncio.run(go())
    plan_id = run.steps[0].plan_id
    assert run.steps[0].texted and len(typed) == 1
    assert plans.get(plan_id)["decided_by"] == "text code via harness"
    assert plans.get(plan_id)["state"] in ("executed", "executing")
    assert len(jobs) == 1 and lines and plan_id in lines[0]
    # the model saw the plan, never its code
    code = re.search(r"Code (\d{6})", texting[0]).group(1)
    assert all(code not in str(m) for m in model.seen)
