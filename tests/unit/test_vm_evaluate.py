#!/usr/bin/env python3
"""Tests for tests/e2e/vm/evaluate.py: how a rehearsal run is judged."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "evaluate", REPO / "tests/e2e/vm/evaluate.py"
)
assert spec and spec.loader
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

BEFORE = {
    "jobs": {
        "io.homelab.storage": {"pid": None, "status": 126},
        "io.homelab.mcp": {"pid": 10, "status": 0},
    }
}
AFTER = {
    "jobs": {
        "io.homelab.storage": {"pid": None, "status": 0},
        "io.homelab.mcp": {"pid": 11, "status": 0},
        "io.homelab.colima": {"pid": None, "status": 1},
    },
    "mcp_initialize_http": "200",
    "plex_identity_http": "200",
    "jellyfin_health": "Healthy",
    "plex_movies": 272,
    "plex_sections": ["Movies", "TV Shows"],
    "jellyfin_wizard_done": True,
    "jellyfin_version": "10.11.2",
    "jellyfin_series": 14,
    "immich_database_mode": "700",
}


def make_run(tmp_path: Path, before=BEFORE, after=AFTER, guard="RESULT: OK") -> Path:
    for phase, data in (("1-documents", before), ("2-after-reboot", after)):
        d = tmp_path / "vm" / phase
        d.mkdir(parents=True)
        (d / "summary.json").write_text(json.dumps(data))
    (tmp_path / "vm-guard.txt").write_text(guard)
    (tmp_path / "host-guard.txt").write_text("RESULT: OK")
    return tmp_path


def failed(checks):
    return [c["check"] for c in checks if c["required"] and not c["ok"]]


def test_good_run_passes_with_colima_expected_to_fail(tmp_path):
    checks, passed = ev.evaluate(make_run(tmp_path))
    assert passed, failed(checks)
    colima = next(c for c in checks if c["check"] == "io.homelab.colima")
    assert colima["ok"] is None and not colima["required"]


def test_job_still_blocked_after_reboot_fails(tmp_path):
    after = copy.deepcopy(AFTER)
    after["jobs"]["io.homelab.storage"]["status"] = 126
    checks, passed = ev.evaluate(make_run(tmp_path, after=after))
    assert not passed
    assert "io.homelab.storage" in failed(checks)


def test_mcp_down_fails(tmp_path):
    after = dict(AFTER, mcp_initialize_http="000")
    _, passed = ev.evaluate(make_run(tmp_path, after=after))
    assert not passed


def test_database_folder_chmod_fails(tmp_path):
    after = dict(AFTER, immich_database_mode="755")
    checks, passed = ev.evaluate(make_run(tmp_path, after=after))
    assert not passed
    assert "Immich database folder still 0700" in failed(checks)


def test_vm_guard_failure_fails(tmp_path):
    _, passed = ev.evaluate(
        make_run(tmp_path, guard="RESULT: FAIL - unexpected changes")
    )
    assert not passed


def test_restore_not_working_fails(tmp_path):
    after = dict(AFTER, plex_movies=0)
    checks, passed = ev.evaluate(make_run(tmp_path, after=after))
    assert not passed
    assert "Plex backup restored" in failed(checks)


def test_missing_reports_fail(tmp_path):
    _, passed = ev.evaluate(tmp_path)
    assert not passed


def test_known_issue_is_shown_not_judged(tmp_path):
    after = copy.deepcopy(AFTER)
    after["jobs"]["io.homelab.media.watcher"] = {"pid": None, "status": 1}
    checks, passed = ev.evaluate(make_run(tmp_path, after=after))
    assert passed, failed(checks)
    watcher = next(c for c in checks if c["check"] == "io.homelab.media.watcher")
    assert watcher["ok"] is None and "D21" in watcher["detail"]


def test_known_issue_job_blocked_by_d19_still_fails(tmp_path):
    after = copy.deepcopy(AFTER)
    after["jobs"]["io.homelab.media.watcher"] = {"pid": None, "status": 126}
    checks, passed = ev.evaluate(make_run(tmp_path, after=after))
    assert not passed
    assert "io.homelab.media.watcher" in failed(checks)


def test_d19_not_reproduced_is_info_only(tmp_path):
    before = {"jobs": {"io.homelab.mcp": {"pid": 1, "status": 0}}}
    checks, passed = ev.evaluate(make_run(tmp_path, before=before))
    assert passed
    d19 = checks[0]
    assert d19["ok"] is False and not d19["required"]


# --- Phase 2 ---------------------------------------------------------------------

PHASE2 = {
    "snapshots_by_job": 2,
    "job_interval_900": True,
    "unmounted": True,
    "remounted": True,
    "mcp": {
        "instructions_words": 307,
        "tools": sorted(ev.PHASE2_TOOLS | {"check_raid"}),
        "calls": {
            "system_overview": {"is_error": False, "status": "warn", "bytes": 1500},
            "history_query": {"is_error": False, "status": "ok", "bytes": 900},
        },
        "resources": ["homelab://manifest", "homelab://topology"],
        "prompts": ["triage", "weekly_maintenance"],
    },
    "opened": [3],
    "resolved": [3],
    "incidents": [
        {"id": 1, "component": "warmstore", "status": "open", "title": "warmstore"},
        {"id": 3, "component": "faststore", "status": "resolved", "title": "fast"},
    ],
    "history_samples": 4,
}


def with_phase2(tmp_path: Path, p2: dict) -> Path:
    run = make_run(tmp_path)
    d = run / "vm" / "phase2"
    d.mkdir(parents=True)
    (d / "phase2.json").write_text(json.dumps(p2))
    return run


def test_phase2_good_run_passes(tmp_path):
    checks, passed = ev.evaluate(with_phase2(tmp_path, PHASE2))
    assert passed, failed(checks)
    names = {c["check"] for c in checks}
    assert {"Unmounting faststore opens an incident", "Remounting resolves it"} <= names


def test_phase2_without_its_output_is_not_judged(tmp_path):
    checks, passed = ev.evaluate(make_run(tmp_path))
    assert passed and not any("Snapshot job" in c["check"] for c in checks)


def test_phase2_an_incident_that_never_opens_fails(tmp_path):
    p2 = copy.deepcopy(PHASE2)
    p2["opened"] = []
    checks, passed = ev.evaluate(with_phase2(tmp_path, p2))
    assert not passed
    assert "Unmounting faststore opens an incident" in failed(checks)


def test_phase2_an_incident_left_open_fails(tmp_path):
    p2 = copy.deepcopy(PHASE2)
    p2["resolved"] = []
    checks, passed = ev.evaluate(with_phase2(tmp_path, p2))
    assert failed(checks) == ["Remounting resolves it"]


def test_phase2_missing_tools_or_a_tool_error_fails(tmp_path):
    p2 = copy.deepcopy(PHASE2)
    p2["mcp"]["tools"] = ["system_overview"]
    p2["mcp"]["calls"]["history_query"]["status"] = "error"
    checks, _ = ev.evaluate(with_phase2(tmp_path, p2))
    assert {
        "MCP serves the Phase 2 tools",
        "Phase 2 tools answer with envelopes",
    } <= set(failed(checks))


# --- Phase 3 ---------------------------------------------------------------------


def _job(state):
    return {"job": {"job": {"state": state, "result": {"content": {"bytes": 10}}}}}


PHASE3 = {
    "no_token_http": "401",
    "scopes": {
        "observe": {
            "tools": ["system_overview"],
            "t1_seen": [],
            "restart_default": {"is_error": True},
        },
        "ops": {
            "tools": ["system_overview"],
            "t1_seen": sorted(ev.T1_PROBED),
            "restart_default": {"is_error": False, "data": {"dry_run": True}},
        },
    },
    "jellyfin": {
        "pid_before": "100",
        "pid_after": "200",
        "health": "Healthy",
        **_job("done"),
    },
    "plex": {"identity_http": "200", **_job("done")},
    "sudoers": {
        "install_rc": 0,
        "check_rc": 0,
        "diskutil_allowed": False,
        "other_value_allowed": False,
    },
    "power": {
        "dry": {"data": {"drift": {"displaysleep": {}}}},
        "run": {"status": "ok"},
        "displaysleep_after": "1",
    },
    "bundle": _job("done"),
    "audit": {
        "observe": {
            "data": {"calls": [{"client": "rehearsal-observe", "outcome": "denied"}]}
        },
        "ops": {"data": {"calls": [{"client": "rehearsal-ops", "outcome": "ok"}]}},
    },
    "runs": {"plex": ["1", "1"], "jellyfin": ["1", "1"]},
}


def with_phase3(tmp_path: Path, p3: dict) -> Path:
    run = make_run(tmp_path)
    d = run / "vm" / "phase3"
    d.mkdir(parents=True)
    (d / "phase3.json").write_text(json.dumps(p3))
    return run


def test_phase3_good_run_passes(tmp_path):
    checks, passed = ev.evaluate(with_phase3(tmp_path, PHASE3))
    assert passed, failed(checks)
    assert "A job survives an MCP server restart" in {c["check"] for c in checks}


def test_phase3_a_restart_that_keeps_the_same_pid_fails(tmp_path):
    p3 = copy.deepcopy(PHASE3)
    p3["jellyfin"]["pid_after"] = "100"
    checks, _ = ev.evaluate(with_phase3(tmp_path, p3))
    assert failed(checks) == ["service_restart restarts Jellyfin"]


def test_phase3_a_lost_job_or_a_leaky_scope_fails(tmp_path):
    p3 = copy.deepcopy(PHASE3)
    p3["plex"]["job"]["job"]["state"] = "lost"
    p3["scopes"]["observe"]["t1_seen"] = ["service_restart"]
    p3["sudoers"]["diskutil_allowed"] = True
    checks, _ = ev.evaluate(with_phase3(tmp_path, p3))
    assert {
        "A job survives an MCP server restart",
        "An observe token sees no T1 tool and can't call one",
        "The sudo rule installs, and only its pmset commands skip the password",
    } <= set(failed(checks))


def test_phase3_a_job_that_keeps_relaunching_fails_d32(tmp_path):
    p3 = copy.deepcopy(PHASE3)
    p3["runs"]["plex"] = ["3", "5"]
    checks, _ = ev.evaluate(with_phase3(tmp_path, p3))
    assert failed(checks) == ["Plex and Jellyfin jobs stay in the foreground (D32)"]


def test_phase3_a_refusal_missing_from_the_audit_fails(tmp_path):
    p3 = copy.deepcopy(PHASE3)
    p3["audit"]["observe"]["data"]["calls"] = []
    checks, _ = ev.evaluate(with_phase3(tmp_path, p3))
    assert failed(checks) == ["Every call is audited, refused ones too"]


# --- Phase 4 ---------------------------------------------------------------------

CORE = ["system_overview", "storage_status", "memory_recall"]
CORE_OPS = CORE + ["service_restart"]
REPORT = (
    "# Weekly maintenance, 2026-11-29\n\nRun at 05:00 by `local`.\n\n## Summary\n\n"
    "The model didn't answer: qwen3.5:9b isn't pulled: `ollama pull qwen3.5:9b`\n\n"
    "## Facts\n\n### system_overview\n\n**WARN**: 1 warning\n"
)
PHASE4 = {
    "ollama": {
        "installed": True,
        "version_http": "200",
        "listening": ["127.0.0.1:11434"],
    },
    "agent_check": {
        "rc": 1,
        "output": "model   ollama/qwen3.5:9b: qwen3.5:9b isn't pulled\n"
        "server  http://127.0.0.1:18765/mcp: 14 tools for this token\n",
    },
    "toolsets": {"core": CORE, "core_ops": CORE_OPS},
    "tools": {"core": CORE, "core_ops": CORE_OPS},
    "weekly": {
        "secret_rc": 0,
        "secret_output": "stored agent_weekly_token in the login Keychain",
        "report_path": "/Users/admin/Library/Application Support/homelab/agent/"
        "weekly_maintenance-2026-11-29-0500.md",
        "report": REPORT,
        "last_exit": "1",
        "audit": {
            "data": {
                "calls": [
                    {"client": "agent-weekly", "tool": "system_overview", "tier": "T0"}
                ]
            }
        },
    },
    "powermgmt": {
        "drifted_to": "9",
        "displaysleep_after": "1",
        "last_exit": "0",
        "check_rc": 0,
    },
}


def with_phase4(tmp_path: Path, p4: dict) -> Path:
    run = make_run(tmp_path)
    d = run / "vm" / "phase4"
    d.mkdir(parents=True)
    (d / "phase4.json").write_text(json.dumps(p4))
    return run


def phase4(**changes) -> dict:
    p4 = json.loads(json.dumps(PHASE4))
    for path, value in changes.items():
        part, key = path.split("__")
        p4[part][key] = value
    return p4


def test_phase4_good_run_passes(tmp_path):
    checks, passed = ev.evaluate(with_phase4(tmp_path, PHASE4))
    assert passed, failed(checks)
    names = {c["check"] for c in checks}
    assert "The weekly job writes its report under LaunchD" in names
    assert "io.homelab.powermgmt puts a drifted setting back itself" in names


def test_phase4_ollama_on_every_interface_fails(tmp_path):
    p4 = phase4(ollama__listening=["*:11434"])
    checks, passed = ev.evaluate(with_phase4(tmp_path, p4))
    assert not passed and "io.homelab.ollama serves on loopback only" in failed(checks)


def test_phase4_without_ollama_copied_in_is_not_judged(tmp_path):
    p4 = phase4(ollama__installed=False, ollama__version_http="000")
    checks, passed = ev.evaluate(with_phase4(tmp_path, p4))
    assert passed, failed(checks)


def test_phase4_a_toolset_that_leaks_fails(tmp_path):
    p4 = phase4(tools__core=CORE + ["service_restart"])
    checks, passed = ev.evaluate(with_phase4(tmp_path, p4))
    assert "A core token sees exactly the core toolset" in failed(checks)


def test_phase4_a_weekly_job_that_acts_or_writes_nothing_fails(tmp_path):
    acted = phase4()
    acted["weekly"]["audit"]["data"]["calls"].append(
        {"client": "agent-weekly", "tool": "service_restart", "tier": "T1"}
    )
    checks, _ = ev.evaluate(with_phase4(tmp_path / "a", acted))
    assert "The weekly job's calls are audited, and all are reads" in failed(checks)
    p4 = phase4(weekly__report="", weekly__report_path="")
    checks, _ = ev.evaluate(with_phase4(tmp_path / "b", p4))
    assert "The weekly job writes its report under LaunchD" in failed(checks)


def test_phase4_drift_left_in_place_fails(tmp_path):
    p4 = phase4(powermgmt__displaysleep_after="9", powermgmt__check_rc=1)
    checks, _ = ev.evaluate(with_phase4(tmp_path, p4))
    assert "io.homelab.powermgmt puts a drifted setting back itself" in failed(checks)


# --- Phase 5 ---------------------------------------------------------------------

OK = {"status": "ok", "summary": "done"}
PHASE5 = {
    "tools": ["service_stop", "config_set", "launchd_install", "plan_execute"],
    "landing": {
        "before": "200",
        "after_early": "200",
        "stopped": "000",
        "loaded_stopped": "no",
        "started": "200",
        "loaded_started": "yes",
        "plan": {"status": "approval_required", "plan_id": "p-1"},
        "early": {"status": "fail", "summary": "Refused: p-1 isn't approved yet"},
        "run": OK,
        "again": {"status": "fail", "summary": "Refused: p-1 has already run"},
    },
    "plex": {
        "stopped": "000",
        "running_stopped": "no",
        "loaded_stopped": "no",
        "started": "200",
        "loaded_started": "yes",
        "job": "done",
    },
    "config": {
        "have_yaml": False,
        "changed": {"status": "fail", "summary": "Refused: … changed since it was"},
        "run": OK,
        "local_env": 'HOMELAB_TIER_WARMSTORE_WARN_PCT="90"\n',
        "warn_pct_read_back": 90,
        "reset": OK,
        "local_files_after_reset": 0,
    },
    "approval": {
        "page": "400",
        "texted": "False",
        "notify_status": "recipient     not set (homelab notify setup)\n",
    },
    "install": {
        "job": "done",
        "drift_left": 0,
        "backup_has_drift": 1,
        "loaded": "yes",
        "plist_valid": "yes",
        "steps": ["Render …", "  - <!-- drifted -->"],
    },
}


def with_phase5(tmp_path: Path, p5: dict) -> Path:
    run = make_run(tmp_path)
    d = run / "vm" / "phase5"
    d.mkdir(parents=True)
    (d / "phase5.json").write_text(json.dumps(p5))
    return run


def phase5(**changes) -> dict:
    p5 = json.loads(json.dumps(PHASE5))
    for path, value in changes.items():
        part, key = path.split("__")
        p5[part][key] = value
    return p5


def test_phase5_good_run_passes(tmp_path):
    checks, passed = ev.evaluate(with_phase5(tmp_path, PHASE5))
    assert passed, failed(checks)
    assert "Plex stays stopped: its job is unloaded first" in {
        c["check"] for c in checks
    }


def test_phase5_a_plex_that_comes_back_on_its_own_fails(tmp_path):
    p5 = phase5(plex__running_stopped="yes", plex__stopped="200")
    checks, _ = ev.evaluate(with_phase5(tmp_path, p5))
    assert failed(checks) == ["Plex stays stopped: its job is unloaded first"]


def test_phase5_a_change_before_approval_fails(tmp_path):
    p5 = phase5(landing__early=OK, landing__after_early="000")
    checks, _ = ev.evaluate(with_phase5(tmp_path, p5))
    assert failed(checks) == ["A change is only a plan until a person approves it"]


def test_phase5_a_stale_plan_that_ran_fails(tmp_path):
    p5 = phase5(config__changed=OK)
    checks, _ = ev.evaluate(with_phase5(tmp_path, p5))
    assert failed(checks) == ["A plan whose value changed after approval is refused"]


def test_phase5_an_approval_page_behind_the_token_check_fails(tmp_path):
    p5 = phase5(approval__page="401")
    checks, _ = ev.evaluate(with_phase5(tmp_path, p5))
    assert failed(checks) == ["The approval page answers without a token"]


def test_phase5_before_approval_by_text_has_no_page_check(tmp_path):
    p5 = phase5()
    del p5["approval"]
    checks, passed = ev.evaluate(with_phase5(tmp_path, p5))
    assert passed and "The approval page answers without a token" not in {
        c["check"] for c in checks
    }


def test_phase5_a_tool_that_approves_fails(tmp_path):
    p5 = phase5()
    p5["tools"].append("plan_approve")
    checks, _ = ev.evaluate(with_phase5(tmp_path, p5))
    assert failed(checks) == ["An admin token sees the changes, and no tool approves"]
