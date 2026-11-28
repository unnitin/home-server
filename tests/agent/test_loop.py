"""The agent loop over real MCP (in-process server, fake mini, scripted model)."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent import loop, profiles
from agent.mcp_client import MCP, MCPError
from agent.models import Reply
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


def test_the_step_limit_ends_a_run(server):
    token = auth.create("agent-observe", ["observe"])
    model = Scripted(
        *(
            call("service_status", n, service=s)
            for n, s in enumerate(
                ["plex", "jellyfin", "immich", "plex", "jellyfin", "immich"]
            )
        )
    )
    r = run(server, token, model, profile={"max_steps": 3})
    assert r.stopped == "max_steps" and r.turns == 3
    assert "step limit" in r.report()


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
