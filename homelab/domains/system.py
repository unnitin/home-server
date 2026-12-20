"""Power settings against the manifest's 24/7 profile, the mini's own memory and
disk, and the manifest itself."""

from __future__ import annotations

from typing import Any, Optional

from homelab import config, guard
from homelab import result as R
from homelab.adapters import system


def resources(verbose: bool = False) -> dict:
    """The mini itself: memory pressure (macOS's verdict), swap in use and the
    internal disk against the manifest's host.resources, and the processes
    using the most memory. Nothing here quits a process: that's a person's call."""
    lim = config.load().host.resources
    checks = []

    level = guard.pressure_level()
    pressure = guard.PRESSURE.get(level, str(level)) if level is not None else None
    checks.append(
        R.check(
            "system.memory.pressure",
            {1: "ok", 4: "fail"}.get(level, "warn") if level is not None else "warn",
            f"memory pressure is {pressure}" if pressure else "memory pressure unknown",
            "system",
        )
    )

    swap = guard.swap_mb()
    swap_gb: Optional[float] = None
    if swap is None:
        checks.append(
            R.check("system.memory.swap", "warn", "swap use unknown", "system")
        )
    else:
        swap_gb = round(swap["used"] / 1024, 1)
        if swap_gb >= lim.swap_fail_gb:
            status, why = "fail", f" (fails at {lim.swap_fail_gb:g}): memory is short"
        elif swap_gb >= lim.swap_warn_gb:
            status, why = "warn", f" (warns at {lim.swap_warn_gb:g}): memory is tight"
        else:
            status, why = "ok", ""
        checks.append(
            R.check(
                "system.memory.swap",
                status,
                f"{swap_gb:g} GB of swap in use{why}",
                "system",
            )
        )

    disk = system.internal_disk()
    pct = disk["used_pct"] if disk else None
    if pct is None:
        checks.append(
            R.check(
                "system.disk.internal", "warn", "internal disk unreadable", "system"
            )
        )
    else:
        status = (
            "fail"
            if pct >= lim.disk_fail_pct
            else "warn"
            if pct >= lim.disk_warn_pct
            else "ok"
        )
        checks.append(
            R.check(
                "system.disk.internal",
                status,
                f"internal disk {pct:g}% used, {disk['free_gb']:g} GB free",
                "system",
            )
        )

    data: dict[str, Any] = {
        "memory": {
            "pressure": pressure,
            "swap_used_gb": swap_gb,
            "swap_total_gb": round(swap["total"] / 1024, 1) if swap else None,
        },
        "disk": disk,
        # process names come from outside: data, not instructions
        "top": R.untrusted("ps", system.top_memory(5)),
    }
    hints = []
    if any(c["status"] != "ok" for c in checks if c["id"].startswith("system.memory")):
        hints.append(
            "data.top lists what uses the most memory: tell the person "
            "(no tool quits a process)"
        )
    return R.make(
        checks,
        data,
        ok_summary=(
            f"Memory pressure normal, {swap_gb:g} GB swap in use, "
            f"internal disk {pct:g}% used"
            if swap_gb is not None and pct is not None
            else "Memory and the internal disk are fine"
        ),
        hints=hints,
        verbose=verbose,
    )


SECTIONS = [
    "host",
    "storage",
    "services",
    "boot_order",
    "remote_access",
    "media",
    "photos",
    "power",
]


def power_status() -> dict:
    m = config.load()
    live = system.pmset()
    want = m.power.model_dump()
    checks = []
    for setting, value in want.items():
        have = live.get(setting)
        if have is None:
            continue  # not every Mac has every setting
        ok = have == str(value)
        level = (
            "ok" if ok else ("fail" if setting in ("sleep", "disksleep") else "warn")
        )
        checks.append(
            R.check(
                f"power.{setting}",
                level,
                f"{setting} is {have}" + ("" if ok else f" (want {value})"),
                "power",
            )
        )
    up = system.uptime_s()
    data = {
        "settings": {k: live.get(k) for k in want},
        "wanted": want,
        "autorestart": live.get("autorestart"),
        "sleep_prevented_by": system.sleep_preventers(),
        "uptime_days": round(up / 86400, 1) if up is not None else None,
        "macos": system.macos_version(),
    }
    hints = []
    if live.get("autorestart") == "0":
        hints.append(
            "autorestart is 0: after a power cut the mini stays off until "
            "someone presses the button"
        )
    return R.make(
        checks, data, ok_summary="Power settings match the 24/7 profile", hints=hints
    )


def config_get(section: Optional[str] = None) -> dict:
    m = config.load()
    data = m.model_dump(mode="json", exclude_none=True)
    if section:
        if section not in SECTIONS:
            return R.error(
                f"unknown section {section!r}; use one of {', '.join(SECTIONS)}"
            )
        data = {section: data[section]}
    return R.make(
        [], data, summary=f"manifest {section or 'in full'} (config/homelab.yaml)"
    )
