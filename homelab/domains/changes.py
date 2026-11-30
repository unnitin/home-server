"""The T2 changes: each becomes a plan a person approves (docs/mcp-refactor/05).

Calling a T2 tool changes nothing. `propose` works out exactly what the change
would do (its `prepare` half), stores that as a plan, and answers
`approval_required` with the plan's id, steps, effects and rollback, and texts
the person a code for it (homelab/notify.py). They approve it out of band,
never through a tool: with that code (the harness, or the text's link to
/approve), or on the mini:

    python3 -m homelab plan approve p-20261129-101500-ab12

`plan_execute(plan_id)` then prepares the change again from the same arguments
and runs it (its `execute` half) only if that still gives exactly what was
approved: the same `bound`, by hash. A plan runs once, and not after it expires.

Each change:
- prepare(**args) -> Prepared, or an envelope when there's nothing to plan
  (unknown, refused, nothing to do). It only reads;
- execute(bound) -> an envelope: does exactly `bound`, as a job when it's slow.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Union

from homelab import audit, config, jobs, notify, plans, policy
from homelab import result as R
from homelab.adapters import launchd
from homelab.domains import actions

APPROVE = "python3 -m homelab plan approve {id}"
REJECT = "python3 -m homelab plan reject {id}"


@dataclass
class Prepared:
    bound: dict[str, Any]  # exactly what execute will do: hashed into the plan
    summary: str  # "Stop plex", without the plan's own wording
    steps: list[str]
    effects: list[str] = field(default_factory=list)
    rollback: list[str] = field(default_factory=list)
    checks: list[dict] = field(default_factory=list)


Outcome = Union[Prepared, dict]


@dataclass(frozen=True)
class Change:
    prepare: Callable[..., Outcome]
    execute: Callable[[dict[str, Any]], dict]


# --- service_stop --------------------------------------------------------------


def _stop_effects(m: config.Manifest, service: str) -> list[str]:
    out = [
        f"https :{mp.https} on the tailnet stops answering"
        for mp in m.remote_access.tailscale_serve
        if mp.service == service
    ]
    out += [
        f"{name} depends on {service}"
        for name, s in m.services.items()
        if service in s.depends_on
    ]
    out.append(
        f"It stays stopped until service_start(service='{service}') or the mini "
        "restarts (its LaunchD job stays installed)"
    )
    return out


def prepare_service_stop(service: str) -> Outcome:
    m = config.load()
    if service not in m.services:
        return R.error(f"unknown service {service!r}")
    svc = m.services[service]
    refused = actions._not_here(m, "service_stop", service)
    if refused:
        return refused
    label = svc.launchd
    job = launchd.job(label) if label else None
    loaded = bool(job and job.loaded)
    steps: list[str] = []
    if svc.kind == "native_app":
        up = actions.service_up(m, service)
        if not up and not loaded:
            return R.make(
                [], {"stopped": True}, summary=f"{service} is already stopped"
            )
        method = "native_app"
        if loaded:
            steps.append(
                f"Unload {label} (launchctl bootout), so it doesn't start {svc.app} "
                "again"
            )
        steps.append(f"Quit {svc.app}: TERM to its processes, KILL after 30 s")
    elif svc.kind == "compose":
        method = "compose"
        steps.append(
            f"docker compose stop: stop {service}'s containers, keeping them as they "
            "are (nothing removed or recreated)"
        )
    elif label:
        if job and job.held:
            return R.make(
                [],
                {"stopped": True},
                summary=f"{label} is held (launchctl disable): already stopped",
            )
        if not loaded:
            return R.make(
                [], {"stopped": True}, summary=f"{label} isn't loaded: already stopped"
            )
        method = "launchd"
        what = "stop it and unload its job" if job and job.running else "unload it"
        steps.append(f"launchctl bootout {label}: {what}")
        if svc.kind == "job":
            steps.append("Its schedule stops too, until it's loaded again")
    else:
        return R.error(f"{service} has nothing to stop")
    return Prepared(
        bound={"service": service, "method": method, "label": label},
        summary=f"Stop {service}",
        steps=steps,
        effects=_stop_effects(m, service),
        rollback=[f"service_start(service='{service}')"],
    )


def execute_service_stop(bound: dict[str, Any]) -> dict:
    m = config.load()
    service, method, label = bound["service"], bound["method"], bound["label"]
    svc = m.services[service]
    lock = policy.load().lock_key("service_stop", {"service": service})
    if method == "native_app":
        script = config.REPO / "scripts" / "services" / "stop_native_app.sh"
        job = jobs.submit(
            "service_stop",
            ["bash", str(script), service],
            tool="service_stop",
            args={"service": service},
            lock=lock,
            timeout=180,
        )
        return actions._started(job, f"Stopping {service}: job {job['id']}")
    if method == "compose":
        compose = config.REPO / (svc.compose_dir or "") / "docker-compose.yml"
        job = jobs.submit(
            "service_stop",
            ["docker", "compose", "-f", str(compose), "stop"],
            tool="service_stop",
            args={"service": service},
            lock=lock,
            timeout=300,
        )
        return actions._started(job, f"Stopping {service}: job {job['id']}")
    with jobs.lock_now(f"res-{lock}") as free:
        if not free:
            return actions._refused(
                "service_stop", f"another change to {service} is running"
            )
        return actions._run_sync(
            "service_stop",
            ["launchctl", "bootout", f"{launchd.domain()}/{label}"],
            f"Stopped {label} and unloaded it",
        )


# --- config_set ----------------------------------------------------------------


@dataclass(frozen=True)
class Setting:
    kind: type  # int or str
    applies: str  # when the new value takes effect
    low: Optional[int] = None
    high: Optional[int] = None
    pattern: Optional[str] = None


THRESHOLD = (
    "storage_status and system_overview use it at once, the diagnostics at their "
    "next run"
)
DEFAULT = "default"  # config_set's value for "remove the override"


def settable(m: Optional[config.Manifest] = None) -> dict[str, Setting]:
    """The keys config_set may change: tuning, never a path, port, label or
    mapping (those stay for a person to edit in homelab.local.yaml)."""
    m = m or config.load()
    keys: dict[str, Setting] = {}
    for tier in m.storage.tiers:
        for name in ("warn_pct", "crit_pct"):
            keys[f"storage.tiers.{tier}.{name}"] = Setting(int, THRESHOLD, 1, 100)
    keys["host.name"] = Setting(
        str, "shown at once", pattern=r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,39}"
    )
    return keys


def _dig(data: dict[str, Any], path: list[str]) -> tuple[bool, Any]:
    node: Any = data
    for part in path:
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _with(data: dict[str, Any], path: list[str], value: Any) -> dict[str, Any]:
    """A copy with path set to value (None: removed, and empty parents with it)."""
    out = json.loads(json.dumps(data))
    node = out
    parents = []
    for part in path[:-1]:
        parents.append((node, part))
        node = node.setdefault(part, {})
        if not isinstance(node, dict):
            raise ValueError(f"{'.'.join(path)}: {part} isn't a mapping here")
    if value is None:
        node.pop(path[-1], None)
        for parent, part in reversed(parents):
            if parent.get(part) == {}:
                parent.pop(part)
    else:
        node[path[-1]] = value
    return out


def _coerce(key: str, spec: Setting, value: str) -> tuple[Any, Optional[str]]:
    text = value.strip()
    if spec.kind is int:
        if not re.fullmatch(r"-?\d{1,6}", text):
            return None, f"{key} is a whole number: {value!r}"
        number = int(text)
        if spec.low is not None and number < spec.low:
            return None, f"{key} is at least {spec.low}"
        if spec.high is not None and number > spec.high:
            return None, f"{key} is at most {spec.high}"
        return number, None
    if spec.pattern and not re.fullmatch(spec.pattern, text):
        return None, f"{key}: letters, digits, spaces, '.', '_' or '-' (max 40)"
    return text, None


def prepare_config_set(key: str, value: str) -> Outcome:
    cdir = config.CONFIG_DIR
    m = config.load(cdir)
    keys = settable(m)
    if key not in keys:
        return actions._refused(
            "config_set",
            f"{key} isn't a setting config_set changes",
            hints=(
                "Settable: " + ", ".join(sorted(keys)),
                "Anything else: edit config/homelab.local.yaml on the mini, then "
                "python3 -m homelab config render",
            ),
        )
    spec = keys[key]
    path = key.split(".")
    try:
        overrides = config.local_overrides(cdir)
    except ValueError as err:
        return actions._refused("config_set", str(err))
    base = config.read_json(cdir / config.JSON_FILE)
    _, base_value = _dig(base, path)
    overridden, local_value = _dig(overrides, path)
    effective = local_value if overridden else base_value
    if value.strip().lower() == DEFAULT:
        new, after = None, base_value
        if not overridden:
            return R.make(
                [],
                {"key": key, "value": base_value},
                summary=f"{key} isn't overridden: it's the manifest's {base_value}",
            )
    else:
        new, problem = _coerce(key, spec, value)
        if problem:
            return R.error(problem)
        after = new
        if overridden and local_value == new:
            return R.make(
                [], {"key": key, "value": new}, summary=f"{key} is already {new}"
            )
    try:
        config.local_outputs(_with(overrides, path, new), cdir)
    except ValueError as err:
        reason = str(err).splitlines()
        return actions._refused(
            "config_set",
            f"{key} = {after} would make the manifest invalid: "
            + " ".join(line.strip() for line in reason[1:3] or reason)[:120],
        )
    where = config.LOCAL_MANIFEST
    steps = [
        f"{key}: {effective} -> {after}"
        + (" (back to the manifest's value)" if new is None else ""),
        f"Write config/{where} and render homelab.local.json and homelab.local.env "
        "from it",
    ]
    effects = [f"Takes effect: {spec.applies}"]
    yaml_path = cdir / where
    if yaml_path.exists() and "#" in yaml_path.read_text(encoding="utf-8"):
        effects.append(
            f"{where} is written again from its values: its comments aren't kept "
            f"(the old file is kept as {where}.bak)"
        )
    undo_value = effective if overridden else DEFAULT
    undo = f"config_set(key='{key}', value='{undo_value}')"
    return Prepared(
        bound={"key": key, "before": effective, "value": new, "overridden": overridden},
        summary=f"Set {key} to {after}",
        steps=steps,
        effects=effects,
        rollback=[undo],
    )


def execute_config_set(bound: dict[str, Any]) -> dict:
    cdir = config.CONFIG_DIR
    key, new = bound["key"], bound["value"]
    lock = policy.load().lock_key("config_set", {}) or "config"
    with jobs.lock_now(f"res-{lock}") as free:
        if not free:
            return actions._refused("config_set", "another config_set is running")
        try:
            overrides = config.local_overrides(cdir)
            written = config.write_local(_with(overrides, key.split("."), new), cdir)
        except (ValueError, OSError) as err:
            return R.make(
                [R.check("config_set.failed", "fail", str(err)[:180], "config")],
                status="fail",
            )
    shown = new if new is not None else "the manifest's value"
    return R.make(
        [],
        {"key": key, "value": new, "written": [p.name for p in written]},
        summary=f"Set {key} to {shown} in {config.LOCAL_MANIFEST}",
        hints=[f"Takes effect: {settable()[key].applies}"],
    )


# --- launchd_install -----------------------------------------------------------

DIFF_LINES = 15


def _shown(text: str) -> str:
    """A plist as a person reads it: the checkout, home and user as placeholders."""
    import pwd

    home = str(Path.home())
    return (
        text.replace(str(config.REPO), "<repo>")
        .replace(home, "~")
        .replace(pwd.getpwuid(os.getuid()).pw_name, "<user>")
    )


def _digest(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def backup_dir() -> Path:
    return jobs.home() / "launchd-backup"


def prepare_launchd_install(service: str) -> Outcome:
    m = config.load()
    if service not in m.services:
        return R.error(f"unknown service {service!r}")
    svc = m.services[service]
    label = svc.launchd
    if not label:
        return R.error(f"{service} has no LaunchD job")
    refused = actions._not_here(m, "launchd_install", service)
    if refused:
        return refused
    if not launchd.template(label).is_file():
        return R.error(f"no template for {label} in launchd/")
    rendered = launchd.render(label)
    path = launchd.installed(label)
    current = path.read_text(encoding="utf-8") if path else None
    job = launchd.job(label)
    if current == rendered and (job.loaded or job.held):
        return R.make(
            [],
            {"label": label, "installed": True},
            summary=f"{label} is installed from its template and loaded: nothing to do",
        )
    target = f"~/Library/LaunchAgents/{label}.plist"
    steps = [
        f"Render launchd/{label}.plist into {target}"
        + (" (not installed yet)" if current is None else "")
    ]
    if current is not None and current != rendered:
        diff = [
            line
            for line in difflib.unified_diff(
                _shown(current).splitlines(),
                _shown(rendered).splitlines(),
                "installed",
                "template",
                n=0,
                lineterm="",
            )
            if not line.startswith(("---", "+++", "@@"))
        ]
        steps += [f"  {line[0]} {line[1:].strip()}" for line in diff[:DIFF_LINES]]
        if len(diff) > DIFF_LINES:
            steps.append(f"  … {len(diff) - DIFF_LINES} more changed lines")
    if job.held:
        steps.append(f"{label} is held (launchctl disable): rendered, not loaded")
        effects = ["Nothing starts or stops: a held job stays held"]
    else:
        steps.append("Load it again: launchctl bootout, then bootstrap and enable")
        effects = (
            [f"{svc.app} keeps running: only its job's watcher starts again"]
            if svc.kind == "native_app"
            else [f"If {label} is running, it stops and starts again"]
        )
    rollback = (
        [
            f"The plist it replaces is kept as {backup_dir() / (label + '.plist')}. "
            "To put it back: launchctl bootout gui/$(id -u)/" + label + ", copy it "
            f"to {target}, then launchctl bootstrap gui/$(id -u) {target}"
        ]
        if current is not None
        else [f"service_stop(service='{service}') unloads it again"]
    )
    return Prepared(
        bound={
            "service": service,
            "label": label,
            "template": _digest(rendered),
            "installed": _digest(current),
            "held": job.held,
        },
        summary=f"Install {label} from its template",
        steps=steps,
        effects=effects,
        rollback=rollback,
    )


def execute_launchd_install(bound: dict[str, Any]) -> dict:
    service, label = bound["service"], bound["label"]
    path = launchd.installed(label)
    if path is not None:
        folder = backup_dir()
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, folder / path.name)
    script = config.REPO / "scripts" / "automation" / "configure_launchd.sh"
    job = jobs.submit(
        "launchd_install",
        ["bash", str(script), label.removeprefix("io.homelab.")],
        tool="launchd_install",
        args={"service": service},
        lock=policy.load().lock_key("launchd_install", {"service": service}),
        timeout=180,
    )
    return actions._started(job, f"Installing {label}: job {job['id']}")


# --- the T2 tools themselves --------------------------------------------------


def service_stop(service: str) -> dict:
    """Stop a service until it's started again (T2: a plan a person approves)."""
    return propose("service_stop", service=service)


def config_set(key: str, value: str) -> dict:
    """Change a setting in homelab.local.yaml (T2: a plan a person approves)."""
    return propose("config_set", key=key, value=value)


def launchd_install(service: str) -> dict:
    """Install a service's LaunchD job from its template and load it again (T2)."""
    return propose("launchd_install", service=service)


CHANGES: dict[str, Change] = {
    "service_stop": Change(prepare_service_stop, execute_service_stop),
    "config_set": Change(prepare_config_set, execute_config_set),
    "launchd_install": Change(prepare_launchd_install, execute_launchd_install),
}


# --- plans ---------------------------------------------------------------------


def plan_view(p: dict[str, Any]) -> dict[str, Any]:
    view = {
        "plan_id": p["id"],
        "tool": p["tool"],
        "state": p["state"],
        "summary": p["summary"],
        "steps": p["steps"],
        "effects": p["effects"],
        "rollback": p["rollback"],
        "requested_by": p["requested_by"],
        "created": p["created_at"],
        "expires": p["expires_at"],
    }
    for key in ("decided_by", "decided_at", "executed_at", "job_id", "outcome"):
        if p.get(key):
            view[key] = p[key]
    if p.get("notified"):  # never the code: it went to the person's phone only
        view["texted"] = p["notified"] == "imessage"
    if p.get("decision_note"):
        view["note"] = R.untrusted("plan.note", p["decision_note"])
    if p.get("error"):
        view["error"] = p["error"]
    return view


def _clock(ts: str) -> str:
    return ts[11:16] + " UTC" if len(ts) >= 16 else ts


def propose(tool: str, **args: Any) -> dict:
    """A T2 tool's call: the plan, waiting for a person."""
    change = CHANGES[tool]
    prepared = change.prepare(**args)
    if isinstance(prepared, dict):
        return prepared
    client = audit.CLIENT.get()
    p = plans.create(
        tool,
        args,
        prepared.bound,
        summary=prepared.summary,
        steps=prepared.steps,
        effects=prepared.effects,
        rollback=prepared.rollback,
        requested_by=audit.CALLER.get(),
        tailscale_user=getattr(client, "tailscale_user", None),
        model=getattr(client, "model", None),
    )
    sent = notify.text_plan(p)
    p = plans.get(p["id"])
    if sent["texted"]:
        how = (
            "Nothing has changed. A code for this plan was texted to the person "
            "who approves: they approve it with that code (in the harness or the "
            "text's link), or on the mini: " + APPROVE.format(id=p["id"])
        )
    else:
        how = "Nothing has changed. A person approves it on the mini: " + (
            APPROVE.format(id=p["id"])
        )
    res = R.make(
        [c for c in prepared.checks if c["status"] != "ok"],
        {"plan": plan_view(p)},
        summary=f"Needs approval: {prepared.summary.lower()} (plan {p['id']}, "
        f"until {_clock(p['expires_at'])})",
        hints=[
            how,
            f"Once it's approved, call plan_execute(plan_id='{p['id']}') before it "
            "expires",
        ],
        status="approval_required",
    )
    res["plan_id"] = p["id"]
    return res


def _may_run(tool: str) -> bool:
    """Whether the caller may run the plan's tool itself (the CLI: a person)."""
    client = audit.CLIENT.get()
    if client is None:
        return True
    return policy.load().visible(tool, client.scopes, client.toolset)


def _changed(approved: dict[str, Any], now: dict[str, Any]) -> list[str]:
    keys = sorted(set(approved) | set(now))
    return [
        f"{k}: {approved.get(k)!r} -> {now.get(k)!r}"
        for k in keys
        if approved.get(k) != now.get(k)
    ]


def plan_execute(plan_id: str) -> dict:
    try:
        p = plans.get(plan_id)
    except plans.PlanError as err:
        return R.error(str(err), ["plan_list shows recent plans"])
    change = CHANGES.get(p["tool"])
    if change is None:
        return R.error(f"{plan_id} is for {p['tool']}, which no longer exists")
    if not _may_run(p["tool"]):
        return actions._refused(
            "plan_execute", f"this token can't run {p['tool']}, so not its plan either"
        )
    try:
        p = plans.claim(plan_id, audit.CALLER.get())
    except plans.PlanError as err:
        return actions._refused("plan_execute", str(err), data={"plan": plan_view(p)})
    try:
        fresh = change.prepare(**p["args"])
        if isinstance(fresh, dict):  # nothing to do now, or refused
            if fresh["status"] in ("ok", "warn"):
                p = plans.finish(plan_id, True, f"Nothing to do: {fresh['summary']}")
                fresh["data"]["plan"] = plan_view(p)
                return fresh
            plans.release(plan_id)
            fresh["hints"] = list(fresh.get("hints") or []) + [
                f"{plan_id} stays approved until {_clock(p['expires_at'])}: call "
                "plan_execute again once that's fixed"
            ]
            return fresh
        if plans.bound_hash(p["tool"], fresh.bound) != p["bound_hash"]:
            diff = _changed(p["bound"], fresh.bound)
            p = plans.finish(
                plan_id,
                False,
                error="changed since it was approved: " + "; ".join(diff),
            )
            return actions._refused(
                "plan_execute",
                "what this plan would do has changed since it was approved, so it "
                "won't run: ask for a new plan",
                data={"plan": plan_view(p), "changed": diff},
            )
        res = change.execute(fresh.bound)
    except Exception as err:
        plans.finish(plan_id, False, error=f"{type(err).__name__}: {err}")
        raise
    ok = res["status"] in ("ok", "warn", "pending")
    p = plans.finish(
        plan_id,
        ok,
        res["summary"],
        job_id=res.get("job_id"),
        error=None if ok else res["summary"],
    )
    res.setdefault("data", {})["plan"] = plan_view(p)
    res["plan_id"] = plan_id
    return res


def plan_status(plan_id: str) -> dict:
    try:
        p = plans.get(plan_id)
    except plans.PlanError as err:
        return R.error(str(err), ["plan_list shows recent plans"])
    status = {
        "pending": "approval_required",
        "approved": "ok",
        "executing": "pending",
        "executed": "ok",
    }.get(p["state"], "fail")
    hints = {
        "pending": [
            (
                "A person approves it with the code texted to them, or on the mini: "
                if p.get("has_code")
                else "A person approves it on the mini: "
            )
            + APPROVE.format(id=p["id"])
        ],
        "approved": [f"Call plan_execute(plan_id='{p['id']}') before it expires"],
        "expired": ["Ask for a new plan: call the tool again"],
    }.get(p["state"], [])
    if p["state"] == "executed" and p.get("job_id"):
        hints = [f"job_status(job_id='{p['job_id']}') shows how it went"]
    summary = f"{p['id']} ({p['summary']}) is {p['state']}"
    if p["state"] in plans.OPEN:
        summary += f", until {_clock(p['expires_at'])}"
    res = R.make(
        [], {"plan": plan_view(p)}, summary=summary, hints=hints, status=status
    )
    res["plan_id"] = p["id"]
    return res


def plan_list(state: str = "open", limit: int = 20) -> dict:
    try:
        if state == "open":
            rows = [
                p for p in plans.plans(None, max(limit, 50)) if p["state"] in plans.OPEN
            ][:limit]
        else:
            rows = plans.plans(None if state == "all" else state, limit)
    except plans.PlanError as err:
        return R.error(str(err))
    waiting = sum(1 for p in rows if p["state"] == "pending")
    summary = (
        f"{len(rows)} plans ({waiting} waiting for approval)"
        if rows
        else "no plans" + ("" if state == "all" else f" {state}")
    )
    return R.make([], {"plans": [plan_view(p) for p in rows]}, summary=summary)
