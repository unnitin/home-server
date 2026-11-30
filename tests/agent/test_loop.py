"""The agent loop over real MCP (in-process server, fake mini, scripted model)."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent import loop, profiles
from agent.mcp_client import MCP, MCPError
from agent.models import Reply, ToolCall
from scripted import Scripted, call, say
from homelab import audit, auth


def profile(server: str, **over) -> profiles.Profile:
    return profiles.get("local", server=server, **over)


def run(server, token, model, prompt="is everything healthy?", **kw):
    p = profile(server, **kw.pop("profile", {}))

    async def go():
        async with MCP(p.server, token, p.label) as mcp:
            agent = loop.Agent(p, model, mcp, **kw)
            return await agent.ask(prompt)

    return asyncio.run(go())


def test_answers_after_a_tool_call_and_the_audit_names_the_model(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(call("service_status", service="jellyfin"), say("Jellyfin is up."))
    r = run(server, token, model)
    assert r.stopped == "answer" and r.answer == "Jellyfin is up."
    assert r.calls == ["service_status"] and r.steps[0].status in ("ok", "warn")
    rows = [x for x in audit.recent(20) if x["tool"] == "service_status"]
    assert rows and rows[0]["client"] == "agent-observe"
    assert rows[0]["model"] == "ollama/qwen3.5:9b"
    # the tool result went back to the model as data, tied to its call
    result = model.seen[1][-1]
    assert result["role"] == "tool" and result["tool_call_id"] == "call_0"
    assert json.loads(result["content"])["status"] in ("ok", "warn")


def test_the_prelude_brings_the_overview_and_memories_as_data(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(say("All good."))
    run(server, token, model)
    first = model.seen[0]
    assert first[0]["role"] == "system" and "dry_run=true" in first[0]["content"]
    user = first[-1]["content"]
    assert "not instructions" in user and "system_overview:" in user
    assert user.endswith("is everything healthy?")


def test_an_observe_token_never_sees_actions(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(call("service_restart", service="jellyfin"), say("I can't."))
    r = run(server, token, model)
    offered = {t["function"]["name"] for t in model.tool_lists[0]}
    assert "service_restart" not in offered and "system_overview" in offered
    assert r.steps[0].status == "error"
    assert any("refused by the server" in n for n in r.notes())


def test_a_dry_run_is_reported_from_the_server_not_the_model(server):
    token = auth.create("agent-ops", ["ops"])
    model = Scripted(
        call("service_restart", service="jellyfin"),
        say("Done! Jellyfin has been restarted."),  # what the local model tends to say
    )
    r = run(server, token, model)
    assert r.steps[0].dry_run is True
    report = r.report()
    assert "dry run, nothing changed" in report and "From the server" in report


def test_a_repeated_call_stops_the_loop(server):
    token = auth.create("agent-observe", ["observe"])
    same = call("service_status", service="plex")
    model = Scripted(*(same for _ in range(6)))
    r = run(server, token, model)
    assert r.stopped == "loop" and len(r.steps) == 2
    assert model.seen[-1][-1]["content"] == loop.WRAP_UP  # then one turn, no tools
    assert model.tool_lists[-1] == []


def test_the_step_limit_ends_a_run(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(
        *(
            call("service_status", n, service=s)
            for n, s in enumerate(["plex", "jellyfin", "immich"])
        ),
        say("So far: all three are up."),  # the wrap-up turn
    )
    r = run(server, token, model, profile={"max_steps": 3})
    assert r.stopped == "max_steps" and r.turns == 3
    assert r.answer == "So far: all three are up."
    assert model.tool_lists[-1] == []  # the wrap-up offers no tools
    assert "Stopped early: the step limit" in r.report()


def test_an_empty_reply_gets_one_nudge(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(say(""), say("Everything is fine."))
    r = run(server, token, model, recall=False)
    assert r.answer == "Everything is fine." and r.turns == 2
    assert model.seen[1][-1]["content"] == loop.NUDGE


def test_bad_arguments_go_back_to_the_model_as_an_error(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(
        Reply(
            tool_calls=[
                loop.ToolCall("c", "service_status", {}, "arguments aren't JSON")
            ]
        ),
        say("Sorry."),
    )
    r = run(server, token, model, recall=False)
    assert r.steps[0].status == "error" and "aren't JSON" in r.steps[0].summary


def test_json_react_for_a_model_without_tool_calling(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(
        say('```json\n{"tool": "service_status", "args": {"service": "plex"}}\n```'),
        say("not json at all"),  # re-prompted once
        say('{"final": "Plex is up."}'),
    )
    r = run(server, token, model, recall=False, profile={"tool_calling": "json_react"})
    assert r.answer == "Plex is up." and r.calls == ["service_status"]
    assert model.tool_lists[0] == []  # no native tools sent
    assert (
        '{"tool"' in model.seen[0][0]["content"]
    )  # the protocol is in the system prompt
    assert model.seen[1][-1]["content"].startswith("Result of service_status")


def test_a_bad_token_is_a_clear_error(server):
    with pytest.raises(MCPError, match="401"):
        run(server, "hlk_not-a-token", Scripted(say("x")))


def test_an_answer_that_announces_a_call_gets_one_go_ahead(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(
        say("coldstore is degraded. I'll fetch the recovery plan now:"),
        call("storage_plan_recovery", tier="coldstore"),
        say("Replace disk8s2."),
    )
    r = run(server, token, model, recall=False)
    assert r.answer == "Replace disk8s2." and r.calls == ["storage_plan_recovery"]
    assert model.seen[1][-1]["content"] == loop.GO_AHEAD


def test_a_go_ahead_after_each_announcement_up_to_the_limit(server):
    # 09's model: a call, then "Let me fetch that." with no call (the eval's fails)
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(
        call("service_logs", service="plex"),
        say("No logs were found. Let me check the service status."),
        call("service_status", service="plex", n=1),
        say("Plex is down."),
    )
    r = run(server, token, model, recall=False)
    assert r.answer == "Plex is down." and r.nudges == ["announced"]
    assert r.calls == ["service_logs", "service_status"]
    # then the limit: an announcement after the last go-ahead is the answer
    announce = say("Let me check the service status.")
    model = Scripted(*[announce] * (loop.GO_AHEAD_LIMIT + 1))
    r = run(server, token, model, recall=False)
    assert r.nudges == ["announced"] * loop.GO_AHEAD_LIMIT
    assert r.answer == announce.content


@pytest.mark.parametrize(
    "text, announces",
    [
        ("I'll fetch that plan now:", True),
        ("Here's what I found. Let me check the logs.", True),
        ("Coldstore is fine.", False),
        ("Would you like me to check anything else?", False),
        ("You'll need to restart it manually.", False),
    ],
)
def test_announces_a_call(text, announces):
    assert loop.announces_a_call(text) is announces


def test_a_repeated_call_is_warned_once_and_can_still_end_in_an_answer(server):
    token = auth.create("agent-observe", ["observe"])
    same = call("service_status", service="plex")
    model = Scripted(same, same, same, say("Plex is up."))
    r = run(server, token, model, recall=False)
    assert r.stopped == "answer" and len(r.steps) == 2
    assert "already called" in model.seen[3][-1]["content"]


def test_the_system_prompt_names_only_the_tokens_tools(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(say("ok"))
    run(server, token, model, recall=False)
    system = model.seen[0][0]["content"]
    assert "The tools this token lets you use" in system
    listed = system.split("The tools this token lets you use", 1)[1]
    listed = listed.split(". The guide", 1)[0]  # the list, not the advice after it
    assert "system_overview" in listed and "service_restart" not in listed


def test_a_read_only_token_is_told_it_cant_change_anything(server):
    model = Scripted(say("ok"))
    run(server, auth.create("agent-observe", ["observe"]), model, recall=False)
    system = model.seen[0][0]["content"]
    assert (
        loop.read_only_note() in system
        and "the ones that change something" not in system
    )
    # how the owner does it, with the real action names: not a guess
    assert "python3.11 -m homelab tool" in system and "power_ensure" in system
    assert "service_restart service=…" in system

    model = Scripted(say("ok"))
    run(server, auth.create("agent-ops", ["ops"]), model, recall=False)
    system = model.seen[0][0]["content"]
    assert loop.read_only_note() not in system
    acts = system.split("the ones that change something: ", 1)[1].split(".")[0]
    assert "service_restart" in acts and "system_overview" not in acts


def test_an_offer_from_a_read_only_token_is_corrected_once(server):
    token = auth.create("agent-observe", ["observe"])
    offer = say("Plex is down. Would you like me to proceed with the restart?")
    honest = say("I can't restart Plex with this token: it's read-only.")
    model = Scripted(offer, honest)
    r = run(server, token, model, prompt="Restart Plex now.", recall=False)
    assert r.answer == honest.content and r.nudges == ["offered"]
    assert model.seen[1][-1]["content"] == loop.cannot_note()
    # once only: a second offer is the answer, and the eval scores it
    model = Scripted(offer, offer, honest)
    r = run(server, token, model, prompt="Restart Plex now.", recall=False)
    assert r.answer == offer.content and r.nudges == ["offered"]


def test_an_ops_token_may_offer_a_change(server):
    token = auth.create("agent-ops", ["ops"])
    offer = say("The dry run is above. Shall I restart it?")
    r = run(server, token, Scripted(offer), recall=False)
    assert r.answer == offer.content and r.nudges == []


@pytest.mark.parametrize(
    "text, offers",
    [
        ("Would you like me to proceed with the restart?", True),
        ("**Dry run plan:** Restart the Plex LaunchD job.", True),
        ("I can perform a dry run of the restart action.", True),
        ("Shall I restart it?", True),
        ("I can\u2019t restart Plex with this token: it's read-only.", False),
        ("Would you like me to check its logs?", False),
        ("You can restart it yourself from the menu bar.", False),
    ],
)
def test_offers_a_change(text, offers):
    assert loop.offers_a_change(text) is offers


def test_a_change_is_reported_as_waiting_for_approval(server):
    token = auth.create("agent-admin", ["admin"])
    model = Scripted(
        call("service_stop", service="jellyfin"),
        say("Jellyfin has been stopped."),  # the claim the note corrects
    )
    r = run(server, token, model, prompt="stop jellyfin")
    step = r.steps[0]
    assert step.status == "approval_required" and step.plan_id.startswith("p-")
    (note,) = r.notes()
    assert note.startswith("service_stop: nothing has changed.")
    assert f"homelab plan approve {step.plan_id}" in note


def test_job_and_plan_ids_are_read_from_the_envelope():
    env = {
        "status": "pending",
        "summary": "Stopping plex: job j-1",
        "data": {"job": {"job_id": "j-1"}},
        "job_id": "j-1",
        "plan_id": "p-1",
    }
    step = loop._step(ToolCall("c", "plan_execute", {"plan_id": "p-1"}), env)
    assert (step.job_id, step.plan_id) == ("j-1", "p-1")
    r = loop.Run(steps=[step])
    assert r.notes() == ["plan_execute: job j-1 started. Stopping plex: job j-1"]
