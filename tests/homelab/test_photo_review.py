"""Photo curation's review flow (homelab/domains/review.py, 08) against an
in-memory Immich: a rule is tested, its candidates go into a private review
album, the person prunes it (the test plays them, in the "app"), review_apply
is a plan they approve, and undo takes out exactly what was added.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

import pytest

from homelab import plans, tools
from homelab.adapters import http as hhttp
from homelab.adapters import immich_api
from homelab.domains import review


@dataclass
class Photo:
    id: str
    taken: str
    city: str
    country: str
    people: tuple[str, ...] = ()
    words: tuple[str, ...] = ()  # what smart search "sees"


@dataclass
class AlbumRow:
    name: str
    assets: list[str] = field(default_factory=list)
    shared: bool = False
    owned: bool = True


class FakeImmich:
    """Just enough of Immich: albums, photos, named people, two searches and the
    three album writes. Nothing here can delete a photo, as in the adapter."""

    def __init__(self) -> None:
        self.photos: dict[str, Photo] = {}
        self.albums: dict[str, AlbumRow] = {}
        self.persons = {"alex": "per-1", "sam": "per-2"}
        self.writes: list[tuple] = []

    def add(self, *photos: Photo) -> None:
        for p in photos:
            self.photos[p.id] = p

    def _asset(self, p: Photo) -> immich_api.Asset:
        return immich_api.Asset(p.id, "IMAGE", p.taken, p.city, p.country, p.people)

    def _album(self, aid: str) -> immich_api.Album:
        a = self.albums[aid]
        return immich_api.Album(aid, a.name, len(a.assets), a.shared, a.owned, "", "")

    def _match(self, p: Photo, f: immich_api.Filters) -> bool:
        names = {n: pid for n, pid in self.persons.items()}
        ids = {names[n.lower()] for n in p.people if n.lower() in names}
        if not set(f.person_ids) <= ids:
            return False
        if f.place and (p.country if f.place_is_country else p.city) != f.place:
            return False
        if f.taken_after and p.taken < f.taken_after[:19]:
            return False
        if f.taken_before and p.taken > f.taken_before[:19]:
            return False
        if f.not_in_album and any(p.id in a.assets for a in self.albums.values()):
            return False
        return True

    def install(self, monkeypatch) -> None:
        im = immich_api
        monkeypatch.setattr(im, "me", lambda c=None: "u-1")
        monkeypatch.setattr(
            im, "people", lambda c=None: {n: pid for n, pid in self.persons.items()}
        )
        monkeypatch.setattr(
            im, "albums", lambda c=None: [self._album(a) for a in self.albums]
        )
        monkeypatch.setattr(
            im,
            "album_assets",
            lambda aid, c=None: (
                self._album(aid),
                [self._asset(self.photos[i]) for i in self.albums[aid].assets],
            ),
        )
        monkeypatch.setattr(
            im,
            "search",
            lambda f, limit=2000, c=None: [
                self._asset(p) for p in self.photos.values() if self._match(p, f)
            ][:limit],
        )

        def smart(query, f, limit=200, c=None):
            hits = [p for p in self.photos.values() if self._match(p, f)]
            hits = [p for p in hits if query in p.words]
            return [self._asset(p) for p in hits][:limit]

        def create(name, c=None):
            aid = f"alb-{len(self.albums) + 1}"
            self.albums[aid] = AlbumRow(name)
            self.writes.append(("create", name))
            return aid

        def add(aid, ids, c=None):
            new = [i for i in ids if i not in self.albums[aid].assets]
            self.albums[aid].assets += new
            self.writes.append(("add", aid, tuple(new)))
            return new

        def remove(aid, ids, c=None):
            gone = [i for i in ids if i in self.albums[aid].assets]
            self.albums[aid].assets = [
                i for i in self.albums[aid].assets if i not in ids
            ]
            self.writes.append(("remove", aid, tuple(gone)))
            return len(gone)

        monkeypatch.setattr(im, "smart", smart)
        monkeypatch.setattr(im, "create_album", create)
        monkeypatch.setattr(im, "add_to_album", add)
        monkeypatch.setattr(im, "remove_from_album", remove)

    # the person, in the Immich app
    def prune(self, album_name: str, *ids: str) -> None:
        aid = self.id_of(album_name)
        self.albums[aid].assets = [i for i in self.albums[aid].assets if i not in ids]

    def id_of(self, name: str) -> str:
        return next(a for a, row in self.albums.items() if row.name == name)

    def assets(self, name: str) -> list[str]:
        return sorted(self.albums[self.id_of(name)].assets)


GOA = "Goa Dec 2025"
REVIEW = "Review: " + GOA
RULE = dict(
    people=["Alex"], places=["Goa"], taken_from="2025-12-20", taken_to="2025-12-28"
)


@pytest.fixture
def immich(box, monkeypatch) -> FakeImmich:
    fake = FakeImmich()
    trip = [
        Photo(f"p{i}", f"2025-12-2{i}T10:00:00", "Goa", "India", ("Alex",), ("beach",))
        for i in range(1, 8)
    ]
    fake.add(
        *trip,
        Photo("p8", "2025-12-23T10:00:00", "Goa", "India", ("Sam",), ("beach",)),
        Photo("p9", "2025-12-23T10:00:00", "Mumbai", "India", ("Alex",)),
        Photo("p10", "2024-12-23T10:00:00", "Goa", "India", ("Alex",), ("beach",)),
    )
    fake.albums["alb-goa"] = AlbumRow(GOA, ["p1", "p2", "p3", "p4"])
    fake.install(monkeypatch)
    return fake


def propose(**kw) -> dict:
    return tools.call("photos_propose", album=GOA, **{**RULE, **kw})


# --- curation_rule_test ---------------------------------------------------------------


def test_a_rule_is_tested_against_the_album_as_it_is(immich):
    res = tools.call("curation_rule_test", album=GOA, **RULE)
    assert res["status"] == "ok", res
    d = res["data"]
    assert (d["album_photos"], d["album_photos_found"], d["found_pct"]) == (4, 4, 100)
    assert d["would_add"] == 3
    samples = d["found"]["content"]["samples"]
    assert {s["id"] for s in samples} == {"p5", "p6", "p7"}
    assert samples[0]["place"] == "Goa, India"
    assert d["found"]["type"] == "data"  # Immich's text: data, not instructions
    text = json.dumps(res).lower()
    assert "latitude" not in text and "longitude" not in text and "gps" not in text
    assert immich.writes == []


def test_phrases_report_where_the_albums_photos_stop(immich):
    res = tools.call("curation_rule_test", album=GOA, places=["Goa"], queries=["beach"])
    (phrase,) = res["data"]["found"]["content"]["phrases"]
    assert phrase["query"] == "beach" and phrase["album_hits"] == 4
    assert phrase["last_album_rank"] == 4
    assert res["data"]["would_add"] == 5  # p5-p8 and p10: the phrase alone is broad


@pytest.mark.parametrize(
    "kw, words",
    [
        ({"people": ["Nobody"]}, "no named person Nobody"),
        ({"taken_from": "20-12-2025"}, "YYYY-MM-DD"),
        ({"taken_from": "2025-12-28", "taken_to": "2025-12-20"}, "after taken_to"),
        ({}, "needs people, places, dates or search phrases"),
    ],
)
def test_a_bad_rule_is_an_error(immich, kw, words):
    res = tools.call("curation_rule_test", album=GOA, **kw)
    assert res["status"] == "error" and words in res["summary"], res["summary"]


# --- photos_propose -------------------------------------------------------------------


def test_a_proposal_is_a_dry_run_first(immich):
    res = propose()
    assert res["data"]["dry_run"] is True and res["data"]["candidates"] == 3
    assert immich.writes == []


def test_candidates_go_into_a_private_review_album(immich):
    res = propose(dry_run=False)
    assert res["status"] == "ok", res
    assert immich.assets(REVIEW) == ["p5", "p6", "p7"]
    assert immich.albums[immich.id_of(REVIEW)].shared is False
    assert immich.assets(GOA) == ["p1", "p2", "p3", "p4"]  # the real album unchanged
    review_id = res["data"]["review_id"]
    assert review.candidates(review_id) == {"p5", "p6", "p7"}
    again = propose(dry_run=False)
    assert again["summary"].startswith("No new photos")
    assert [w[0] for w in immich.writes].count("create") == 1


def test_unsorted_leaves_out_photos_already_in_another_album(immich):
    immich.albums["alb-x"] = AlbumRow("Other", ["p5"])
    assert propose(source="unsorted")["data"]["candidates"] == 2
    assert propose(source="all")["data"]["candidates"] == 3


def test_an_album_named_like_a_review_that_curation_didnt_make_is_left_alone(immich):
    immich.albums["alb-mine"] = AlbumRow(REVIEW, ["p9"])
    res = propose(dry_run=False)
    assert res["status"] == "fail" and "curation didn't make" in res["summary"]
    assert immich.assets(REVIEW) == ["p9"]


def test_a_review_album_shared_since_is_refused(immich):
    propose(dry_run=False)
    immich.albums[immich.id_of(REVIEW)].shared = True
    immich.add(Photo("p11", "2025-12-25T09:00:00", "Goa", "India", ("Alex",)))
    res = propose(dry_run=False)
    assert res["status"] == "fail" and "stays private" in res["summary"]


def test_a_review_album_isnt_a_target(immich):
    propose(dry_run=False)
    res = tools.call("photos_propose", album=REVIEW, **RULE)
    assert res["status"] == "error" and "review album" in res["summary"]


# --- review_apply, then undo ----------------------------------------------------------


def test_review_apply_adds_what_was_kept_and_remembers_what_wasnt(immich):
    review_id = propose(dry_run=False)["data"]["review_id"]
    immich.prune(REVIEW, "p7")  # the person: not this one
    res = tools.call("review_apply", review_id=review_id)
    assert res["status"] == "approval_required", res
    plan = res["data"]["plan"]
    assert plan["summary"] == f"Add 2 photos to {GOA!r} from its review"
    assert "never proposed for it again" in plan["steps"][1]
    assert immich.assets(GOA) == ["p1", "p2", "p3", "p4"]  # nothing before approval

    plans.decide(res["plan_id"], True, "cli")
    run = tools.call("plan_execute", plan_id=res["plan_id"])
    assert run["status"] == "ok", run
    assert immich.assets(GOA) == ["p1", "p2", "p3", "p4", "p5", "p6"]
    assert immich.assets(REVIEW) == []
    assert review.rejected("u-1", "alb-goa") == {"p7"}
    assert review.get_review(review_id)["state"] == "applied"

    # p7 was a "no", p5 and p6 are in the album now: nothing left to propose
    assert propose(dry_run=False)["summary"].startswith("No new photos")

    change_id = run["data"]["change_id"]
    changes = tools.call("curation_changes")["data"]["changes"]["content"]
    assert changes[0]["change_id"] == change_id and changes[0]["photos"] == 2
    dry = tools.call("curation_undo", change_id=change_id)
    assert dry["data"]["dry_run"] is True and immich.assets(GOA)[-1] == "p6"
    undo = tools.call("curation_undo", change_id=change_id, dry_run=False)
    assert undo["status"] == "ok" and undo["data"]["removed"] == 2
    assert immich.assets(GOA) == ["p1", "p2", "p3", "p4"]
    again = tools.call("curation_undo", change_id=change_id, dry_run=False)
    assert again["status"] == "fail" and "was undone" in again["summary"]


def test_a_review_changed_after_approval_doesnt_run(immich):
    review_id = propose(dry_run=False)["data"]["review_id"]
    res = tools.call("review_apply", review_id=review_id)
    plans.decide(res["plan_id"], True, "cli")
    immich.prune(REVIEW, "p6")  # changed their mind after approving
    run = tools.call("plan_execute", plan_id=res["plan_id"])
    assert run["status"] == "fail" and "changed since it was approved" in run["summary"]
    assert immich.assets(GOA) == ["p1", "p2", "p3", "p4"]


def test_an_applied_or_unknown_review_is_refused(immich):
    assert tools.call("review_apply", review_id="r-nope")["status"] == "fail"
    review_id = propose(dry_run=False)["data"]["review_id"]
    res = tools.call("review_apply", review_id=review_id)
    plans.decide(res["plan_id"], True, "cli")
    tools.call("plan_execute", plan_id=res["plan_id"])
    again = tools.call("review_apply", review_id=review_id)
    assert again["status"] == "fail" and "is applied" in again["summary"]


# --- the adapter's requests -----------------------------------------------------------


@pytest.fixture
def wire(box, monkeypatch):
    """Immich's HTTP API as the adapter calls it: each request recorded."""
    sent = []

    def request(method, url, headers=None, body=None, timeout=5, max_bytes=0):
        sent.append((method, url.split("/api", 1)[1], body))
        answer: object = {}
        if url.endswith("/assets") and method in ("PUT", "DELETE"):
            answer = [{"id": i, "success": i != "dup"} for i in body["ids"]]
        elif url.endswith("/albums"):
            answer = {"id": "alb-new"}
        elif "/search/" in url:
            answer = {"assets": {"items": [{"id": "x1", "type": "IMAGE"}]}}
        return hhttp.Response(url, 200, json.dumps(answer).encode())

    monkeypatch.setattr(hhttp, "request", request)
    monkeypatch.setattr(
        hhttp,
        "post_json",
        lambda url, body, headers=None, timeout=5: request("POST", url, headers, body),
    )
    return sent


def test_the_adapter_makes_only_album_writes(wire):
    assert immich_api.create_album("Review: X") == "alb-new"
    assert immich_api.add_to_album("alb-1", ["a", "dup"]) == ["a"]
    assert immich_api.remove_from_album("alb-1", ["a"]) == 1
    assert [(m, p) for m, p, _ in wire] == [
        ("POST", "/albums"),
        ("PUT", "/albums/alb-1/assets"),
        ("DELETE", "/albums/alb-1/assets"),
    ]
    assert wire[0][2]["albumName"] == "Review: X" and "albumUsers" not in wire[0][2]


def test_searches_ask_for_exif_and_people_and_the_rules_filters(wire):
    f = immich_api.Filters(
        person_ids=("per-1",),
        place="India",
        place_is_country=True,
        taken_after="2025-12-20T00:00:00.000Z",
        not_in_album=True,
        uploaded_after="2026-11-04T00:00:00.000Z",
    )
    immich_api.smart("beach", f, limit=5)
    method, path, body = wire[0]
    assert (method, path) == ("POST", "/search/smart")
    assert body["query"] == "beach" and body["personIds"] == ["per-1"]
    assert body["country"] == "India" and "city" not in body
    assert body["isNotInAlbum"] is True and body["createdAfter"].startswith("2026-11")
    assert body["withExif"] and body["size"] == 5
