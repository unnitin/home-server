"""What a running service's own API and containers say is wrong.

A health URL that answers says a service is up, not that it works. Immich can
answer while its job queues fail or sit paused; Plex can answer while it
rejects the token every library tool uses, or while its libraries point at a
tier that isn't mounted; a container can be running only between restarts.
Each finding is a check on the service, made only when something is wrong. A
finding that a tier explains names that tier's check as its cause.

A missing API secret isn't the service's fault: it goes in the data
(`api`), so a model knows the check didn't run and why.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Sequence

from homelab import config
from homelab import result as R
from homelab.adapters import docker, immich_api, plex_api
from homelab.adapters.service_api import ApiError, SecretMissing, SecretRejected

RESTART_LOOP = 3  # restarts, the last within RECENT: crashing on start
RECENT = timedelta(minutes=15)
KILLED = 137  # exit code of SIGKILL: the out-of-memory killer, or kill -9
IMMICH_PAIR = ("immich-server", "immich-machine-learning")  # compose services

Add = Callable[..., None]  # add(suffix, status, message, cause=None)


# --- containers ---------------------------------------------------------------------


def container_problem(c: docker.Container) -> str:
    """Why a container isn't ok, in a few words."""
    if c.oom_killed:
        return f"{c.name} {c.state}: killed for running out of memory"
    if c.state == "exited" and c.exit_code == KILLED:
        return f"{c.name} exited 137 (killed: out of memory, or kill -9)"
    if c.state == "exited" and c.exit_code:
        return f"{c.name} exited {c.exit_code}"
    if c.state == "restarting":
        return f"{c.name} restarting ({c.restarts} restarts)"
    return f"{c.name} {c.state} {c.health}".strip()


def _started(text: str) -> Optional[datetime]:
    """docker's StartedAt (RFC 3339, nanoseconds), to the second."""
    try:
        return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        return None


def containers(
    add: Add,
    name: str,
    found: Sequence[docker.Container],
    now: Optional[datetime] = None,
) -> None:
    """Running containers that keep restarting, and Immich's server and machine
    learning on different versions. Stopped ones are the containers check's."""
    now = now or datetime.now(timezone.utc)
    looping = []
    for c in found:
        started = _started(c.started)
        if c.ok and c.restarts >= RESTART_LOOP and started and now - started < RECENT:
            looping.append(
                f"{c.name} restarted {c.restarts} times, last at " f"{started:%H:%M}Z"
            )
    if looping:
        add(
            "restarts",
            "warn",
            f"{name}: {'; '.join(looping)}: it may be crashing on start "
            f"(service_logs(service='{name}'))",
        )

    tags = {
        c.service: c.image.split("@", 1)[0].rsplit(":", 1)[-1]
        for c in found
        if c.service in IMMICH_PAIR and ":" in c.image
    }
    if len(tags) == 2 and len(set(tags.values())) == 2:
        server, ml = (tags[s] for s in IMMICH_PAIR)
        add(
            "versions",
            "warn",
            f"{name}: immich-server is {server} but immich-machine-learning is "
            f"{ml}: smart search and face detection can fail until they match",
        )


# --- the services' own APIs ---------------------------------------------------------


def _call(
    add: Add,
    view: dict[str, Any],
    name: str,
    fn: Callable[[], Any],
    fix: str = "",
) -> Any:
    """The API's answer, or None after recording why there isn't one."""
    try:
        found = fn()
    except SecretMissing as err:
        view["api"] = f"not checked: {err}"
        return None
    except SecretRejected as err:
        view["api"] = "rejected"
        fix = fix or f"homelab secrets set {err.secret}"
        if err.status == 403:
            add(
                "api",
                "warn",
                f"{name}'s API refused its key (HTTP 403): the key lacks a "
                f"permission these checks need; widen it, or replace it: {fix}",
            )
        else:
            add(
                "api",
                "warn",
                f"{name} rejected its {err.secret} (HTTP {err.status}): every "
                f"tool that reads {name} fails until it's replaced: {fix}",
            )
        return None
    except ApiError as err:
        view["api"] = "failed"
        add("api", "warn", f"{name} answers its health check but not its API: {err}")
        return None
    view["api"] = "ok"
    return found


def immich(add: Add, view: dict[str, Any], m: config.Manifest, mounted) -> None:
    """Failed jobs and paused queues (thumbnails, faces, smart search…)."""
    queues = _call(add, view, "immich", immich_api.queues)
    if queues is None:
        return
    failed = [q for q in queues if q.failed]
    if failed:
        total = sum(q.failed for q in failed)
        add(
            "jobs",
            "warn",
            f"immich: {total} failed jobs ("
            + ", ".join(f"{q.name} {q.failed}" for q in failed)
            + "): photos_stats() lists the queues",
        )
    paused = [q.name for q in queues if q.is_paused]
    if paused:
        add(
            "queues",
            "warn",
            f"immich: {', '.join(paused)} {'is' if len(paused) == 1 else 'are'} "
            "paused: nothing queued there runs until resumed in Immich's "
            "Administration → Jobs",
        )


def _tier_of(path: str, m: config.Manifest) -> Optional[str]:
    for name, tier in m.storage.tiers.items():
        mount = tier.mount.rstrip("/")
        if path == mount or path.startswith(mount + "/"):
            return name
    return None


def plex(add: Add, view: dict[str, Any], m: config.Manifest, mounted) -> None:
    """The token every library tool uses, and libraries on a missing tier."""
    sections = _call(
        add,
        view,
        "plex",
        lambda: plex_api.sections(counts=False),
        fix="homelab secrets import-plex",  # the server's own token, not a typed one
    )
    if sections is None:
        return
    away: dict[str, list[str]] = {}
    for s in sections:
        for tier in {_tier_of(p, m) for p in s.paths} - {None}:
            if not mounted.get(tier):
                away.setdefault(tier, []).append(s.title)
    if away:
        tier = sorted(away)[0]
        titles = sorted({t for ts in away.values() for t in ts})
        view["unavailable_libraries"] = R.untrusted("plex", titles)
        add(
            "libraries",
            "warn",
            f"plex: {len(titles)} "
            f"{'library is' if len(titles) == 1 else 'libraries are'} on "
            f"{', '.join(sorted(away))}, not mounted: Plex shows "
            f"{'it' if len(titles) == 1 else 'them'} as unavailable",
            cause=f"storage.{tier}.mounted",
        )


APPS: dict[str, Callable[[Add, dict[str, Any], config.Manifest, Any], None]] = {
    "immich": immich,
    "plex": plex,
}
