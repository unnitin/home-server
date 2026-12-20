"""New-album suggestions (homelab/domains/suggest.py, 08) against the
in-memory Immich: unsorted photos grouped into trips away from home and busy
days, each a private "Review: New …" album, undoable.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from fake_immich import AlbumRow, FakeImmich, Photo

from homelab import tools
from homelab.domains import suggest

NOW = datetime.now()


def stamp(days_ago: float, hour: int = 10) -> str:
    when = (NOW - timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0)
    return when.strftime("%Y-%m-%dT%H:%M:%S")


@pytest.fixture
def immich(box, monkeypatch) -> FakeImmich:
    fake = FakeImmich()
    home = [Photo(f"h{i}", stamp(i % 60 + 1), "Pune", "India") for i in range(80)]
    # four days in Goa, 40 photos, a month ago
    trip = [
        Photo(f"g{i}", stamp(30 - i // 10, 9 + i % 10), "Goa", "India", ("Alex",))
        for i in range(40)
    ]
    # one busy afternoon at home, 25 photos, a week ago
    party = [Photo(f"b{i}", stamp(7, 14), "Pune", "India", ("Sam",)) for i in range(25)]
    # a short trip: too few photos to suggest
    short = [Photo(f"s{i}", stamp(45 - i, 12), "Lonavala", "India") for i in range(6)]
    fake.add(*home, *trip, *party, *short)
    fake.albums["alb-x"] = AlbumRow("Already sorted", ["g0"])
    fake.install(monkeypatch)
    return fake


def test_a_trip_away_from_home_is_suggested_first_as_a_dry_run(immich):
    res = tools.call("photos_suggest_albums", since="90d", kind="trips")
    assert res["data"]["dry_run"] is True
    (goa,) = res["data"]["suggestions"]["content"]
    assert goa["place"] == "Goa" and goa["photos"] == 39  # g0 is in an album
    assert goa["name"].startswith("Review: New Goa ") and goa["days"] == 4
    assert goa["people"] == ["Alex"]
    assert immich.writes == []


def test_a_busy_day_is_an_event(immich):
    res = tools.call("photos_suggest_albums", since="90d", kind="events")
    names = [s["name"] for s in res["data"]["suggestions"]["content"]]
    assert any(n.startswith("Review: New Pune ") for n in names)


def test_suggestions_become_private_albums_undoably(immich):
    res = tools.call("photos_suggest_albums", since="90d", dry_run=False)
    assert res["status"] == "ok", res
    (made,) = res["data"]["made"]["content"]
    assert len(immich.assets(made["album"])) == 39
    assert immich.albums[immich.id_of(made["album"])].shared is False
    again = tools.call("photos_suggest_albums", since="90d", dry_run=False)
    assert again["summary"].startswith("No new trips")  # that album exists now
    undo = tools.call("curation_undo", change_id=made["change_id"], dry_run=False)
    assert undo["data"]["removed"] == 39 and immich.assets(made["album"]) == []


def test_a_window_without_trips_suggests_nothing(immich):
    res = tools.call("photos_suggest_albums", since="10d", kind="trips")
    assert res["summary"].startswith("No new trips")


def test_a_bad_kind_or_window_is_an_error(immich):
    assert tools.call("photos_suggest_albums", kind="weddings")["status"] == "error"
    assert tools.call("photos_suggest_albums", since="soon")["status"] == "error"


def test_clusters_need_enough_photos_and_days():
    assert suggest.clusters([], "trips") == []
