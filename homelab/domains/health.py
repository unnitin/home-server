"""system_overview: every service and tier in one small result.

Built on the domains (adapters, not diagnostics), in parallel. It's the first
call for any "is everything OK?" question: under 2 KB unless verbose, the
worst problems first, and a hint toward the tool that digs deeper.

Root causes lead: a service down because a tier it needs isn't mounted carries
`cause` (the tier's check), and `data.causes` lists each root cause with what
it takes down and since when, so a reader fixes the tier, not the service.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

from homelab import result as R
from homelab.domains import network, services, storage, system

MAX_CHECKS = 8
MIN_CHECKS = 3  # fewer, when the checks' messages are long, to stay under LIMIT
LIMIT = 2048  # bytes, unless verbose (Phase 1's acceptance)


def overview(verbose: bool = False) -> dict:
    with ThreadPoolExecutor(max_workers=4) as pool:
        parts = {
            "storage": pool.submit(storage.status, "all", True, False),
            "services": pool.submit(services.status, "all", True),
            "tailscale": pool.submit(network.tailscale_status),
            "power": pool.submit(system.power_status),
        }
        res = {k: f.result() for k, f in parts.items()}

    checks: list[dict] = []
    for part in res.values():
        checks += part["checks"]
        if part["status"] == "error":
            checks.append(
                R.check("overview.error", "error", part["summary"], "overview")
            )

    tiers: dict[str, Any] = {}
    for name, t in (res["storage"]["data"].get("tiers") or {}).items():
        raid = t.get("raid") or {}
        tiers[name] = {
            "mounted": t["mounted"],
            "raid": raid.get("status"),
            "used_pct": (t.get("usage") or {}).get("used_pct"),
        }
    svc_states = {
        n: v["state"]
        for n, v in (res["services"]["data"].get("services") or {}).items()
    }
    ts = res["tailscale"]["data"]
    data = {
        "tiers": tiers,
        "services": svc_states,
        "tailnet": {
            "connected": ts.get("connected"),
            "mappings_ok": res["tailscale"]["status"] == "ok",
        },
        "power": {"sleep": res["power"]["data"].get("settings", {}).get("sleep")},
    }
    roots = R.causes(checks)
    if roots:  # the messages are in the checks and the summary: ids only here
        data["causes"] = [
            {k: r[k] for k in ("id", "affects", "since") if k in r} for r in roots
        ]

    hints = []
    for part, tool in (
        ("storage", "storage_status()"),
        ("services", "service_status(service='all')"),
        ("tailscale", "tailscale_status()"),
        ("power", "power_status()"),
    ):
        if res[part]["status"] != "ok":
            hints += [h for h in res[part]["hints"] if "truncated" not in h][:1] or [
                tool
            ]
    from homelab.domains import memory  # the state database: optional here

    extra = memory.overview_extra()
    data.update(extra)
    if extra.get("incidents_open"):
        hints.append("incident_list()")
    up = sum(1 for s in svc_states.values() if s == "up")
    mounted = sum(1 for t in tiers.values() if t["mounted"])
    ok_summary = f"All good: {up} services up, {mounted} tiers mounted"
    if extra.get("incidents_open"):  # "all good" would hide them from a reader
        n = extra["incidents_open"]
        ok_summary = (
            f"{up} services up, {mounted} tiers mounted; "
            f"{n} open incident{'s' if n != 1 else ''} (incident_list)"
        )
    for most in range(MAX_CHECKS, MIN_CHECKS - 1, -1):
        res = R.make(
            checks,
            data,
            ok_summary=ok_summary,
            hints=hints[:4],
            verbose=verbose,
            max_checks=most,
        )
        if verbose or R.size(res) < LIMIT:
            break
    return res
