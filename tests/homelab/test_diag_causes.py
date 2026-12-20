"""Checks an agent can reason over: what explains what (`cause`), since when
(`since`), and what works today but won't survive a reboot (`boot`).

On 2026-12-19 the mini had warmstore offline, Plex and Jellyfin down because of
it, and Colima running while its job was held. The checks listed those as
unrelated failures and said nothing about the reboot.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import Mini, Tier  # noqa: E402

from homelab import result as R  # noqa: E402
from homelab.adapters import launchd  # noqa: E402
from homelab.domains import health, services, storage  # noqa: E402
from homelab.state import db, incidents  # noqa: E402


@pytest.fixture
def mini(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")
    box = Mini()

    def install():
        box.install(tmp_path, monkeypatch)
        return box

    box.ready = install
    return box


def offline() -> Tier:
    return Tier(mounted=False, set_status="", members=[])


def by_id(result) -> dict:
    return {c["id"]: c for c in result["checks"]}


# --- the envelope ---------------------------------------------------------------------


def test_the_summary_names_a_root_cause_with_what_it_takes_down():
    checks = [
        R.check(
            "service.plex.health",
            "fail",
            "plex is down because warmstore is not mounted (health: refused)",
            "plex",
            cause="storage.warmstore.mounted",
        ),
        R.check("storage.warmstore.mounted", "fail", "warmstore is gone", "warmstore"),
        R.check("service.landing.health", "fail", "landing: no answer", "landing"),
    ]
    r = R.make(checks)
    assert r["summary"] == (
        "3 failing: warmstore is gone → plex down; landing: no answer"
    )
    # root causes first, then what nothing explains, then what's explained
    assert [c["id"] for c in r["checks"]] == [
        "storage.warmstore.mounted",
        "service.landing.health",
        "service.plex.health",
    ]


def test_a_cause_outside_the_result_still_reads_on_its_own():
    """service_status alone has no storage checks: the message says why."""
    c = R.check(
        "service.plex.health",
        "fail",
        "plex is down because warmstore is not mounted (health: refused)",
        "plex",
        cause="storage.warmstore.mounted",
    )
    r = R.make([c])
    assert r["summary"].startswith("1 failing: plex is down because warmstore")
    assert R.causes([c]) == []


def test_a_check_without_a_cause_has_no_cause_key():
    assert "cause" not in R.check("a.b", "fail", "m", "a")


# --- services -------------------------------------------------------------------------


def test_a_service_down_because_its_tier_is_missing_names_the_tier(mini):
    mini.tiers["warmstore"] = offline()
    mini.http_down = {"plex"}
    mini.ready()
    r = services.status("plex")
    c = by_id(r)["service.plex.health"]
    assert c["cause"] == "storage.warmstore.mounted"
    assert c["message"].startswith("plex is down because warmstore is not mounted (")
    assert r["data"]["state"] == "down"


def test_a_service_down_with_its_tiers_mounted_has_no_cause(mini):
    mini.http_down = {"plex"}
    mini.ready()
    c = by_id(services.status("plex"))["service.plex.health"]
    assert "cause" not in c and c["message"].startswith("plex health:")


def test_immich_down_because_colima_is(mini):
    mini.docker_down = True
    mini.http_down = {"immich"}
    mini.ready()
    r = services.status()
    immich = [
        c for c in r["checks"] if c["component"] == "immich" and c["status"] == "fail"
    ]
    assert immich
    for c in immich:
        assert c["cause"].startswith("service.colima."), c
        assert "immich is down because colima is down" in c["message"]


def test_a_held_job_whose_service_runs_warns_about_the_next_reboot(mini):
    """Colima on the mini today: up, its job held."""
    mini.held = {"io.homelab.colima"}
    mini.ready()
    r = services.status("colima")
    assert r["data"]["state"] == "up"  # it works now
    boot = by_id(r)["service.colima.boot"]
    assert boot["status"] == "warn"
    assert "won't start after a reboot" in boot["message"]


def test_a_held_job_with_nothing_running_has_no_reboot_warning(mini):
    mini.held = {"io.homelab.media.watcher"}
    mini.ready()
    r = services.status("media_watcher", verbose=True)
    assert "service.media_watcher.boot" not in by_id(r)


# --- since ----------------------------------------------------------------------------


def test_failing_checks_say_since_when(mini):
    conn = db.connect()
    incidents.open_(
        conn,
        "warmstore",
        "fail",
        "warmstore is not mounted",
        "snapshot",
        key="auto:warmstore",
        ts="2026-12-09T08:07:41Z",
    )
    mini.tiers["warmstore"] = offline()
    mini.ready()
    c = by_id(storage.status("all"))["storage.warmstore.mounted"]
    assert c["since"] == "2026-12-09T08:07Z"


def test_no_state_database_means_no_since(mini):
    mini.tiers["warmstore"] = offline()
    mini.ready()
    c = by_id(storage.status("all"))["storage.warmstore.mounted"]
    assert "since" not in c


# --- the overview ---------------------------------------------------------------------


def test_the_overview_leads_with_the_root_cause(mini):
    """The mini on 2026-12-19, as far as the fake goes."""
    conn = db.connect()
    incidents.open_(
        conn,
        "warmstore",
        "fail",
        "x",
        "snapshot",
        key="auto:warmstore",
        ts="2026-12-09T08:07:41Z",
    )
    mini.tiers["warmstore"] = offline()
    mini.http_down = {"plex", "jellyfin"}
    mini.held = {"io.homelab.colima"}
    mini.ready()
    r = health.overview()
    assert r["status"] == "fail"
    assert "warmstore is not mounted" in r["summary"]
    assert "→ plex, jellyfin down" in r["summary"] or (
        "→ jellyfin, plex down" in r["summary"]
    )
    root = r["data"]["causes"][0]
    assert root["id"] == "storage.warmstore.mounted"
    assert set(root["affects"]) == {"plex", "jellyfin"}
    assert root["since"] == "2026-12-09T08:07Z"
    order = [c["id"] for c in r["checks"]]
    assert order[0] == "storage.warmstore.mounted"
    assert R.size(r) < health.LIMIT
