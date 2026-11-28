"""The memory guard before a scheduled local-model run (09).

The model, the GPU and every service share the mini's 16 GB. Qwen3.5-9B needs
7.7 GB loaded, so it fits only by pushing idle memory to swap, which is cheap
unless swap is already full or something else needs memory now. A scheduled
run is deferred when any check fails:

- memory pressure isn't normal (kern.memorystatus_vm_pressure_level 1)
- swap in use, with less than 2 GB of it free
- an Immich machine-learning job is running
- Plex is transcoding

A check that can't be answered (no API key yet, a service down) warns and
doesn't defer: the pressure check still covers a real shortage. Incident
triage runs anyway: it's short and read-only.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from homelab import exec as hexec
from homelab import result as R
from homelab.adapters import immich_api, plex_api
from homelab.adapters.service_api import optional

SWAP_FREE_MB = 2048
# Immich's machine-learning queues: they load models in the ML container.
ML_QUEUES = (
    "smartSearch",
    "faceDetection",
    "facialRecognition",
    "duplicateDetection",
    "ocr",
)
PRESSURE = {1: "normal", 2: "warn", 4: "critical"}
_SWAP = re.compile(r"(total|used|free)\s*=\s*([\d.]+)([KMG])")


def pressure_level() -> Optional[int]:
    r = hexec.run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"])
    try:
        return int(r.stdout.strip()) if r.ok else None
    except ValueError:
        return None


def swap_mb() -> Optional[dict[str, float]]:
    """{total, used, free} in MB, from `sysctl vm.swapusage`."""
    r = hexec.run(["sysctl", "-n", "vm.swapusage"])
    if not r.ok:
        return None
    scale = {"K": 1 / 1024, "M": 1.0, "G": 1024.0}
    found = {k: float(v) * scale[u] for k, v, u in _SWAP.findall(r.stdout)}
    return found if {"total", "used", "free"} <= set(found) else None


def check() -> dict[str, Any]:
    checks = []
    data: dict[str, Any] = {}

    level = pressure_level()
    data["pressure"] = PRESSURE.get(level, level) if level is not None else None
    if level is None:
        checks.append(
            R.check("guard.pressure", "warn", "memory pressure unknown", "system")
        )
    else:
        checks.append(
            R.check(
                "guard.pressure",
                "ok" if level == 1 else "fail",
                f"memory pressure {PRESSURE.get(level, level)}",
                "system",
            )
        )

    swap = swap_mb()
    data["swap_mb"] = swap
    if swap is None:
        checks.append(R.check("guard.swap", "warn", "swap usage unknown", "system"))
    elif swap["used"] > 0 and swap["free"] < SWAP_FREE_MB:
        checks.append(
            R.check(
                "guard.swap",
                "fail",
                f"swap {swap['used']:.0f} MB used, only {swap['free']:.0f} MB free",
                "system",
            )
        )
    else:
        checks.append(
            R.check("guard.swap", "ok", f"swap {swap['used']:.0f} MB used", "system")
        )

    queues, why = optional(immich_api.queues)
    if queues is None:
        checks.append(R.check("guard.immich_ml", "warn", f"Immich: {why}", "immich"))
    else:
        busy = [
            q.name for q in queues if q.name in ML_QUEUES and (q.active or q.is_active)
        ]
        data["immich_ml"] = busy
        checks.append(
            R.check(
                "guard.immich_ml",
                "fail" if busy else "ok",
                f"Immich ML running: {', '.join(busy)}" if busy else "no Immich ML job",
                "immich",
            )
        )

    transcodes, why = optional(plex_api.transcodes)
    if transcodes is None:
        checks.append(R.check("guard.plex_transcode", "warn", f"Plex: {why}", "plex"))
    else:
        data["plex_transcodes"] = transcodes
        checks.append(
            R.check(
                "guard.plex_transcode",
                "fail" if transcodes else "ok",
                f"Plex transcoding {transcodes} stream(s)"
                if transcodes
                else "no Plex transcode",
                "plex",
            )
        )

    failed = [c for c in checks if c["status"] == "fail"]
    data["defer"] = bool(failed)
    return R.make(
        checks,
        data,
        verbose=True,  # every check, passed ones too: the guard's report is the list
        ok_summary="Memory is free for the local model",
        summary=("Defer: " + "; ".join(c["message"] for c in failed))
        if failed
        else None,
    )
