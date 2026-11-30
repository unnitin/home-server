#!/usr/bin/env python3
"""Judge a deploy rehearsal (Phase 0 onward) from its output folder.

  evaluate.py RUN_DIR

Reads RUN_DIR/vm/{1-documents,2-after-reboot}/summary.json and the guard
reports, prints one line per check, writes RUN_DIR/result.json, and exits 1
if any required check failed.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# Jobs that can't succeed in a macOS VM, and why.
EXPECTED_IN_VM = {
    "io.homelab.colima": "macOS VMs can't run nested VMs, so no Colima/Docker",
    "io.homelab.compose.immich": "needs Docker (see io.homelab.colima)",
}
# Jobs that fail on the mini too, for a known reason outside Phase 0. Shown,
# not judged, so a rehearsal measures the deploy.
KNOWN = {
    "io.homelab.media.watcher": "D21, warmstore is offline so it cannot make folders",
}
BLOCKED = {126: "permission denied (D19)", 127: "command not found"}


def load(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def guard_ok(path: Path) -> bool | None:
    if not path.exists():
        return None
    return "RESULT: OK" in path.read_text()


def evaluate(run: Path) -> tuple[list[dict[str, Any]], bool]:
    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool | None, detail: str, required: bool = True) -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "required": required})

    before = load(run / "vm/1-documents/summary.json")
    after = load(run / "vm/2-after-reboot/summary.json")
    if before is None or after is None:
        check("reports present", False, "missing summary.json from the VM")
        return checks, False

    blocked_before = sorted(
        label for label, j in before["jobs"].items() if j["status"] == 126
    )
    check(
        "D19 reproduced with repo in ~/Documents",
        bool(blocked_before),
        (
            f"{len(blocked_before)} jobs exited 126"
            if blocked_before
            else "no job hit 126"
        ),
        required=False,
    )

    for label, job in sorted(after["jobs"].items()):
        status = job["status"]
        if label in EXPECTED_IN_VM:
            check(
                label,
                None,
                f"exit {status}: expected in a VM, {EXPECTED_IN_VM[label]}",
                required=False,
            )
        elif status in BLOCKED:
            check(label, False, f"exit {status}: {BLOCKED[status]}")
        elif label in KNOWN and status != 0:
            check(label, None, f"exit {status}: known, {KNOWN[label]}", required=False)
        else:
            state = "running" if job["pid"] else "not running"
            check(label, status == 0, f"exit {status}, {state}")

    mcp_code = after.get("mcp_initialize_http")
    check(  # from Phase 3 a request needs a token: 401 without one is an answer
        "MCP answers initialize on 127.0.0.1:18765",
        mcp_code in ("200", "401"),
        f"HTTP {mcp_code}" + (" (token required)" if mcp_code == "401" else ""),
    )
    check(
        "Plex answers",
        after.get("plex_identity_http") == "200",
        f"HTTP {after.get('plex_identity_http')}",
    )
    check(
        "Jellyfin healthy",
        after.get("jellyfin_health") == "Healthy",
        repr(after.get("jellyfin_health")),
    )
    if (
        after.get("plex_movies") is not None
        or after.get("jellyfin_wizard_done") is not None
    ):
        check(
            "Plex backup restored",
            (after.get("plex_movies") or 0) > 0,
            f"{after.get('plex_movies')} movies in the restored database, "
            f"sections {after.get('plex_sections')}",
        )
        check(
            "Jellyfin config restored",
            after.get("jellyfin_wizard_done") is True,
            f"setup wizard done: {after.get('jellyfin_wizard_done')}, "
            f"version {after.get('jellyfin_version')}, "
            f"{after.get('jellyfin_series')} series",
        )
    check(
        "Immich database folder still 0700",
        after.get("immich_database_mode") == "700",
        f"mode {after.get('immich_database_mode')}",
    )
    p3 = load(run / "vm" / "phase3" / "phase3.json")
    if p3 is not None:
        evaluate_phase3(p3, check)
    p4 = load(run / "vm" / "phase4" / "phase4.json")
    if p4 is not None:
        evaluate_phase4(p4, check)
    p5 = load(run / "vm" / "phase5" / "phase5.json")
    if p5 is not None:
        evaluate_phase5(p5, check)
    p2 = load(run / "vm" / "phase2" / "phase2.json")
    if p2 is not None:
        evaluate_phase2(p2, check)
    vm_guard = guard_ok(run / "vm-guard.txt")
    check(
        "VM faststore unchanged by deploy and boot",
        vm_guard,
        "data_guard verify inside the VM",
    )
    host_guard = guard_ok(run / "host-guard.txt")
    if host_guard is not None:
        check("Host real data unchanged", host_guard, "data_guard verify on the mini")

    passed = all(c["ok"] for c in checks if c["required"])
    return checks, passed


PHASE2_TOOLS = {
    "system_overview",
    "storage_status",
    "storage_plan_recovery",
    "service_status",
    "history_query",
    "incident_list",
    "memory_recall",
    "memory_note",
    "docs_search",
    "runbook_get",
    "media_items",
}


def evaluate_phase2(p2: dict[str, Any], check) -> None:
    """The Phase 2 acceptance, as measured inside the VM (guest/phase2_checks.sh)."""
    check(
        "Snapshot job wrote the state database",
        p2.get("snapshots_by_job", 0) >= 1,
        f"{p2.get('snapshots_by_job')} snapshots before the checks",
    )
    check(
        "Snapshot job runs every 15 minutes",
        p2.get("job_interval_900"),
        "launchctl print: run interval = 900 seconds",
    )
    mcp = p2.get("mcp") or {}
    missing = PHASE2_TOOLS - set(mcp.get("tools") or [])
    check(
        "MCP serves the Phase 2 tools",
        bool(mcp) and not missing,
        f"{len(mcp.get('tools') or [])} tools"
        + (f", missing {sorted(missing)}" if missing else ""),
    )
    calls = mcp.get("calls") or {}
    broken = sorted(
        n
        for n, c in calls.items()
        if c.get("is_error") or c.get("status") in (None, "error")
    )
    check(
        "Phase 2 tools answer with envelopes",
        bool(calls) and not broken,
        "all answered" if not broken else f"errors: {broken}",
    )
    overview = calls.get("system_overview") or {}
    check(
        "system_overview under 2 KB",
        0 < (overview.get("bytes") or 0) < 2048,
        f"{overview.get('bytes')} bytes",
        required=False,
    )
    check(
        "Instructions and context served",
        (mcp.get("instructions_words") or 0) > 0
        and "homelab://topology" in (mcp.get("resources") or [])
        and "triage" in (mcp.get("prompts") or []),
        f"{mcp.get('instructions_words')} words, {len(mcp.get('resources') or [])} "
        f"resources, {len(mcp.get('prompts') or [])} prompts",
    )
    rows = {r["id"]: r for r in p2.get("incidents") or []}
    opened = [rows.get(i) for i in p2.get("opened") or []]
    fast = [r for r in opened if r and r["component"] == "faststore"]
    check(
        "Unmounting faststore opens an incident",
        p2.get("unmounted") and bool(fast),
        f"unmounted: {p2.get('unmounted')}, opened: "
        + ", ".join(f"#{r['id']} {r['title']}" for r in opened if r),
    )
    resolved = set(p2.get("resolved") or [])
    check(
        "Remounting resolves it",
        p2.get("remounted") and bool(fast) and all(r["id"] in resolved for r in fast),
        f"remounted: {p2.get('remounted')}, resolved: {sorted(resolved)}",
    )
    check(
        "History answers from the snapshots",
        (p2.get("history_samples") or 0) >= 2,
        f"{p2.get('history_samples')} samples of storage.faststore.mounted",
    )


T1_PROBED = {
    "service_restart",
    "service_start",
    "media_process",
    "power_ensure",
    "logs_collect",
    "memory_note",
}


def _job_state(block: dict) -> str:
    return (((block or {}).get("job") or {}).get("job") or {}).get("state", "")


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def evaluate_phase3(p3: dict[str, Any], check) -> None:
    """The Phase 3 acceptance, as measured inside the VM (guest/phase3_checks.sh)."""
    check(
        "A request without a token is refused",
        p3.get("no_token_http") == "401",
        f"HTTP {p3.get('no_token_http')}",
    )
    sc = p3.get("scopes") or {}
    obs, ops = sc.get("observe") or {}, sc.get("ops") or {}
    obs_restart = obs.get("restart_default") or {}
    check(
        "An observe token sees no T1 tool and can't call one",
        bool(obs.get("tools"))
        and not obs.get("t1_seen")
        and obs_restart.get("is_error"),
        f"{len(obs.get('tools') or [])} tools, T1 seen: {obs.get('t1_seen')}, "
        f"restart refused: {obs_restart.get('is_error')}",
    )
    ops_restart = ops.get("restart_default") or {}
    check(
        "An ops token sees the actions, and they default to a dry run",
        set(ops.get("t1_seen") or []) == T1_PROBED
        and (ops_restart.get("data") or {}).get("dry_run") is True,
        f"T1 seen: {len(ops.get('t1_seen') or [])}/{len(T1_PROBED)}, default: "
        f"{(ops_restart.get('data') or {}).get('dry_run')}",
    )
    jf = p3.get("jellyfin") or {}
    check(
        "service_restart restarts Jellyfin",
        _job_state(jf) == "done"
        and jf.get("pid_before") not in (None, "")
        and jf.get("pid_after") not in (None, "", jf.get("pid_before"))
        and "Healthy" in (jf.get("health") or ""),
        f"job {_job_state(jf) or 'none'}, PID {jf.get('pid_before')} -> "
        f"{jf.get('pid_after')}, health {jf.get('health')!r}",
    )
    px = p3.get("plex") or {}
    check(
        "A job survives an MCP server restart",
        _job_state(px) == "done" and px.get("identity_http") == "200",
        f"Plex restart job {_job_state(px) or 'none'} after kickstart -k of the "
        f"server, Plex HTTP {px.get('identity_http')}",
    )
    rows = [
        row
        for part in ((p3.get("audit") or {}).get(k) for k in ("observe", "ops"))
        for row in (((part or {}).get("data") or {}).get("calls") or [])
    ]
    clients = {r.get("client") for r in rows}
    denied = [r for r in rows if r.get("outcome") == "denied"]
    check(
        "Every call is audited, refused ones too",
        {"rehearsal-observe", "rehearsal-ops"} <= clients and bool(denied),
        f"{len(rows)} rows, clients {sorted(c for c in clients if c)}, "
        f"{len(denied)} denied",
    )
    su = p3.get("sudoers") or {}
    check(
        "The sudo rule installs, and only its pmset commands skip the password",
        su.get("install_rc") == 0
        and su.get("check_rc") == 0
        and su.get("diskutil_allowed") is False
        and su.get("other_value_allowed") is False,
        f"install {su.get('install_rc')}, check {su.get('check_rc')}, diskutil "
        f"without a password: {su.get('diskutil_allowed')}, other pmset use: "
        f"{su.get('other_value_allowed')}",
    )
    pw = p3.get("power") or {}
    dry = (pw.get("dry") or {}).get("data") or {}
    check(
        "power_ensure puts a drifted setting back",
        "displaysleep" in (dry.get("drift") or {})
        and (pw.get("run") or {}).get("status") == "ok"
        and pw.get("displaysleep_after") == "1",
        f"drift {sorted(dry.get('drift') or [])}, run "
        f"{(pw.get('run') or {}).get('status')}, displaysleep now "
        f"{pw.get('displaysleep_after')}",
    )
    bundle = p3.get("bundle") or {}
    result = ((bundle.get("job") or {}).get("job") or {}).get("result") or {}
    check(
        "logs_collect builds a bundle",
        _job_state(bundle) == "done",
        f"job {_job_state(bundle) or 'none'}"
        + (f", {(result.get('content') or {}).get('bytes')} bytes" if result else ""),
    )
    runs = p3.get("runs") or {}
    steady = all(
        _int(a) > 0 and _int(a) == _int(b)
        for a, b in (runs.get("plex", [None, None]), runs.get("jellyfin", [None, None]))
    )
    check(
        "Plex and Jellyfin jobs stay in the foreground (D32)",
        steady,
        f"runs over the checks: plex {runs.get('plex')}, "
        f"jellyfin {runs.get('jellyfin')}",
    )


def evaluate_phase4(p4: dict[str, Any], check) -> None:
    """Phase 4 on the deploy, as measured inside the VM (guest/phase4_checks.sh)."""
    ol = p4.get("ollama") or {}
    listening = ol.get("listening") or []
    check(
        "io.homelab.ollama serves on loopback only",
        ol.get("version_http") == "200"
        and bool(listening)
        and all(a.startswith("127.0.0.1:") for a in listening)
        if ol.get("installed")
        else None,
        f"HTTP {ol.get('version_http')}, listening on {listening}"
        if ol.get("installed")
        else "Ollama wasn't copied into the VM",
        required=bool(ol.get("installed")),
    )
    ac = p4.get("agent_check") or {}
    check(
        "The harness runs on the VM's Python 3.11 and reaches the server",
        "tools for this token" in (ac.get("output") or ""),
        (ac.get("output") or "").strip().splitlines()[-1:][0][:160]
        if (ac.get("output") or "").strip()
        else "no output",
    )
    sets = p4.get("toolsets") or {}
    tools = p4.get("tools") or {}
    for name in ("core", "core_ops"):
        want, got = sorted(sets.get(name) or []), sorted(tools.get(name) or [])
        check(
            f"A {name} token sees exactly the {name} toolset",
            bool(want) and got == want,
            f"{len(got)} tools, {len(want)} in the policy"
            + (f"; differ: {sorted(set(got) ^ set(want))}" if got != want else ""),
        )
    wk = p4.get("weekly") or {}
    report = wk.get("report") or ""
    check(
        "The weekly token goes into the Keychain",
        wk.get("secret_rc") == 0,
        (wk.get("secret_output") or "").strip().splitlines()[-1:][0][:160]
        if (wk.get("secret_output") or "").strip()
        else f"exit {wk.get('secret_rc')}",
    )
    check(
        "The weekly job writes its report under LaunchD",
        report.startswith("# Weekly maintenance, ")
        and "## Facts" in report
        and "### system_overview" in report,
        f"{wk.get('report_path') or 'no report'}, job exit {wk.get('last_exit')}",
    )
    check(
        "Its report goes to the state dir while warmstore is offline",
        "/Library/Application Support/homelab/agent/" in (wk.get("report_path") or ""),
        wk.get("report_path") or "no report",
    )
    check(  # no model is pulled in the VM: the facts must stand without it
        "With no model, the report still has the facts and says why",
        "The model didn't answer" in report or "deferred it" in report,
        next(
            (line for line in report.splitlines() if "model" in line.lower()),
            "no line about the model",
        )[:160],
    )
    calls = (((wk.get("audit") or {}).get("data") or {}).get("calls")) or []
    tools_called = sorted({c.get("tool") for c in calls if c.get("tool")})
    check(
        "The weekly job's calls are audited, and all are reads",
        bool(calls) and all(c.get("tier") in (None, "T0") for c in calls),
        f"{len(calls)} calls: {', '.join(tools_called)[:200]}",
    )
    pm = p4.get("powermgmt") or {}
    check(
        "io.homelab.powermgmt puts a drifted setting back itself",
        pm.get("drifted_to") not in (None, "", "1")
        and pm.get("displaysleep_after") == "1"
        and pm.get("check_rc") == 0,
        f"displaysleep {pm.get('drifted_to')} -> {pm.get('displaysleep_after')}, "
        f"job exit {pm.get('last_exit')}, --check exit {pm.get('check_rc')}",
    )


def evaluate_phase5(p5: dict[str, Any], check) -> None:
    """Phase 5's changes, run for real inside the VM (guest/phase5_checks.sh)."""
    tools = p5.get("tools") or []
    check(
        "An admin token sees the changes, and no tool approves",
        {"service_stop", "config_set", "launchd_install", "plan_execute"} <= set(tools)
        and not any("approve" in t or "reject" in t for t in tools),
        f"{len(tools)} tools",
    )
    la = p5.get("landing") or {}
    early, run, again = (
        la.get("early") or {},
        la.get("run") or {},
        la.get("again") or {},
    )
    check(
        "A change is only a plan until a person approves it",
        (la.get("plan") or {}).get("status") == "approval_required"
        and early.get("status") == "fail"
        and la.get("after_early") == la.get("before") == "200",
        f"plan {(la.get('plan') or {}).get('status')}, before approval: "
        f"{early.get('summary')!s:.80}; page {la.get('after_early')}",
    )
    check(
        "An approved service_stop unloads the job, once",
        run.get("status") == "ok"
        and la.get("loaded_stopped") == "no"
        and la.get("stopped") != "200"
        and again.get("status") == "fail",
        f"run: {run.get('summary')!s:.80}; loaded {la.get('loaded_stopped')}, page "
        f"{la.get('stopped')}; again: {again.get('summary')!s:.60}",
    )
    check(
        "service_start loads a stopped job again",
        la.get("loaded_started") == "yes" and la.get("started") == "200",
        f"loaded {la.get('loaded_started')}, page {la.get('started')}",
    )
    ap = p5.get("approval")
    if ap is not None:  # REF has approval by text (homelab/notify.py)
        check(
            "The approval page answers without a token",
            ap.get("page") == "400",
            f"/approve/<plan_id> without the code: HTTP {ap.get('page')}",
        )
        check(
            "With no recipient set, a plan isn't texted",
            ap.get("texted") == "False"
            and "not set" in (ap.get("notify_status") or ""),
            f"texted {ap.get('texted')}; "
            f"{(ap.get('notify_status') or '').strip().splitlines()[:1]}",
        )
    px = p5.get("plex") or {}
    check(
        "Plex stays stopped: its job is unloaded first",
        px.get("job") == "done"
        and px.get("running_stopped") == "no"
        and px.get("loaded_stopped") == "no"
        and px.get("stopped") != "200",
        f"job {px.get('job')}, running {px.get('running_stopped')}, loaded "
        f"{px.get('loaded_stopped')}, /identity {px.get('stopped')} after 90 s",
    )
    check(
        "service_start brings Plex back through its job",
        px.get("loaded_started") == "yes" and px.get("started") == "200",
        f"loaded {px.get('loaded_started')}, /identity {px.get('started')}",
    )
    cf = p5.get("config") or {}
    changed = cf.get("changed") or {}
    check(
        "A plan whose value changed after approval is refused",
        changed.get("status") == "fail"
        and "changed since" in (changed.get("summary") or ""),
        (changed.get("summary") or "no result")[:120],
    )
    check(
        "config_set writes the override without PyYAML, and resets it",
        (cf.get("run") or {}).get("status") == "ok"
        and 'HOMELAB_TIER_WARMSTORE_WARN_PCT="90"' in (cf.get("local_env") or "")
        and cf.get("warn_pct_read_back") == 90
        and (cf.get("reset") or {}).get("status") == "ok"
        and cf.get("local_files_after_reset") == 0,
        f"PyYAML {'present' if cf.get('have_yaml') else 'absent'}; read back "
        f"{cf.get('warn_pct_read_back')}; files after reset "
        f"{cf.get('local_files_after_reset')}",
    )
    li = p5.get("install") or {}
    check(
        "launchd_install puts a drifted plist back and keeps the old one",
        li.get("job") == "done"
        and li.get("drift_left") == 0
        and li.get("backup_has_drift", 0) >= 1
        and li.get("loaded") == "yes"
        and li.get("plist_valid") == "yes"
        and any("drifted" in str(st) for st in li.get("steps") or []),
        f"job {li.get('job')}, drift left {li.get('drift_left')}, backup "
        f"{li.get('backup_has_drift')}, loaded {li.get('loaded')}",
    )


def main() -> int:
    run = Path(sys.argv[1])
    checks, passed = evaluate(run)
    mark = {True: "PASS", False: "FAIL", None: "----"}
    for c in checks:
        opt = "" if c["required"] else " (info)"
        print(f"{mark[c['ok']]}  {c['check']}{opt}: {c['detail']}")
    print(f"\nREHEARSAL: {'PASS' if passed else 'FAIL'}  ({run})")
    (run / "result.json").write_text(
        json.dumps({"passed": passed, "checks": checks}, indent=2)
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
