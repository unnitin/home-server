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
from homelab.adapters import diskutil, docker, launchd, releases
from homelab.adapters import takeout as takeout_zips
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


def photos_db_move() -> dict:
    """Move Immich's database onto its own Docker volume (T2)."""
    return propose("photos_db_move")


def photos_import_takeout(
    source_path: Optional[str] = None, upload: bool = True, album_mode: str = "folder"
) -> dict:
    """Import a Google Takeout into Immich, as a job (T2)."""
    return propose(
        "photos_import_takeout",
        source_path=source_path,
        upload=upload,
        album_mode=album_mode,
    )


def curation_rule_save(
    album: str,
    people: Optional[list[str]] = None,
    places: Optional[list[str]] = None,
    taken_from: Optional[str] = None,
    taken_to: Optional[str] = None,
    queries: Optional[list[str]] = None,
    top: int = 200,
    auto_apply: bool = False,
    remove: bool = False,
) -> dict:
    """Save, change or remove an album's photo rule (T2)."""
    return propose(
        "curation_rule_save",
        album=album,
        people=people,
        places=places,
        taken_from=taken_from,
        taken_to=taken_to,
        queries=queries,
        top=top,
        auto_apply=auto_apply,
        remove=remove,
    )


def review_apply(review_id: str) -> dict:
    """Add what's left in a review album to its real album (T2)."""
    return propose("review_apply", review_id=review_id)


def updates_apply(target: str = "immich", version: Optional[str] = None) -> dict:
    """Upgrade Immich to a release, backed up first (T2)."""
    return propose("updates_apply", target=target, version=version)


def updates_rollback(target: str = "immich", to_version: Optional[str] = None) -> dict:
    """Take Immich back to an earlier version with its database's backup (T2)."""
    return propose("updates_rollback", target=target, to_version=to_version)


# --- updates_apply, updates_rollback: Immich ------------------------------------

VERSION = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
SERVICES = config.REPO / "scripts" / "services"


def _version(v: Optional[str]) -> Optional[tuple[int, int, int]]:
    found = VERSION.match(v or "")
    return tuple(int(x) for x in found.groups()) if found else None  # type: ignore


def _immich_images(m: config.Manifest) -> dict[str, str]:
    """Each Immich compose service's image, as it runs now."""
    svc = m.services["immich"]
    project = docker.compose_ps(
        config.REPO / (svc.compose_dir or "") / "docker-compose.yml"
    )
    return {c.service: c.image for c in project.containers}


def _tag(image: str) -> str:
    name = image.rsplit("/", 1)[-1]
    return name.rsplit(":", 1)[1] if ":" in name else "latest"


def _immich_ready(tool: str, m: config.Manifest) -> Union[tuple[str, list], dict]:
    """(the running version, the guards' checks), or a refusal."""
    root = m.storage.backup_root
    if not root:
        return R.error(
            "the manifest has no storage.backup_root: Immich is backed up first"
        )
    checks = actions.guard_checks(
        m, ["colima", "immich", m.photos.tier, m.storage.tier_of(root) or ""]
    )
    if actions._guards_fail(checks):
        return actions._refused(
            tool,
            "Immich must be up, with its tier and the backup folder's mounted",
            checks=checks,
        )
    current = _tag(_immich_images(m).get("immich-server", ""))
    if not _version(current):
        return actions._refused(
            tool,
            f"Immich runs the {current!r} image, not a pinned version: set "
            "IMMICH_VERSION in services/immich/.env first",
        )
    return current, checks


def immich_running(m: Optional[config.Manifest] = None) -> Optional[str]:
    """The version Immich's server runs, from its image tag (vX.Y.Z), or None if
    it isn't a pinned version: what an upgrade plan starts from."""
    tag = _tag(_immich_images(m or config.load()).get("immich-server", ""))
    return tag if _version(tag) else None


FOLDER_VOLUME = "immich-db-faststore"  # the folder as a volume (lib/immich.sh)
PGDATA = "/var/lib/postgresql/data"


def _immich_db_mount(m: config.Manifest) -> dict[str, str]:
    """Where Immich's database runs: kind "folder" (a bind, or a volume that's
    one) or "volume" (its own, on Colima's disk), with source and volume."""
    db = actions.immich_db_container(m)
    if db is None:
        return {}
    info = docker.inspect([db.name]).get(db.name) or {}
    for mount in info.get("Mounts") or []:
        if mount.get("Destination") != PGDATA:
            continue
        if mount.get("Type") == "bind":
            return {"kind": "folder", "source": mount.get("Source", ""), "volume": ""}
        name = str(mount.get("Name", ""))
        device = docker.volume_device(name)
        if device is None:
            return {}
        kind = "folder" if device else "volume"
        return {"kind": kind, "source": device or name, "volume": name}
    return {}


def _immich_port(m: config.Manifest) -> str:
    ports = [
        mp.https for mp in m.remote_access.tailscale_serve if mp.service == "immich"
    ]
    return f"https :{ports[0]} on the tailnet" if ports else "Immich"


def prepare_updates_apply(
    target: str = "immich", version: Optional[str] = None
) -> Outcome:
    if target != "immich":
        return actions._refused(
            "updates_apply", f"only Immich updates are built so far, not {target!r}"
        )
    m = config.load()
    ready = _immich_ready("updates_apply", m)
    if isinstance(ready, dict):
        return ready
    current, checks = ready
    wanted = version or releases.latest("immich")
    if not wanted:
        return actions._refused(
            "updates_apply",
            "GitHub didn't say which version is latest: name one (version='vX.Y.Z')",
        )
    if not _version(wanted):
        return R.error(f"a version is a release, vX.Y.Z, not {wanted!r}")
    if wanted == current:
        return R.make(
            [], {"version": current}, summary=f"Immich already runs {current}"
        )
    if _version(wanted) < _version(current):  # type: ignore[operator]
        return actions._refused(
            "updates_apply",
            f"{wanted} is older than {current}: going back is updates_rollback, "
            "which restores the database too",
        )
    where = _immich_db_mount(m)
    if where.get("kind") != "volume":
        return actions._refused(
            "updates_apply",
            "Immich's database is on the faststore folder, where Postgres failed "
            "during an upgrade's migrations in the sandbox: move it onto its own "
            "volume first",
            hints=("photos_db_move() plans the move",),
        )
    root = m.storage.backup_root
    images = _immich_images(m)
    page = releases.page("immich", wanted)
    effects = [
        f"Photos ({_immich_port(m)}) are unavailable while Immich restarts and "
        "migrates its database: usually a few minutes",
        "Immich migrates its database when the new version first starts: only "
        "restoring the backup (updates_rollback) undoes that",
    ]
    if _version(wanted)[0] != _version(current)[0]:  # type: ignore[index]
        effects.append(f"A major version ({current} to {wanted}): read {page} first")
    notes = releases.notes("immich", wanted)
    if notes is None:
        effects.append(f"GitHub didn't give its release notes: read {page} first")
    elif re.search(r"breaking", notes, re.IGNORECASE):
        effects.append(f"Its release notes mention breaking changes: read {page}")
    effects.append(
        f"The database image stays {images.get('database') or 'as it is'}: a "
        "release that needs another one needs the compose file changed first"
    )
    return Prepared(
        bound={
            "target": "immich",
            "from": current,
            "to": wanted,
            "database_image": images.get("database", ""),
        },
        summary=f"Upgrade Immich {current} to {wanted}",
        steps=[
            f"Back up Immich's database at {current} into {root}/immich: the "
            "upgrade stops there if the backup fails its checks",
            f"Set IMMICH_VERSION={wanted} in services/immich/.env (that line only)",
            f"Pull the {wanted} server and machine-learning images; if that fails, "
            f"IMMICH_VERSION goes back to {current} and nothing else has changed",
            f"Recreate those two containers on {wanted}: the database and Redis "
            "aren't touched",
            f"Wait until Immich answers as {wanted} (up to 15 minutes). If it "
            "doesn't, it's left as it is to look at",
        ],
        effects=effects,
        rollback=[
            f"updates_rollback(target='immich', to_version='{current}'): {current} "
            "again, with the database from this plan's backup (anything changed in "
            "Immich after it is lost)"
        ],
        checks=checks,
    )


def execute_updates_apply(bound: dict[str, Any]) -> dict:
    job = jobs.submit(
        "updates_apply",
        [
            "bash",
            str(SERVICES / "update_immich.sh"),
            "--from",
            bound["from"],
            "--to",
            bound["to"],
        ],
        tool="updates_apply",
        args=bound,
        lock=policy.load().lock_key("updates_apply", {"target": "immich"}),
        timeout=3600,
    )
    return actions._started(
        job, f"Upgrading Immich {bound['from']} to {bound['to']}: job {job['id']}"
    )


def prepare_photos_db_move() -> Outcome:
    m = config.load()
    ready = _immich_ready("photos_db_move", m)
    if isinstance(ready, dict):
        return ready
    current, checks = ready
    where = _immich_db_mount(m)
    if not where:
        return actions._refused(
            "photos_db_move", "Docker didn't say where Immich's database runs"
        )
    if where["kind"] == "volume":
        return R.make(
            [],
            {"volume": where["volume"]},
            summary=f"Immich's database already runs on its own volume, "
            f"{where['volume']}",
        )
    root, folder = m.storage.backup_root, where["source"]
    return Prepared(
        bound={"version": current, "folder": folder},
        summary=f"Move Immich's database from {folder} onto its own Docker volume",
        steps=[
            "Stop Immich's server and machine learning, so nothing writes, and back "
            f"up the database at {current} into {root}/immich. If the backup fails, "
            "they start again and nothing has changed",
            "Stop the database, create a Docker volume on Colima's disk "
            "(immich-db-<time>) and set IMMICH_DB_VOLUME to it in "
            "services/immich/.env (that line only)",
            "Start the database on the volume, restore the backup, and check it has "
            "every asset the folder had",
            f"Start Immich and wait until it answers as {current}",
            "If anything fails after the switch, IMMICH_DB_VOLUME goes back to the "
            "folder and Immich starts as it was",
        ],
        effects=[
            f"Photos ({_immich_port(m)}) are unavailable for a few minutes",
            "The database then lives on Colima's disk (the internal SSD, inside its "
            "VM), not on the faststore mirror: deleting the Colima VM deletes it. "
            f"The backups in {root}/immich and Immich's nightly dumps protect it",
            f"The folder {folder} stays exactly as it is, and stops changing",
            "Why: Postgres on faststore's virtiofs mount failed during an upgrade's "
            "migrations in the sandbox; on a volume it didn't",
        ],
        rollback=[
            f"By hand on the mini: set IMMICH_DB_VOLUME={FOLDER_VOLUME} in "
            "services/immich/.env and run docker compose up -d in services/immich. "
            "That's the database as it was at the move: changes made after it are lost"
        ],
        checks=checks,
    )


def execute_photos_db_move(bound: dict[str, Any]) -> dict:
    job = jobs.submit(
        "photos_db_move",
        ["bash", str(SERVICES / "move_immich_db.sh"), "--version", bound["version"]],
        tool="photos_db_move",
        args=bound,
        lock=policy.load().lock_key("photos_db_move", {}),
        timeout=1800,
    )
    return actions._started(
        job, f"Moving Immich's database onto its own volume: job {job['id']}"
    )


def _previous_immich(current: str) -> Optional[str]:
    """The last version of Immich recorded before this one (snapshots)."""
    from homelab.state import db

    try:
        rows = db.connect().execute(
            "SELECT version FROM versions WHERE component = 'immich' ORDER BY ts DESC"
        )
    except Exception:
        return None
    for row in rows:
        version = "v" + str(row[0]).lstrip("v")
        if version != current and _version(version):
            return version
    return None


def _backup_at(m: config.Manifest, version: str) -> Optional[dict[str, Any]]:
    """The newest of homelab's backups of the database made at version."""
    folder = Path(m.storage.backup_root or "/nonexistent") / "immich"
    found = actions._files(folder, f"immich-db-*-{version}.sql.gz")
    if not found:
        return None
    newest = found[0]
    newest["bytes"] = (folder / newest["name"]).stat().st_size
    return newest


def prepare_updates_rollback(
    target: str = "immich", to_version: Optional[str] = None
) -> Outcome:
    if target != "immich":
        return actions._refused(
            "updates_rollback",
            f"only Immich rollbacks are built so far, not {target!r}",
        )
    m = config.load()
    ready = _immich_ready("updates_rollback", m)
    if isinstance(ready, dict):
        return ready
    current, checks = ready
    to = to_version or _previous_immich(current)
    if not to:
        return actions._refused(
            "updates_rollback",
            "no earlier Immich version is recorded: name one (to_version='vX.Y.Z')",
        )
    if not _version(to):
        return R.error(f"a version is a release, vX.Y.Z, not {to!r}")
    if to == current:
        return R.make([], {"version": current}, summary=f"Immich already runs {to}")
    if _version(to) > _version(current):  # type: ignore[operator]
        return actions._refused(
            "updates_rollback", f"{to} is newer than {current}: that's updates_apply"
        )
    root = m.storage.backup_root
    backup = _backup_at(m, to)
    if backup is None:
        return actions._refused(
            "updates_rollback",
            f"no backup of the database at {to} in {root}/immich: without one, {to} "
            f"would start on a database {current} has migrated",
        )
    where = _immich_db_mount(m)
    if not where:
        return actions._refused(
            "updates_rollback", "Docker didn't say where Immich's database runs"
        )
    now_on = where["volume"] or where["source"]
    return Prepared(
        bound={
            "target": "immich",
            "from": current,
            "to": to,
            "backup": backup["name"],
            "backup_bytes": backup["bytes"],
            "database": now_on,
        },
        summary=f"Roll Immich back from {current} to {to}",
        steps=[
            "Stop Immich's server and machine learning, so nothing writes, and back "
            f"up the database as it is now, at {current}, into {root}/immich",
            "Stop the database, create a new Docker volume (immich-db-<time>) and "
            f"point IMMICH_DB_VOLUME at it. The database it runs on now ({now_on}) "
            "stays as it is",
            f"Restore {backup['name']} ({backup['mb']} MB, made {backup['at']}) into "
            "the new volume",
            f"Set IMMICH_VERSION={to}, start Immich, and wait until it answers as {to}",
            "If anything fails after the switch, IMMICH_DB_VOLUME and IMMICH_VERSION "
            f"go back and Immich starts on {current} as it was",
        ],
        effects=[
            f"Photos ({_immich_port(m)}) are unavailable for a few minutes",
            f"Anything changed in Immich after {backup['at']} is lost from its "
            "database: photos uploaded since stay on disk, but Immich won't list "
            "them until they're uploaded or scanned again",
            f"The {current} database stays on {now_on} until you remove it",
        ],
        rollback=[
            f"updates_apply(target='immich', version='{current}'): forward again. The "
            f"{current} database is also in the folder kept aside, and in the backup "
            "the first step makes"
        ],
        checks=checks,
    )


def execute_updates_rollback(bound: dict[str, Any]) -> dict:
    m = config.load()
    backup = Path(m.storage.backup_root or "/nonexistent") / "immich" / bound["backup"]
    job = jobs.submit(
        "updates_rollback",
        [
            "bash",
            str(SERVICES / "rollback_immich.sh"),
            "--from",
            bound["from"],
            "--to",
            bound["to"],
            "--backup",
            str(backup),
        ],
        tool="updates_rollback",
        args=bound,
        lock=policy.load().lock_key("updates_rollback", {"target": "immich"}),
        timeout=3600,
    )
    return actions._started(
        job,
        f"Rolling Immich back from {bound['from']} to {bound['to']}: job {job['id']}",
    )


# --- photos_import_takeout ------------------------------------------------------

TAKEOUT_JOB = config.REPO / "scripts" / "takeout" / "import_takeout_job.sh"
TAKEOUT_RATE = 25 * 1024**2  # bytes a second, a rough guess for the whole import
TAKEOUT_MARGIN = 1.3  # free space needed over the estimate (05, guards)
ALBUM_MODES = ("folder", "none")
GB = 1024**3


def takeout_python(m: config.Manifest) -> Path:
    """The importer's own Python, with its packages (setup_takeout_env.sh)."""
    return Path(m.storage.state_dir).expanduser() / "takeout-venv" / "bin" / "python3"


def _on_a_tier(m: config.Manifest, path: Path) -> Optional[str]:
    """The tier a path is on, if that tier is really mounted."""
    for name, tier in m.storage.tiers.items():
        mount = Path(os.path.realpath(tier.mount))
        if path == mount or mount in path.parents:
            return name if diskutil.volume(tier.mount) else None
    return None


def _gb(n: float) -> str:
    return f"{n / GB:.1f} GB"


def prepare_photos_import_takeout(
    source_path: Optional[str] = None, upload: bool = True, album_mode: str = "folder"
) -> Outcome:
    tool = "photos_import_takeout"
    if album_mode not in ALBUM_MODES:
        return R.error(f"album_mode is one of {', '.join(ALBUM_MODES)}")
    m = config.load()
    tier = m.photos.tier
    mount = m.storage.tiers[tier].mount
    checks = actions.guard_checks(m, (["colima", "immich"] if upload else []) + [tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool,
            f"{tier} must be mounted" + (", with Immich up" if upload else ""),
            checks=checks,
        )
    raw = source_path or str(Path(mount) / m.photos.takeout_downloads)
    source = Path(os.path.realpath(raw))  # a link can't take it off the tiers
    if not _on_a_tier(m, source) or not source.is_dir():
        return actions._refused(
            tool, f"the source isn't a folder on a mounted storage tier ({raw})"
        )
    work = Path(mount) / m.photos.takeout_work_dir
    if work.exists() and any(work.iterdir()):
        return actions._refused(
            tool,
            f"the work folder holds a previous import's files: move or delete "
            f"them first ({work})",
        )
    found = takeout_zips.scan(source)
    if not found.zips:
        return actions._refused(tool, f"no {takeout_zips.PATTERN} files in {source}")
    if found.unsafe or found.unreadable:
        bad = (found.unsafe + found.unreadable)[:3]
        return actions._refused(
            tool,
            "some archives can't be imported safely: " + "; ".join(bad),
        )
    vol = diskutil.volume(mount)
    free = diskutil.usage(vol).free if vol else 0
    need = 2 * found.uncompressed  # extracted, then processed (extracted deleted)
    if free < need * TAKEOUT_MARGIN:
        return actions._refused(
            tool,
            f"{tier} has {_gb(free)} free; the import needs about {_gb(need)}, "
            f"and {TAKEOUT_MARGIN}x that free to start",
        )
    python = takeout_python(m)
    if not python.exists():
        return actions._refused(
            tool,
            f"the importer's Python isn't set up ({python})",
            hints=("On the mini: scripts/takeout/setup_takeout_env.sh",),
        )
    if upload and not _secret_set("immich_api_key"):
        return actions._refused(
            tool,
            "uploading needs an Immich API key in the Keychain",
            hints=(
                "On the mini: python3 -m homelab secrets set immich_api_key",
                "Or upload=false: process the photos without uploading them",
            ),
        )
    count = len(found.zips)
    processed = work / "processed"
    hours = max(found.uncompressed / TAKEOUT_RATE / 3600, 0.1)
    steps = [
        f"Extract the {count} archives ({_gb(found.uncompressed)} inside) from "
        f"{source} into {work}/extracted: only paths inside that folder",
        f"Write each photo and video with its Takeout metadata (dates, places, "
        f"descriptions) into {processed}, one folder per album",
        f"Delete {work}/extracted once processed; the archives in {source} are kept",
    ]
    if upload:
        steps.append(
            f"Upload {processed} to Immich with immich-go, as the owner of the "
            "Immich API key in the Keychain"
            + (", one album per folder" if album_mode == "folder" else ", no albums")
        )
    else:
        steps.append(f"Upload nothing: {processed} stays for a later import")
    steps.append(f"Keep {processed} until you delete it")
    effects = [
        f"Uses about {_gb(need)} on {tier} at its peak ({_gb(free)} free now)",
        f"Takes roughly {hours:.1f} hours: a rough guess at 25 MB/s for "
        f"{_gb(found.uncompressed)}",
        f"{found.media} photos and videos in {found.albums} folders (Google's year "
        "folders count as albums too)",
    ]
    if upload:
        effects.append(
            "Immich is busy while it takes the uploads in: thumbnails, faces and "
            "search are slow until its jobs catch up"
        )
    return Prepared(
        bound={
            "source": str(source),
            "work": str(work),
            "zips": found.zips,
            "upload": bool(upload),
            "album_mode": album_mode,
        },
        summary=(
            f"Import {count} Takeout archives ({_gb(found.compressed)}) into Immich"
            if upload
            else f"Process {count} Takeout archives ({_gb(found.compressed)}) "
            "without uploading"
        ),
        steps=steps,
        effects=effects,
        rollback=[
            f"Nothing in {source} is changed or deleted",
            "Uploaded photos can be removed in Immich (homelab never deletes "
            "photos)",
            f"Delete {work} to free its space",
        ],
        checks=checks,
    )


def _secret_set(name: str) -> bool:
    from homelab import secrets

    try:
        return bool(secrets.get(name))
    except Exception:
        return False


def execute_photos_import_takeout(bound: dict[str, Any]) -> dict:
    argv = ["bash", str(TAKEOUT_JOB), "--source", bound["source"]]
    argv += ["--work", bound["work"]]
    if not bound["upload"]:
        argv.append("--skip-upload")
    if bound["album_mode"] == "none":
        argv.append("--no-albums")
    job = jobs.submit(
        "photos_import_takeout",
        argv,
        tool="photos_import_takeout",
        args={k: v for k, v in bound.items() if k != "zips"}
        | {"archives": len(bound["zips"])},
        lock=policy.load().lock_key("photos_import_takeout", {}),
        timeout=48 * 3600,
    )
    return actions._started(
        job, f"Importing {len(bound['zips'])} Takeout archives: job {job['id']}"
    )


# --- review_apply (photo curation, 08) ----------------------------------------------


def prepare_review_apply(review_id: str) -> Outcome:
    from homelab.adapters.service_api import ApiError
    from homelab.domains import review

    tool = "review_apply"
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool, "Immich must be up with its library mounted", checks=checks
        )
    try:
        bound = review.review_plan(review_id)
    except ApiError as err:
        return actions._refused(tool, str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound, hints=("curation_changes()",))
    name = bound["album_name"]
    add, no = len(bound["add"]), len(bound["no"])
    if not add and not no and not bound["review"]:
        return R.make([], {"review_id": review_id}, summary="The review album is empty")
    effects = []
    if bound["album_shared"]:
        effects.append(f"{name!r} is shared: everyone it's shared with sees them")
    return Prepared(
        bound=bound,
        summary=f"Add {add} photos to {name!r} from its review",
        steps=[
            f"Add the {add} photos left in {review.REVIEW_PREFIX + name!r} to the "
            f"album {name!r}",
            f"Remember the {no} photos you removed from the review as not for "
            f"{name!r}: they're never proposed for it again",
            f"Take all {len(bound['review'])} photos out of "
            f"{review.REVIEW_PREFIX + name!r}; they stay in your library",
        ],
        effects=effects,
        rollback=[
            "curation_undo(change_id=…) takes exactly the photos this added out of "
            "the album again (the id is in the result and curation_changes)"
        ],
        checks=checks,
    )


def execute_review_apply(bound: dict[str, Any]) -> dict:
    from homelab.domains import review

    return review.apply(bound)


# --- curation_rule_save and photos_album_add (photo curation, 08) -------------------


def _immich_guard(tool: str) -> Optional[dict]:
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool, "Immich must be up with its library mounted", checks=checks
        )
    return None


def prepare_curation_rule_save(
    album: str,
    people: Optional[list[str]] = None,
    places: Optional[list[str]] = None,
    taken_from: Optional[str] = None,
    taken_to: Optional[str] = None,
    queries: Optional[list[str]] = None,
    top: int = 200,
    auto_apply: bool = False,
    remove: bool = False,
) -> Outcome:
    from homelab.adapters.service_api import ApiError
    from homelab.domains import photo_rules, review

    tool = "curation_rule_save"
    rule = None
    if not remove:
        rule = review.make_rule(people, places, taken_from, taken_to, queries, top)
        if isinstance(rule, str):
            return R.error(rule)
    refused = _immich_guard(tool)
    if refused:
        return refused
    try:
        bound = photo_rules.save_plan(album, rule, auto_apply, remove)
    except ApiError as err:
        return actions._refused(tool, str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound)
    name = bound["album_name"]
    if remove:
        steps = [f"Remove the saved rule for {name!r}: the nightly run skips it"]
    else:
        steps = [
            f"Save the rule for {name!r}: {review.Rule(**bound['rule']).describe()}"
        ]
        if bound["rule"]["queries"]:
            steps.append(
                "Search phrases: "
                + "; ".join(bound["rule"]["queries"])
                + f" (top {bound['rule']['top']} each)"
            )
        steps.append(
            f"Each night, new photos that match go straight into {name!r}, at most "
            f"{photo_rules.NIGHTLY_MAX} a night, each night's additions undoable"
            if bound["auto_apply"]
            else f"Each night, new photos that match collect in "
            f"{review.REVIEW_PREFIX + name!r} for you to look at"
        )
    effects = []
    if bound["replaces"]:
        effects.append("It replaces the album's current rule (that version is kept)")
    return Prepared(
        bound=bound,
        summary=(
            f"Remove the photo rule for {name!r}"
            if remove
            else f"Save a photo rule for {name!r}"
            + (" with auto_apply" if bound["auto_apply"] else "")
        ),
        steps=steps,
        effects=effects,
        rollback=["curation_rule_save again with the old rule, or remove=true"],
    )


def execute_curation_rule_save(bound: dict[str, Any]) -> dict:
    from homelab.domains import photo_rules

    return photo_rules.save(bound)


def prepare_photos_album_add(album: str, asset_ids: list[str]) -> Outcome:
    from homelab.adapters.service_api import ApiError
    from homelab.domains import photo_rules

    tool = "photos_album_add"
    refused = _immich_guard(tool)
    if refused:
        return refused
    try:
        bound = photo_rules.add_plan(album, asset_ids)
    except ApiError as err:
        return actions._refused(tool, str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound)
    if not bound["add"]:
        return R.make([], {"added": 0}, summary="Those photos are in the album already")
    name, n = bound["album_name"], len(bound["add"])
    effects = []
    if bound["album_shared"]:
        effects.append(f"{name!r} is shared: everyone it's shared with sees them")
    return Prepared(
        bound=bound,
        summary=f"Add {n} photos to {name!r}",
        steps=[f"Add {n} photos to the album {name!r}"],
        effects=effects,
        rollback=["curation_undo(change_id=…) takes exactly these out again"],
    )


def execute_photos_album_add(bound: dict[str, Any]) -> dict:
    from homelab.domains import photo_rules

    return photo_rules.add(bound)


# --- media_fix_match on a movie that's matched already (08) ------------------------


def prepare_media_fix_match(item: str, tmdb_id: str) -> Outcome:
    from homelab.adapters.service_api import ApiError
    from homelab.domains import movies

    tool = "media_fix_match"
    refused = movies._guard(tool, read_files=True)
    if refused:
        return refused
    try:
        bound = movies.fix_plan(item, tmdb_id)
    except ApiError as err:
        return actions._refused(tool, str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound)
    if not bound["apply"]:
        return R.make(
            [], {"item": item}, summary="Both servers already match it to that id"
        )
    was = ", ".join(f"{s} TMDB {bound['was'][s]}" for s in bound["rematch"])
    return Prepared(
        bound=bound,
        summary=f"Re-match {bound['title']!r} to TMDB {bound['tmdb']}",
        steps=movies._describe(bound),
        effects=[
            f"It's matched now ({was}): the title, poster and summary change to "
            "the new match's, and fields you edited by hand may be replaced"
        ],
        rollback=[
            "media_match_candidates and media_fix_match back to the old id "
            "(another approval), or Fix Match in Plex and Identify in Jellyfin"
        ],
    )


def execute_media_fix_match(bound: dict[str, Any]) -> dict:
    from homelab.domains import movies

    return movies.fix(bound)


# --- media_label and media_unlabel as plans (08) ------------------------------------


def _prepare_label(tool: str, items, label: str, kind: str, adding: bool) -> Outcome:
    from homelab.adapters.service_api import ApiError
    from homelab.domains import movie_labels, movies

    refused = movies._guard(tool, read_files=False)
    if refused:
        return refused
    try:
        bound = movie_labels.label_plan(list(items or []), label, kind, adding)
    except ApiError as err:
        return actions._refused(tool, str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound)
    if not bound["items"]:
        return R.make([], {"changed": []}, summary="Nothing to change")
    n, name = len(bound["items"]), bound["label"]
    effects = []
    if bound["access"] and adding:
        effects.append(
            f"{name} is an access label: the profile that allows only {name} "
            f"will show {'this movie' if n == 1 else f'these {n} movies'}"
        )
    elif bound["access"]:
        effects.append(f"the {name} profile stops showing them")
    return Prepared(
        bound=bound,
        summary=f"{'Add' if adding else 'Remove'} {bound['kind']} {name!r} on "
        f"{n} movie{'s' if n != 1 else ''}",
        steps=movie_labels._describe(bound),
        effects=effects,
        rollback=[
            f"media_{'un' if adding else ''}label(items=[…], label={name!r}, "
            f"kind='{bound['kind']}')"
        ],
    )


def prepare_media_label(items: list, label: str, kind: str = "label") -> Outcome:
    return _prepare_label("media_label", items, label, kind, True)


def prepare_media_unlabel(items: list, label: str, kind: str = "label") -> Outcome:
    return _prepare_label("media_unlabel", items, label, kind, False)


def execute_media_label(bound: dict[str, Any]) -> dict:
    from homelab.domains import movie_labels

    return movie_labels.apply(bound)


# T1 tools that become a plan under conditions (the catalog's "escalates to
# T2"): their plan is a Change too, though the tool itself is T1
ESCALATIONS = {"photos_album_add", "media_fix_match", "media_label", "media_unlabel"}

CHANGES: dict[str, Change] = {
    "service_stop": Change(prepare_service_stop, execute_service_stop),
    "config_set": Change(prepare_config_set, execute_config_set),
    "launchd_install": Change(prepare_launchd_install, execute_launchd_install),
    "photos_db_move": Change(prepare_photos_db_move, execute_photos_db_move),
    "updates_apply": Change(prepare_updates_apply, execute_updates_apply),
    "updates_rollback": Change(prepare_updates_rollback, execute_updates_rollback),
    "photos_import_takeout": Change(
        prepare_photos_import_takeout, execute_photos_import_takeout
    ),
    "review_apply": Change(prepare_review_apply, execute_review_apply),
    "curation_rule_save": Change(
        prepare_curation_rule_save, execute_curation_rule_save
    ),
    "photos_album_add": Change(prepare_photos_album_add, execute_photos_album_add),
    "media_fix_match": Change(prepare_media_fix_match, execute_media_fix_match),
    "media_label": Change(prepare_media_label, execute_media_label),
    "media_unlabel": Change(prepare_media_unlabel, execute_media_label),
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
        summary=f"Needs approval: {_lead_lower(prepared.summary)} (plan {p['id']}, "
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


def _lead_lower(summary: str) -> str:
    """A prepare's summary inside a sentence: only its first letter lowered, so
    paths, versions and names keep their case ("Move … /Volumes/faststore …")."""
    return summary[:1].lower() + summary[1:]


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
