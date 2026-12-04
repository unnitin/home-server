"""Changes that wait for a person (T2): homelab/plans.py and domains/changes.py.

On the fake mini (`box`): nothing a test does stops a service or writes the
real config/. Approval is plans.decide, as `homelab plan approve` does it.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fakes import REPO, acted

from homelab import audit, auth, config, plans, tools
from homelab.domains import changes
from homelab.state import db


def approve(plan_id: str) -> dict:
    return plans.decide(plan_id, True, "cli")


@pytest.fixture
def clock(monkeypatch):
    """Move plans' clock: clock.shift(minutes=16)."""
    state = {"now": datetime.now(timezone.utc)}
    monkeypatch.setattr(plans, "_now", lambda: state["now"])

    class Clock:
        def shift(self, **delta):
            state["now"] += timedelta(**delta)

    return Clock()


# --- the plans themselves ------------------------------------------------------


def make(tool="service_stop", bound=None, **kw) -> dict:
    return plans.create(
        tool,
        {"service": "plex"},
        bound or {"service": "plex", "method": "native_app"},
        summary="Stop plex",
        steps=["Quit Plex"],
        requested_by=kw.pop("requested_by", "macbook-claude"),
        **kw,
    )


def test_a_plan_starts_pending_and_expires_after_the_policys_ttl():
    p = make()
    assert p["state"] == "pending" and p["id"].startswith("p-")
    made = datetime.strptime(p["created_at"], "%Y-%m-%dT%H:%M:%SZ")
    ends = datetime.strptime(p["expires_at"], "%Y-%m-%dT%H:%M:%SZ")
    assert ends - made == timedelta(minutes=15)  # policy.yaml: plan_ttl 15m


def test_the_hash_is_of_what_will_run_not_how_it_was_written():
    a = plans.bound_hash("config_set", {"key": "k", "value": 1})
    b = plans.bound_hash("config_set", {"value": 1, "key": "k"})
    assert a == b
    assert a != plans.bound_hash("config_set", {"key": "k", "value": 2})
    assert a != plans.bound_hash("service_stop", {"key": "k", "value": 1})


def test_approve_then_claim_once():
    p = make()
    assert approve(p["id"])["decided_by"] == "cli"
    assert plans.claim(p["id"], "macbook-claude")["state"] == "executing"
    with pytest.raises(plans.PlanError, match="executing, not approved"):
        plans.claim(p["id"], "macbook-claude")
    done = plans.finish(p["id"], True, "Stopping plex", job_id="j-1")
    assert done["state"] == "executed" and done["job_id"] == "j-1"
    with pytest.raises(plans.PlanError, match="already run"):
        plans.claim(p["id"], "macbook-claude")


def test_a_plan_is_decided_once():
    p = make()
    plans.decide(p["id"], False, "cli", "not tonight")
    with pytest.raises(plans.PlanError, match="rejected, not pending"):
        approve(p["id"])
    with pytest.raises(plans.PlanError, match="rejected, not approved"):
        plans.claim(p["id"], "x")


def test_an_unapproved_plan_doesnt_run():
    p = make()
    with pytest.raises(plans.PlanError, match="isn't approved yet"):
        plans.claim(p["id"], "macbook-claude")


def test_an_expired_plan_can_be_neither_approved_nor_run(clock):
    p = make()
    clock.shift(minutes=16)
    with pytest.raises(plans.PlanError, match="expired"):
        approve(p["id"])
    q = make()
    approve(q["id"])
    clock.shift(minutes=16)
    with pytest.raises(plans.PlanError, match="expired"):
        plans.claim(q["id"], "macbook-claude")
    assert plans.get(q["id"])["state"] == "expired"


def test_unknown_plans_and_states():
    with pytest.raises(plans.PlanError, match="no plan"):
        plans.get("p-20990101-000000-0000")
    with pytest.raises(plans.PlanError, match="unknown state"):
        plans.plans("approvedd")


def test_the_migration_applies_whole():
    conn = db.connect()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(plans)")}
    assert {"bound_hash", "expires_at", "decided_by", "job_id"} <= cols
    with pytest.raises(Exception):
        conn.execute(
            "INSERT INTO plans (id, tool, args, bound, bound_hash, summary, steps, "
            "state, requested_by, created_at, expires_at) VALUES ('p', 't', '{}', "
            "'{}', 'h', 's', '[]', 'done', 'x', 'now', 'later')"
        )


# --- service_stop --------------------------------------------------------------


def test_service_stop_only_makes_a_plan(box):
    res = tools.call("service_stop", service="plex")
    assert res["status"] == "approval_required", res
    plan = res["data"]["plan"]
    assert res["plan_id"] == plan["plan_id"] and plan["state"] == "pending"
    assert any("Unload io.homelab.plex" in s for s in plan["steps"])
    assert any(":32400" in e for e in plan["effects"])
    assert plan["rollback"] == ["service_start(service='plex')"]
    assert "plan approve " + res["plan_id"] in " ".join(res["hints"])
    assert acted() == [] and box.submitted == []  # nothing ran


@pytest.mark.parametrize("service", ["mcp", "tailscale", "colima"])
def test_service_stop_refuses_what_carries_the_call_or_the_containers(box, service):
    res = tools.call("service_stop", service=service)
    assert res["status"] == "fail" and res["data"]["refused"], res
    assert plans.plans() == []


def test_an_unloaded_job_is_already_stopped(box):
    box.mini.jobs["io.homelab.snapshot"]["loaded"] = False
    box.mini.install(box.tmp, pytest.MonkeyPatch())
    res = tools.call("service_stop", service="snapshot")
    assert res["status"] == "ok" and "already stopped" in res["summary"]
    assert plans.plans() == []


def test_an_approved_native_app_stop_runs_as_a_job(box):
    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    early = tools.call("plan_execute", plan_id=plan_id)
    assert early["status"] == "fail" and "isn't approved yet" in early["summary"]
    assert box.submitted == []
    approve(plan_id)
    res = tools.call("plan_execute", plan_id=plan_id)
    assert res["status"] == "pending" and res["plan_id"] == plan_id, res
    (job,) = box.submitted
    assert job["argv"][1].endswith("scripts/services/stop_native_app.sh")
    assert job["argv"][2:] == ["plex"] and job["lock"] == "service:plex"
    p = plans.get(plan_id)
    assert p["state"] == "executed" and p["job_id"] == res["job_id"]
    again = tools.call("plan_execute", plan_id=plan_id)
    assert again["status"] == "fail" and "already run" in again["summary"]
    assert len(box.submitted) == 1


def test_an_approved_job_stop_unloads_it(box):
    label = "io.homelab.snapshot"
    box.mini.cmd(["launchctl", "bootout", f"gui/501/{label}"])
    plan_id = tools.call("service_stop", service="snapshot")["plan_id"]
    approve(plan_id)
    res = tools.call("plan_execute", plan_id=plan_id)
    assert res["status"] == "ok" and "Stopped" in res["summary"], res
    assert ("launchctl", "bootout", f"gui/501/{label}") in acted()


def test_an_approved_compose_stop_stops_the_containers(box):
    plan_id = tools.call("service_stop", service="immich")["plan_id"]
    approve(plan_id)
    tools.call("plan_execute", plan_id=plan_id)
    (job,) = box.submitted
    assert job["argv"][:2] == ["docker", "compose"] and job["argv"][-1] == "stop"


def test_a_plan_whose_arguments_changed_is_refused(box):
    """The acceptance case: what runs is what was approved, or nothing."""
    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    approve(plan_id)
    db.connect().execute(
        "UPDATE plans SET args = ? WHERE id = ?",
        (json.dumps({"service": "jellyfin"}), plan_id),
    )
    res = tools.call("plan_execute", plan_id=plan_id)
    assert res["status"] == "fail" and "changed since it was approved" in (
        res["summary"]
    ), res
    assert any("jellyfin" in c for c in res["data"]["changed"])
    assert box.submitted == [] and acted() == []
    assert plans.get(plan_id)["state"] == "failed"


def test_an_expired_plan_is_refused(box, clock):
    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    approve(plan_id)
    clock.shift(minutes=15, seconds=1)
    res = tools.call("plan_execute", plan_id=plan_id)
    assert res["status"] == "fail" and "expired" in res["summary"]
    assert box.submitted == []


def test_a_guard_that_fails_at_execution_keeps_the_plan_approved(box):
    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    approve(plan_id)
    box.m.services["plex"].kind = "daemon"  # now something no tool stops
    res = tools.call("plan_execute", plan_id=plan_id)
    assert res["status"] == "fail" and box.submitted == []
    assert "stays approved" in " ".join(res["hints"])
    assert plans.get(plan_id)["state"] == "approved"


def test_a_token_runs_only_plans_for_tools_it_may_call(box):
    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    approve(plan_id)
    narrow = auth.Client(name="t", scopes=("admin",), toolset="core")
    token = audit.CLIENT.set(narrow)
    try:
        res = tools.call("plan_execute", plan_id=plan_id)
    finally:
        audit.CLIENT.reset(token)
    assert res["status"] == "fail" and "can't run service_stop" in res["summary"]
    assert box.submitted == [] and plans.get(plan_id)["state"] == "approved"


def test_the_plan_records_who_asked(box):
    caller = audit.CALLER.set("macbook-claude")
    client = audit.CLIENT.set(
        auth.Client(name="macbook-claude", scopes=("admin",), model="qwen3.5:9b")
    )
    try:
        plan_id = tools.call("service_stop", service="jellyfin")["plan_id"]
    finally:
        audit.CLIENT.reset(client)
        audit.CALLER.reset(caller)
    p = plans.get(plan_id)
    assert p["requested_by"] == "macbook-claude" and p["model"] == "qwen3.5:9b"


# --- service_start puts a stopped job back --------------------------------------


def test_service_start_loads_a_job_service_stop_unloaded(box, monkeypatch):
    agents = box.tmp / "LaunchAgents"
    agents.mkdir()
    plist = agents / "io.homelab.plex.plist"
    plist.write_text("<plist/>")
    monkeypatch.setenv("LAUNCHD_PLIST_DIR", str(agents))
    box.mini.jobs["io.homelab.plex"]["loaded"] = False
    box.mini.http_down = {"plex"}
    box.mini.install(box.tmp, pytest.MonkeyPatch())
    dry = tools.call("service_start", service="plex")
    assert "launchctl bootstrap io.homelab.plex" in dry["data"]["plan"][0], dry
    box.mini.cmd(["launchctl", "bootstrap", "gui/501", str(plist)])
    res = tools.call("service_start", service="plex", dry_run=False)
    assert res["status"] == "ok" and "Loaded io.homelab.plex" in res["summary"]
    assert ("launchctl", "bootstrap", "gui/501", str(plist)) in acted()


def test_a_held_job_is_never_loaded(box, monkeypatch):
    agents = box.tmp / "LaunchAgents"
    agents.mkdir()
    (agents / "io.homelab.media.watcher.plist").write_text("<plist/>")
    monkeypatch.setenv("LAUNCHD_PLIST_DIR", str(agents))
    box.mini.held = {"io.homelab.media.watcher"}
    box.mini.install(box.tmp, pytest.MonkeyPatch())
    res = tools.call("service_start", service="media_watcher")
    assert res["status"] == "fail" and "held" in res["summary"]


# --- config_set ------------------------------------------------------------------


@pytest.fixture
def cfg(box, tmp_path, monkeypatch):
    """A copy of config/ to write to: never the repo's own."""
    cdir = tmp_path / "config"
    cdir.mkdir()
    for name in ("homelab.yaml", "homelab.json", "policy.yaml", "policy.json"):
        shutil.copy(REPO / "config" / name, cdir / name)
    monkeypatch.setattr(config, "CONFIG_DIR", cdir)
    return cdir


KEY = "storage.tiers.warmstore.warn_pct"


def run_plan(res: dict) -> dict:
    assert res["status"] == "approval_required", res
    approve(res["plan_id"])
    return tools.call("plan_execute", plan_id=res["plan_id"])


def test_config_set_plans_the_before_and_after(cfg):
    res = tools.call("config_set", key=KEY, value="90")
    plan = res["data"]["plan"]
    assert plan["steps"][0] == f"{KEY}: 85 -> 90"
    assert plan["rollback"] == [f"config_set(key='{KEY}', value='default')"]
    assert not (cfg / "homelab.local.yaml").exists()  # nothing written yet


def test_config_set_writes_the_local_overrides_after_approval(cfg):
    res = run_plan(tools.call("config_set", key=KEY, value="90"))
    assert res["status"] == "ok", res
    assert config.read_json(cfg / "homelab.local.json") == {
        "storage": {"tiers": {"warmstore": {"warn_pct": 90}}}
    }
    env = (cfg / "homelab.local.env").read_text()
    assert 'HOMELAB_TIER_WARMSTORE_WARN_PCT="90"' in env
    assert config.load_rendered(cfg).storage.tiers["warmstore"].warn_pct == 90
    text = (cfg / "homelab.local.yaml").read_text()
    if config.have_yaml():
        assert config.read_yaml(cfg / "homelab.local.yaml") == config.read_json(
            cfg / "homelab.local.json"
        )
    assert "warn_pct: 90" in text
    assert config.load_yaml(cfg).storage.tiers["warmstore"].warn_pct == 90


def test_config_set_back_to_default_removes_the_override(cfg):
    run_plan(tools.call("config_set", key=KEY, value="90"))
    undo = tools.call("config_set", key=KEY, value="default")
    assert undo["data"]["plan"]["steps"][0].startswith(f"{KEY}: 90 -> 85")
    assert run_plan(undo)["status"] == "ok"
    for name in ("homelab.local.yaml", "homelab.local.json", "homelab.local.env"):
        assert not (cfg / name).exists(), name
    assert (cfg / "homelab.local.yaml.bak").exists()


def test_config_set_keeps_the_other_overrides(cfg):
    run_plan(tools.call("config_set", key="host.name", value="studio mini"))
    run_plan(tools.call("config_set", key=KEY, value="90"))
    local = config.read_json(cfg / "homelab.local.json")
    assert local["host"] == {"name": "studio mini"}
    assert local["storage"]["tiers"]["warmstore"]["warn_pct"] == 90


@pytest.mark.parametrize(
    "key,value,why",
    [
        ("storage.tiers.warmstore.mount", "/", "isn't a setting"),
        ("services.plex.ports", "1", "isn't a setting"),
        (KEY, "ninety", "whole number"),
        (KEY, "0", "at least 1"),
        (KEY, "96", "invalid"),  # warn must stay below crit (95)
        ("host.name", "x; rm -rf /", "letters, digits"),
    ],
)
def test_config_set_refuses_what_it_shouldnt_write(cfg, key, value, why):
    res = tools.call("config_set", key=key, value=value)
    assert res["status"] in ("fail", "error") and why in res["summary"], res
    assert plans.plans() == []


def test_config_set_with_nothing_to_change_makes_no_plan(cfg):
    assert tools.call("config_set", key=KEY, value="default")["status"] == "ok"
    run_plan(tools.call("config_set", key=KEY, value="90"))
    res = tools.call("config_set", key=KEY, value="90")
    assert res["status"] == "ok" and "already 90" in res["summary"]


def test_a_value_changed_since_approval_is_refused(cfg):
    """Someone else set it in between: the approved before no longer holds."""
    first = tools.call("config_set", key=KEY, value="90")
    approve(first["plan_id"])
    config.write_local({"storage": {"tiers": {"warmstore": {"warn_pct": 88}}}}, cfg)
    res = tools.call("plan_execute", plan_id=first["plan_id"])
    assert res["status"] == "fail" and "changed since" in res["summary"], res
    assert config.read_json(cfg / "homelab.local.json")["storage"]["tiers"][
        "warmstore"
    ] == {"warn_pct": 88}


def test_without_pyyaml_it_works_from_the_rendered_json(cfg, monkeypatch):
    monkeypatch.setattr(config, "have_yaml", lambda: False)
    run_plan(tools.call("config_set", key=KEY, value="90"))
    res = run_plan(tools.call("config_set", key="host.name", value="mini2"))
    assert res["status"] == "ok"
    assert config.read_json(cfg / "homelab.local.json")["host"] == {"name": "mini2"}


def test_without_pyyaml_a_hand_edit_since_rendering_is_refused(cfg, monkeypatch):
    monkeypatch.setattr(config, "have_yaml", lambda: False)
    run_plan(tools.call("config_set", key=KEY, value="90"))
    local = cfg / "homelab.local.yaml"
    later = (cfg / "homelab.local.json").stat().st_mtime + 10
    local.write_text(local.read_text() + "# edited\n")
    import os

    os.utime(local, (later, later))
    res = tools.call("config_set", key=KEY, value="91")
    assert res["status"] == "fail" and "changed after it was last rendered" in (
        res["summary"]
    )


def test_a_commented_local_file_is_flagged_and_kept(cfg):
    (cfg / "homelab.local.yaml").write_text(
        "# my notes\nhost:\n  name: studio  # the den\n"
    )
    if not config.have_yaml():
        pytest.skip("reading a hand-written YAML needs PyYAML")
    res = tools.call("config_set", key=KEY, value="90")
    assert any("comments aren't kept" in e for e in res["data"]["plan"]["effects"])
    run_plan(res)
    assert "# my notes" in (cfg / "homelab.local.yaml.bak").read_text()
    assert config.read_json(cfg / "homelab.local.json")["host"] == {"name": "studio"}


def test_emitted_yaml_reads_back_the_same():
    if not config.have_yaml():
        pytest.skip("needs PyYAML")
    import yaml

    data = {"a": {"b": 1, "c": "x: y", "d": [1, "two"], "e": True}, "f": None}
    assert yaml.safe_load(config.emit_yaml(data)) == data


# --- plan_status and plan_list -------------------------------------------------


def test_plan_status_follows_the_plan(box):
    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    st = tools.call("plan_status", plan_id=plan_id)
    assert st["status"] == "approval_required" and "pending" in st["summary"]
    approve(plan_id)
    st = tools.call("plan_status", plan_id=plan_id)
    assert st["status"] == "ok" and "plan_execute" in st["hints"][0]
    tools.call("plan_execute", plan_id=plan_id)
    st = tools.call("plan_status", plan_id=plan_id)
    assert "executed" in st["summary"] and "job_status" in st["hints"][0]
    assert st["data"]["plan"]["decided_by"] == "cli"


def test_plan_list_shows_open_plans_by_default(box):
    a = tools.call("service_stop", service="plex")["plan_id"]
    b = tools.call("service_stop", service="jellyfin")["plan_id"]
    plans.decide(b, False, "cli")
    res = tools.call("plan_list")
    assert [p["plan_id"] for p in res["data"]["plans"]] == [a]
    assert "1 waiting for approval" in res["summary"]
    every = tools.call("plan_list", state="all")
    assert {p["plan_id"] for p in every["data"]["plans"]} == {a, b}


# --- no tool approves ----------------------------------------------------------


def test_no_tool_can_approve_or_reject():
    for name, fn in tools.ALL.items():
        assert "approve" not in name and "reject" not in name, name
    text = Path(changes.__file__).read_text()
    assert "plans.decide" not in text  # only the CLI decides


def test_every_t2_tool_is_planned_and_every_planned_tool_is_t2():
    from homelab import policy

    pol = policy.load()
    t2 = {n for n, r in pol.rules().items() if r.tier == "T2"}
    assert t2 == set(tools.PLANNED)
    assert set(changes.CHANGES) == (t2 - {"plan_execute"}) | changes.ESCALATIONS
    assert all(pol.rules()[n].tier == "T1" for n in changes.ESCALATIONS)


# --- over MCP ------------------------------------------------------------------


@pytest.fixture
def app_client(box):
    from mcp_http import server_module
    from starlette.testclient import TestClient

    module = server_module()
    with TestClient(module.build_app(), base_url="http://127.0.0.1:18765") as c:
        yield c


T2 = {"service_stop", "config_set", "plan_execute"}


def test_only_admin_sees_the_changes_and_everyone_sees_the_plans(app_client):
    from mcp_http import Session

    ops = Session(app_client, auth.create("laptop", ["ops"]))
    names = set(ops.tools())
    assert not names & T2 and {"plan_status", "plan_list"} <= names
    res = ops.call("service_stop", service="plex")
    assert res["isError"] and "isn't available to this token" in str(res)
    assert plans.plans() == []
    admin = Session(app_client, auth.create("desk", ["admin"]))
    assert T2 <= set(admin.tools())


def test_a_change_over_mcp_is_planned_approved_and_run_once(app_client, box):
    from mcp_http import Session

    s = Session(
        app_client,
        auth.create("macbook-claude", ["admin"]),
        **{"tailscale-user-login": "someone@example.com", "x-homelab-model": "m-1"},
    )
    res = s.call("service_stop", service="jellyfin")["structuredContent"]
    assert res["status"] == "approval_required" and res["plan_id"]
    row = audit.recent(1)[0]
    assert row["outcome"] == "approval_required" and row["plan_id"] == res["plan_id"]
    p = plans.get(res["plan_id"])
    assert (p["requested_by"], p["tailscale_user"], p["model"]) == (
        "macbook-claude",
        "someone@example.com",
        "m-1",
    )
    early = s.call("plan_execute", plan_id=res["plan_id"])["structuredContent"]
    assert early["status"] == "fail" and box.submitted == []
    approve(res["plan_id"])
    ran = s.call("plan_execute", plan_id=res["plan_id"])["structuredContent"]
    assert ran["status"] == "pending" and ran["plan_id"] == res["plan_id"]
    assert len(box.submitted) == 1 and audit.recent(1)[0]["plan_id"] == res["plan_id"]
    again = s.call("plan_execute", plan_id=res["plan_id"])["structuredContent"]
    assert again["status"] == "fail" and len(box.submitted) == 1


def test_changes_say_they_change_something_and_execution_is_destructive():
    import asyncio

    from mcp_http import server_module

    listed = {
        t.name: t for t in asyncio.run(server_module().build_server().list_tools())
    }
    for name in T2:
        assert not listed[name].annotations.readOnlyHint, name
    assert listed["plan_execute"].annotations.destructiveHint
    assert not listed["service_stop"].annotations.destructiveHint  # only plans


# --- homelab plan (the person's side) -------------------------------------------


def test_plan_approve_asks_a_person_first(box, capsys, monkeypatch):
    from homelab import cli

    plan_id = tools.call("service_stop", service="plex")["plan_id"]
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["plan", "approve", plan_id]) == 2
    assert "needs a person" in capsys.readouterr().err
    assert plans.get(plan_id)["state"] == "pending"
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert cli.main(["plan", "approve", plan_id]) == 1
    assert plans.get(plan_id)["state"] == "pending"
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert cli.main(["plan", "approve", plan_id, "--note", "ok tonight"]) == 0
    out = capsys.readouterr().out
    assert "will: Unload io.homelab.plex" in out and "undo: service_start" in out
    p = plans.get(plan_id)
    assert p["state"] == "approved" and p["decision_note"] == "ok tonight"


def test_plan_list_show_and_reject(box, capsys):
    from homelab import cli

    plan_id = tools.call("service_stop", service="jellyfin")["plan_id"]
    assert cli.main(["plan", "list"]) == 0
    assert plan_id in capsys.readouterr().out
    assert cli.main(["plan", "show", plan_id, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["tool"] == "service_stop"
    assert cli.main(["plan", "reject", plan_id]) == 0
    assert plans.get(plan_id)["state"] == "rejected"
    assert cli.main(["plan", "approve", plan_id, "--yes"]) == 1
    assert "rejected, not pending" in capsys.readouterr().err
    assert cli.main(["plan", "list"]) == 0
    assert "No open plans" in capsys.readouterr().out
    assert cli.main(["plan", "show", "p-20990101-000000-0000"]) == 2


# --- launchd_install -------------------------------------------------------------


@pytest.fixture
def agents(box, tmp_path, monkeypatch):
    folder = tmp_path / "LaunchAgents"
    folder.mkdir()
    monkeypatch.setenv("LAUNCHD_PLIST_DIR", str(folder))
    return folder


def test_python_renders_a_plist_as_configure_launchd_does(tmp_path):
    import subprocess

    from homelab.adapters import launchd

    out = tmp_path / "rendered"
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()),
        "TEST_MODE": "1",
        "LAUNCHD_PLIST_DIR": str(out),
    }
    script = REPO / "scripts" / "automation" / "configure_launchd.sh"
    subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)
    rendered = sorted(out.glob("io.homelab.*.plist"))
    assert rendered
    for plist in rendered:
        assert launchd.render(plist.stem) == plist.read_text(), plist.name


def test_launchd_install_plans_a_job_not_installed_yet(agents):
    res = tools.call("launchd_install", service="snapshot")
    plan = res["data"]["plan"]
    assert res["status"] == "approval_required"
    assert "(not installed yet)" in plan["steps"][0]
    assert plan["rollback"] == ["service_stop(service='snapshot') unloads it again"]


def test_launchd_install_shows_the_diff_without_the_home_folder(agents):
    from homelab.adapters import launchd

    old = launchd.render("io.homelab.snapshot").replace("<integer>900", "<integer>60")
    (agents / "io.homelab.snapshot.plist").write_text(old)
    res = tools.call("launchd_install", service="snapshot")
    steps = res["data"]["plan"]["steps"]
    assert "  - <integer>60</integer>" in steps
    assert "  + <integer>900</integer>" in steps
    text = json.dumps(res)
    assert str(Path.home()) not in text and str(REPO) not in text
    assert "kept as" in res["data"]["plan"]["rollback"][0]


def test_launchd_install_with_nothing_to_change_makes_no_plan(agents):
    from homelab.adapters import launchd

    (agents / "io.homelab.snapshot.plist").write_text(
        launchd.render("io.homelab.snapshot")
    )
    res = tools.call("launchd_install", service="snapshot")
    assert res["status"] == "ok" and "nothing to do" in res["summary"]
    assert plans.plans() == []


@pytest.mark.parametrize("service", ["mcp", "tailscale", "colima"])
def test_launchd_install_refuses_the_server_the_tailnet_and_docker(agents, service):
    res = tools.call("launchd_install", service=service)
    assert res["status"] == "fail" and res["data"]["refused"]


def test_a_held_job_is_rendered_and_stays_held(agents, box):
    box.mini.held = {"io.homelab.media.watcher"}
    box.mini.install(box.tmp, pytest.MonkeyPatch())
    plan = tools.call("launchd_install", service="media_watcher")["data"]["plan"]
    assert any("held" in s for s in plan["steps"])
    assert plan["effects"] == ["Nothing starts or stops: a held job stays held"]


def test_an_approved_install_keeps_the_old_plist_and_runs_the_script(agents, box):
    from homelab.adapters import launchd

    old = launchd.render("io.homelab.snapshot") + "<!-- old -->\n"
    (agents / "io.homelab.snapshot.plist").write_text(old)
    res = run_plan(tools.call("launchd_install", service="snapshot"))
    assert res["status"] == "pending", res
    (job,) = box.submitted
    assert job["argv"][1].endswith("scripts/automation/configure_launchd.sh")
    assert job["argv"][2:] == ["snapshot"] and job["lock"] == "service:snapshot"
    assert (changes.backup_dir() / "io.homelab.snapshot.plist").read_text() == old


def test_an_installed_plist_changed_since_approval_is_refused(agents, box):
    plist = agents / "io.homelab.snapshot.plist"
    plist.write_text("<plist>one</plist>\n")
    res = tools.call("launchd_install", service="snapshot")
    approve(res["plan_id"])
    plist.write_text("<plist>two</plist>\n")
    ran = tools.call("plan_execute", plan_id=res["plan_id"])
    assert ran["status"] == "fail" and "changed since" in ran["summary"]
    assert box.submitted == []
