"""system_resources: the mini's own memory and internal disk.

In December 2026 a process from outside this repo held 14 GB, nearly all of it
in swap, on a 16 GB mini shared by Immich, Plex and the local model. No tool
said so, or said which process it was.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import Mini  # noqa: E402

from homelab import config  # noqa: E402
from homelab.adapters import launchd  # noqa: E402
from homelab.adapters import system as system_adapter  # noqa: E402
from homelab.domains import system  # noqa: E402


@pytest.fixture
def mini(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")
    box = Mini()

    def install(disk_pct: float = 40.0):
        box.internal_disk_pct = disk_pct
        box.install(tmp_path, monkeypatch)
        return box

    box.ready = install
    return box


def by_id(result) -> dict:
    return {c["id"]: c for c in result["checks"]}


def test_a_comfortable_mini_is_ok_and_names_its_biggest_processes(mini):
    mini.ready()
    r = system.resources()
    assert r["status"] == "ok", r["checks"]
    assert r["summary"].startswith("Memory pressure normal, 0.5 GB swap in use")
    top = r["data"]["top"]
    assert top["type"] == "data" and top["source"] == "ps"  # names are untrusted
    assert top["content"][0] == {"pid": 812, "mb": 2344, "name": "Plex Media Server"}
    assert [p["pid"] for p in top["content"]] == [812, 4410, 77]


def test_swap_past_the_manifest_limits(mini):
    lim = config.load().host.resources
    mini.swap_used_mb = (lim.swap_warn_gb + 0.5) * 1024
    mini.swap_total_mb = 16 * 1024
    mini.ready()
    c = by_id(system.resources())["system.memory.swap"]
    assert c["status"] == "warn" and "memory is tight" in c["message"]

    mini.swap_used_mb = (lim.swap_fail_gb + 4) * 1024
    mini.ready()
    r = system.resources()
    c = by_id(r)["system.memory.swap"]
    assert c["status"] == "fail" and "14 GB of swap in use" in c["message"]
    assert any("data.top" in h for h in r["hints"])


@pytest.mark.parametrize("level, status", [(1, None), (2, "warn"), (4, "fail")])
def test_memory_pressure_is_macos_verdict(mini, level, status):
    mini.pressure = level
    mini.ready()
    checks = by_id(system.resources(verbose=True))
    c = checks["system.memory.pressure"]
    assert c["status"] == (status or "ok")


def test_the_internal_disk_against_its_limits(mini):
    mini.ready(disk_pct=96.0)
    c = by_id(system.resources())["system.disk.internal"]
    assert c["status"] == "fail" and c["message"].startswith("internal disk 96% used")


def test_nothing_readable_warns_instead_of_failing(mini, monkeypatch):
    mini.ready()
    monkeypatch.setattr(system_adapter, "internal_disk", lambda path=None: None)
    from homelab import guard

    monkeypatch.setattr(guard, "pressure_level", lambda: None)
    monkeypatch.setattr(guard, "swap_mb", lambda: None)
    r = system.resources()
    assert r["status"] == "warn"
    assert {c["id"] for c in r["checks"]} == {
        "system.memory.pressure",
        "system.memory.swap",
        "system.disk.internal",
    }


def test_the_limits_must_be_ordered():
    with pytest.raises(ValueError):
        config.Resources(swap_warn_gb=10, swap_fail_gb=4)
    with pytest.raises(ValueError):
        config.Resources(disk_warn_pct=95, disk_fail_pct=95)


def test_internal_disk_reads_a_real_folder(tmp_path):
    d = system_adapter.internal_disk(str(tmp_path))
    assert d is not None and 0 <= d["used_pct"] <= 100 and d["free_gb"] >= 0


# --- in the overview and the snapshot ---------------------------------------------


def test_the_overview_shows_memory_trouble_and_where_to_look(mini):
    from homelab.domains import health

    mini.pressure = 4
    mini.swap_used_mb = 14 * 1024
    mini.swap_total_mb = 16 * 1024
    mini.ready()
    r = health.overview()
    ids = [c["id"] for c in r["checks"]]
    assert "system.memory.pressure" in ids and "system.memory.swap" in ids
    assert r["data"]["system"] == {
        "pressure": "critical",
        "swap_gb": 14.0,
        "disk_pct": 40.0,
    }
    assert "system_resources()" in r["hints"] or any(
        "data.top" in h for h in r["hints"]
    )


def test_a_comfortable_mini_adds_nothing_to_the_overview(mini):
    from homelab.domains import health

    mini.ready()
    r = health.overview()
    assert "system" not in r["data"] and r["status"] == "ok"


def test_the_snapshot_records_memory_and_disk(mini):
    from homelab.state import snapshot

    mini.swap_used_mb = 6 * 1024
    mini.swap_total_mb = 8 * 1024
    mini.ready()
    m = snapshot.metrics_of(snapshot.gather())
    assert m["system.swap_gb"] == 6.0
    assert m["system.memory_pressure"] == 1.0
    assert m["system.disk_used_pct"] == 40.0
    fails = snapshot.failing(snapshot.gather())
    assert "system" not in fails  # a warning never opens an incident


def test_critical_memory_opens_an_incident(mini):
    from homelab.state import snapshot

    mini.pressure = 4
    mini.ready()
    assert "system" in snapshot.failing(snapshot.gather())


# --- the snapshot job itself -------------------------------------------------------


def test_a_stopped_snapshot_job_is_reported():
    from datetime import datetime, timezone

    from homelab.domains import health

    now = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
    assert health.snapshot_check("2026-12-19T11:30:00Z", now) is None
    old = health.snapshot_check("2026-12-19T10:00:00Z", now)
    assert old["status"] == "warn" and "last ran at 2026-12-19T10:00Z" in old["message"]
    never = health.snapshot_check(None, now)
    assert (
        never["id"] == "snapshot.stale"
        and "no snapshot has run yet" in never["message"]
    )


def test_stale_means_three_of_the_snapshot_jobs_intervals():
    import plistlib

    from homelab.domains import health

    repo = Path(__file__).resolve().parents[2]
    with open(repo / "launchd" / "io.homelab.snapshot.plist", "rb") as f:
        interval = plistlib.load(f)["StartInterval"]
    assert health.SNAPSHOT_STALE.total_seconds() == 3 * interval


def test_the_overview_says_when_the_snapshot_stopped(mini):
    from homelab.domains import health
    from homelab.state import db

    db.connect()  # a state database with no snapshot in it
    mini.ready()
    r = health.overview()
    assert "snapshot.stale" in [c["id"] for c in r["checks"]]
