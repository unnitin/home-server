"""Texts when a storage tier starts or stops failing (homelab/alerts.py).

Snapshots run on the fake mini (fakes.py) at chosen times, with texts captured
instead of sent. Each test has its own state database (conftest.py).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import Mini, Tier  # noqa: E402

from homelab import alerts  # noqa: E402
from homelab import exec as hexec  # noqa: E402
from homelab.adapters import imessage, launchd  # noqa: E402
from homelab.state import db, incidents, snapshot  # noqa: E402

TO = "+15550000000"
DOWN = Tier(mounted=False, set_status="", members=[])
UP = Tier(members=[("disk4s2", "Online"), ("disk5s2", "Online")])


@pytest.fixture
def conn(state_db):
    return db.connect()


@pytest.fixture
def mini(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")
    monkeypatch.setattr(snapshot, "backup", lambda conn, now=None: None)
    box = Mini()
    box.ready = lambda: box.install(tmp_path, monkeypatch) or box
    return box


@pytest.fixture
def texts(monkeypatch):
    sent: list[str] = []

    def send(to, text, timeout=20):
        assert to == TO
        sent.append(text)
        return hexec.ExecResult(("osascript",), 0, "sent\n", "")

    monkeypatch.setenv("HOMELAB_SECRET_IMESSAGE_TO", TO)
    monkeypatch.setattr(imessage, "send", send)
    return sent


def snap(conn, mini, monkeypatch, hhmm: str, day: str = "2026-12-09"):
    ts = f"{day}T{hhmm}:00Z"
    mini.ready()
    monkeypatch.setattr(db, "now", lambda: ts)
    monkeypatch.setattr(incidents, "now", lambda: ts)
    return snapshot.take(conn)


def told(conn) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT body FROM incident_events WHERE body LIKE 'texted %' ORDER BY rowid"
        )
    ]


def test_a_tier_going_offline_is_texted_and_so_is_its_return(
    conn, mini, monkeypatch, texts
):
    snap(conn, mini, monkeypatch, "08:00")
    mini.tiers["faststore"] = DOWN
    out = snap(conn, mini, monkeypatch, "08:15")
    assert out["texted"] == {"texted": 1}
    assert texts == [
        "Home server: faststore is not mounted (needed by services). "
        "storage_status has the details."
    ]
    snap(conn, mini, monkeypatch, "08:30")  # still down: nothing new to say
    assert len(texts) == 1
    mini.tiers["faststore"] = UP
    snap(conn, mini, monkeypatch, "11:30")
    assert texts[1] == (
        "Home server: Over after 3 h 15 min: faststore is not mounted (needed by "
        "services)."
    )
    assert told(conn) == [
        "texted failing: faststore is not mounted (needed by services)",
        "texted over: faststore is not mounted (needed by services)",
    ]


def test_a_quick_return_is_texted_once_the_hour_is_up(conn, mini, monkeypatch, texts):
    mini.tiers["faststore"] = DOWN
    snap(conn, mini, monkeypatch, "08:00")
    mini.tiers["faststore"] = UP
    snap(conn, mini, monkeypatch, "08:15")
    snap(conn, mini, monkeypatch, "08:45")
    assert len(texts) == 1  # within the hour of the first text
    snap(conn, mini, monkeypatch, "09:00")
    assert texts[1].startswith("Home server: Over after 15 min: faststore")
    snap(conn, mini, monkeypatch, "10:00")
    assert len(texts) == 2


def test_a_flapping_tier_texts_once_an_hour_at_most(conn, mini, monkeypatch, texts):
    for hhmm, tier in (("08:00", DOWN), ("08:15", UP), ("08:30", DOWN), ("08:45", UP)):
        mini.tiers["faststore"] = tier
        snap(conn, mini, monkeypatch, hhmm)
    assert len(texts) == 1
    mini.tiers["faststore"] = DOWN
    snap(conn, mini, monkeypatch, "09:00")  # failing, as the last text said
    assert len(texts) == 1
    mini.tiers["faststore"] = UP
    snap(conn, mini, monkeypatch, "09:15")
    assert len(texts) == 2 and "Over after" in texts[1]


def test_a_mirror_losing_a_disk_is_texted(conn, mini, monkeypatch, texts):
    mini.tiers["faststore"] = Tier(
        set_status="Degraded", members=[("disk4s2", "Online"), ("disk5s2", "Failed")]
    )
    snap(conn, mini, monkeypatch, "08:00")
    assert texts == [
        "Home server: faststore RAID Degraded: disk5s2 Failed. "
        "storage_status has the details."
    ]


def test_a_rebuilding_mirror_or_a_detached_archive_texts_nothing(
    conn, mini, monkeypatch, texts
):
    mini.tiers["faststore"] = Tier(
        set_status="Degraded",
        members=[("disk4s2", "Online"), ("disk5s2", "Rebuilding")],
    )
    mini.tiers["coldstore"] = DOWN  # the archive, often detached: a warning
    snap(conn, mini, monkeypatch, "08:00")
    assert texts == []


def test_two_tiers_at_once_are_one_text(conn, mini, monkeypatch, texts):
    mini.tiers["faststore"] = DOWN
    mini.tiers["warmstore"] = DOWN
    out = snap(conn, mini, monkeypatch, "08:00")
    assert out["texted"] == {"texted": 2} and len(texts) == 1
    assert "faststore is not mounted" in texts[0]
    assert "warmstore is not mounted" in texts[0]


def test_a_stopped_service_texts_nothing(conn, mini, monkeypatch, texts):
    mini.http_down.add("plex")
    out = snap(conn, mini, monkeypatch, "08:00")
    assert any(  # it is an incident, just not a text
        conn.execute("SELECT component FROM incidents WHERE id=?", (i,)).fetchone()[0]
        == "plex"
        for i in out["incidents"]["opened"]
    )
    assert texts == []


def test_an_incident_open_before_is_never_texted(conn, mini, monkeypatch, texts):
    mini.tiers["faststore"] = DOWN
    monkeypatch.delenv("HOMELAB_SECRET_IMESSAGE_TO")  # no recipient yet
    out = snap(conn, mini, monkeypatch, "08:00")
    assert out["texted"]["texted"] == 0 and "recipient" in out["texted"]["why"]
    monkeypatch.setenv("HOMELAB_SECRET_IMESSAGE_TO", TO)
    snap(conn, mini, monkeypatch, "08:15")
    mini.tiers["faststore"] = UP
    snap(conn, mini, monkeypatch, "10:00")
    assert texts == [] and told(conn) == []


def test_a_text_that_fails_never_fails_the_snapshot(conn, mini, monkeypatch, texts):
    def broken(to, text, timeout=20):
        raise hexec.ExecError("osascript timed out")

    monkeypatch.setattr(imessage, "send", broken)
    mini.tiers["faststore"] = DOWN
    out = snap(conn, mini, monkeypatch, "08:00")
    assert out["incidents"]["opened"] and out["texted"]["texted"] == 0
    assert "timed out" in out["texted"]["why"] and told(conn) == []


def test_a_hand_opened_incident_is_not_texted(conn, texts):
    iid = incidents.open_(conn, "faststore", "fail", "checking the dock", "cli")
    changes = {"opened": [iid], "reopened": [], "resolved": []}
    assert alerts.due(conn, ["faststore"], changes, "2026-12-09T08:00:00Z") == []


@pytest.mark.parametrize(
    "opened, closed, says",
    [
        ("08:00", "08:25", "25 min"),
        ("08:00", "11:10", "3 h 10 min"),
        ("08:00", "10:00", "2 h"),
    ],
)
def test_how_long_it_took(opened, closed, says):
    day = "2026-12-09T{}:00Z"
    assert alerts.took(day.format(opened), day.format(closed)) == says
    assert alerts.took("2026-12-06T08:00:00Z", "2026-12-09T09:00:00Z") == "3 days"
