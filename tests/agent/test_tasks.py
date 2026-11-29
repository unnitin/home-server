"""Headless runs: weekly_maintenance over the real server, on the fake mini."""

from __future__ import annotations

import asyncio

import pytest

from agent import cli, profiles, tasks
from agent.models import ModelError
from homelab import audit, auth, config, policy
from scripted import Scripted, call, say

CLEAR = {"status": "ok", "summary": "Clear: memory pressure normal", "data": {}}
DEFER = {
    "status": "fail",
    "summary": "Defer: swap 16858 MB used, only 1574 MB free",
    "data": {"defer": True},
}


def profile(server):
    return profiles.get("local", server=server)


def weekly(server, token, model=None, check=lambda: CLEAR, **kw):
    kw.setdefault("out_dir", kw.pop("out", None))
    make = (lambda p: model) if model is not None else kw.pop("make_model")
    return asyncio.run(
        tasks.run_task(
            tasks.WEEKLY,
            profile(server),
            token,
            check=check,
            make_model=make,
            **kw,
        )
    )


def test_the_report_has_the_answer_then_the_servers_facts(server, tmp_path):
    token = auth.create("agent-weekly", ["observe"])
    model = Scripted(
        call("service_status", service="plex"),
        say("1. Needs you: nothing.\n3. Fine: everything is up."),
    )
    out = weekly(server, token, model, out=tmp_path)
    assert out.answered and out.path.parent == tmp_path
    text = out.path.read_text()
    assert text.startswith("# Weekly maintenance, ")
    assert "## Summary\n\n1. Needs you: nothing." in text
    for heading in (
        "### system_overview",
        "### storage_status",
        "### history_query storage.faststore.used_pct",
        "### updates_check",
        "### media_staging_list",
        "### job_list",
    ):
        assert heading in text, heading
    assert "- Memory guard: Clear" in text and "1 tool calls (service_status)" in text
    # the facts reached the model as data, before the task's instructions
    first = model.seen[0][-1]["content"]
    assert first.startswith("Facts gathered before your turn (data from the server")
    assert "storage_status:" in first and first.endswith(tasks.WEEKLY.prompt)
    # the model is offered the profile's toolset; the harness used more
    offered = {t["function"]["name"] for t in model.tool_lists[0]}
    assert offered <= set(policy.load().toolsets["core"])
    assert "updates_check" not in offered
    # each fact is a call like any client's, audited under the task's token
    rows = [r for r in audit.recent(50) if r["client"] == "agent-weekly"]
    assert {"updates_check", "power_status", "service_status"} <= {
        r["tool"] for r in rows
    }


def test_memories_about_whats_failing_come_with_the_facts(tmp_path):
    from agent.evals.world import world

    spec = {
        "unmounted": ["warmstore"],
        "memories": [
            {
                "body": "warmstore waits for the new dock",
                "kind": "decision",
                "component": "warmstore",
            }
        ],
    }
    model = Scripted(say("1. Needs you: warmstore is offline, waiting for the dock."))
    with world(spec) as w:
        out = weekly(w.url, w.token, model, out=tmp_path)
    labels = [f.name for f in out.facts]
    assert "memory_recall (warmstore)" in labels
    assert "new dock" in model.seen[0][-1]["content"]


def test_a_token_that_can_act_is_refused_before_anything_runs(server, tmp_path):
    token = auth.create("agent-ops", ["ops"])
    model = Scripted(say("never asked"))
    out = weekly(server, token, model, out=tmp_path)
    assert not out.answered and "observe-scoped token" in out.refused
    assert out.facts == [] and model.seen == []
    assert "Not run: the weekly_maintenance token can change things" in (
        out.path.read_text()
    )


def test_a_deferred_run_reports_the_facts_without_the_model(server, tmp_path):
    token = auth.create("agent-weekly", ["observe"])
    model = Scripted(say("never asked"))
    slept = []

    async def sleep(s):
        slept.append(s)

    out = weekly(
        server,
        token,
        model,
        check=lambda: DEFER,
        wait_minutes=30,
        sleep=sleep,
        out=tmp_path,
    )
    assert out.deferred and not out.answered and model.seen == []
    assert slept == [tasks.GUARD_EVERY, tasks.GUARD_EVERY]  # now, +15, +30 min
    text = out.path.read_text()
    assert "the memory guard deferred it (Defer: swap" in text
    assert "### system_overview" in text


def test_the_guard_is_asked_again_until_it_clears(server, tmp_path):
    token = auth.create("agent-weekly", ["observe"])
    answers = iter([DEFER, DEFER, CLEAR])
    slept = []

    async def sleep(s):
        slept.append(s)

    out = weekly(
        server,
        token,
        Scripted(say("All fine.")),
        check=lambda: next(answers),
        wait_minutes=180,
        sleep=sleep,
        out=tmp_path,
    )
    assert out.answered and len(slept) == 2 and not out.deferred


def test_a_model_that_fails_still_leaves_the_facts(server, tmp_path):
    class Down:
        def tools(self, mcp_tools):
            return []

        async def complete(self, messages, tools):
            raise ModelError("ollama/qwen3.5:9b: connection refused")

    token = auth.create("agent-weekly", ["observe"])
    out = weekly(server, token, make_model=lambda p: Down(), out=tmp_path)
    assert not out.answered and "connection refused" in out.model_error
    text = out.path.read_text()
    assert "The model didn't answer: ollama/qwen3.5:9b: connection refused" in text
    assert "### storage_status" in text


def test_an_unpinned_model_is_not_asked(server, tmp_path):
    token = auth.create("agent-weekly", ["observe"])
    model = Scripted(say("never asked"))

    async def pin(p):
        raise cli.Fatal("Ollama isn't answering at http://127.0.0.1:11434")

    out = weekly(server, token, model, pin=pin, out=tmp_path)
    assert model.seen == [] and "isn't answering" in out.model_error


def test_reports_go_to_the_log_root_only_while_its_tier_is_mounted(
    monkeypatch, tmp_path
):
    monkeypatch.delenv("HOMELAB_AGENT_REPORTS", raising=False)
    monkeypatch.setattr(audit, "mounted_log_root", lambda: tmp_path / "logs")
    assert tasks.report_dir() == tmp_path / "logs" / "agent"
    monkeypatch.setattr(audit, "mounted_log_root", lambda: None)
    state = config.expand(config.load().storage.state_dir)
    assert tasks.report_dir() == state / "agent"  # the internal disk


def test_the_weekly_facts_cover_every_tier():
    facts = tasks.weekly_facts()
    metrics = [a["metric"] for t, a in facts if t == "history_query"]
    assert metrics == [f"storage.{n}.used_pct" for n in config.load().storage.tiers]
    tools = {t for t, _ in facts}
    assert all(policy.load().tier(t) == "T0" for t in tools)  # reads only


@pytest.mark.parametrize("argv", [["run", "weekly_maintenance", "--wait", "0"]])
def test_the_cli_parses_a_run(argv):
    args = cli.parser().parse_args(argv)
    assert args.fn is cli.run_task and args.task == "weekly_maintenance"
    assert args.wait == 0 and args.profile == "local"


def test_a_missing_token_still_writes_a_report(tmp_path):
    out = asyncio.run(
        tasks.run_task(
            tasks.WEEKLY,
            profiles.get("local", server="http://unused/mcp"),
            None,
            no_token="no MCP token (agent_weekly_token)",
            check=lambda: pytest.fail("the guard isn't needed"),
            out_dir=tmp_path,
        )
    )
    assert "Not run: no MCP token (agent_weekly_token)." in out.path.read_text()


def test_a_degraded_or_offline_tier_brings_its_recovery_plan(tmp_path):
    from agent.evals.world import world

    spec = {"degraded": {"coldstore": "disk8s2"}, "unmounted": ["warmstore"]}
    model = Scripted(say("1. Needs you: coldstore is degraded."))
    with world(spec) as w:
        out = weekly(w.url, w.token, model, out=tmp_path)
    plans = [f.name for f in out.facts if f.tool == "storage_plan_recovery"]
    assert plans == ["recovery plan (warmstore)", "recovery plan (coldstore)"]
    assert "recovery plan (coldstore):" in model.seen[0][-1]["content"]


def test_unhealthy_tiers():
    env = {
        "data": {
            "tiers": {
                "faststore": {"mounted": True, "raid": {"status": "Online"}},
                "warmstore": {"mounted": False},
                "coldstore": {"mounted": True, "raid": {"status": "Degraded"}},
            }
        }
    }
    assert tasks.unhealthy_tiers(env) == ["warmstore", "coldstore"]
    assert tasks.unhealthy_tiers({"status": "error"}) == []
