"""The movie tools (homelab/domains/movies.py, 08): match candidates from both
servers' own searches, and a fix that applies only what a server offered.

Plex and Jellyfin tokens can't be narrowed, so 08 asks for a test that the
adapters call only the endpoints the tools need: test_the_endpoint_allowlist.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Every Plex and Jellyfin API path the control plane calls ({} is an id).
# A new one is a change to review: what it can do with a token that can do
# anything.
PLEX = {
    "/identity",
    "/status/sessions",
    "/library/sections",
    "/library/sections/{}/all",
    "/library/recentlyAdded",
    "/library/metadata/{}",
    "/library/metadata/{}/matches",  # Fix Match's search
    "/library/metadata/{}/match",  # Fix Match's apply (PUT)
    "/library/sections/all/refresh",  # library_scan
}
JELLYFIN = {
    "/System/Info/Public",
    "/Items/Counts",
    "/Library/VirtualFolders",
    "/ScheduledTasks",
    "/Items",
    "/Items/RemoteSearch/Movie",  # Identify's search
    "/Items/RemoteSearch/Apply/{}",  # Identify's apply
    "/Library/Refresh",  # library_scan
    "/Users",  # finds an administrator, whose view of an item is read
    "/Users/{}/Items/{}",  # an item's whole record, read before its tags change
    "/Items/{}",  # writes that record back, its Tags changed only (POST)
    "/Collections",  # makes a collection
    "/Collections/{}/Items",  # adds to or takes out of one
}


def paths_in(source: str) -> set[str]:
    found = set()
    for raw in re.findall(r'f?"(/[^"?]*)', source):
        found.add(re.sub(r"\{[^}]*\}", "{}", raw))
    return found


def test_the_endpoint_allowlist():
    plex = paths_in((ROOT / "homelab/adapters/plex_api.py").read_text())
    jelly = paths_in((ROOT / "homelab/adapters/jellyfin_api.py").read_text())
    actions = (ROOT / "homelab/domains/actions.py").read_text()
    plex |= set(re.findall(r'plex_api\.client\(\)\.act\("\w+", "([^"]+)"', actions))
    jelly |= set(
        re.findall(r'jellyfin_api\.client\(\)\.act\("\w+", "([^"]+)"', actions)
    )
    assert plex == PLEX
    assert jelly == JELLYFIN
    # Nothing else in the control plane builds a client of its own
    for f in (ROOT / "homelab").rglob("*.py"):
        if f.parent.name == "adapters" or f.name == "actions.py":
            continue
        text = f.read_text()
        assert ".client().act(" not in text or "immich_api" in text, f


# --- the tools, on fake servers ------------------------------------------------------

from dataclasses import dataclass, field  # noqa: E402
from datetime import timedelta  # noqa: E402
from typing import Optional  # noqa: E402

import pytest  # noqa: E402

from homelab import plans, tools  # noqa: E402
from homelab.adapters import jellyfin_api, plex_api  # noqa: E402
from homelab.adapters.service_api import ApiError  # noqa: E402
from homelab.domains import curation, movies  # noqa: E402
from homelab.state import db  # noqa: E402

# TMDB's view of the films the fakes know: id -> (title, year)
TMDB = {
    "438631": ("Dune", 2021),
    "841": ("Dune", 1984),
    "1091": ("The Thing", 1982),
    "60935": ("The Thing", 2011),
    "329865": ("Arrival", 2016),
}
PLEX_GUID = {tmdb: f"plex://movie/5d77{tmdb}" for tmdb in TMDB}


@dataclass
class Film:
    title: str
    year: Optional[int]
    file: str
    plex_tmdb: Optional[str] = None  # None: unmatched on Plex (local://)
    jelly_tmdb: Optional[str] = None
    on_plex: bool = True
    on_jellyfin: bool = True


@dataclass
class FakeServers:
    films: dict[str, Film] = field(default_factory=dict)  # plex key -> film
    writes: list[tuple] = field(default_factory=list)
    plex_down: bool = False
    plex_results_carry_tmdb: bool = False  # does Plex's search say the TMDB id?

    def jid(self, key: str) -> str:
        return f"jf-{key}"

    def plex_movie(self, key: str, f: Film) -> plex_api.Movie:
        return plex_api.Movie(
            key, f.title, f.year, f.plex_tmdb, f.plex_tmdb is not None, (f.file,), (), 1
        )

    def jelly_movie(self, key: str, f: Film) -> jellyfin_api.Movie:
        return jellyfin_api.Movie(
            self.jid(key), f.title, f.year, f.jelly_tmdb, f.file, ()
        )

    def search(self, title: str, year: Optional[int]) -> list[str]:
        words = title.lower()
        return [
            t
            for t, (name, y) in TMDB.items()
            if name.lower() in words or words in name.lower()
        ]

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(curation, "_movie_section", lambda: "1")
        monkeypatch.setattr(
            plex_api,
            "movies",
            lambda section, c=None: [
                self.plex_movie(k, f) for k, f in self.films.items() if f.on_plex
            ],
        )
        monkeypatch.setattr(
            plex_api,
            "movie",
            lambda key, c=None: self.plex_movie(key, self.films[key]),
        )
        monkeypatch.setattr(
            jellyfin_api,
            "movies",
            lambda c=None: [
                self.jelly_movie(k, f) for k, f in self.films.items() if f.on_jellyfin
            ],
        )
        monkeypatch.setattr(
            jellyfin_api,
            "movie",
            lambda jid, c=None: self.jelly_movie(jid[3:], self.films[jid[3:]]),
        )

        def plex_result(t: str) -> dict:
            name, year = TMDB[t]
            r = {
                "guid": PLEX_GUID[t],
                "name": name,
                "year": year,
                "score": 90,
                "summary": f"{name} ({year}), from Plex",
            }
            if self.plex_results_carry_tmdb:
                r["Guid"] = [{"id": f"tmdb://{t}"}]
            return r

        def match_search(key, title, year=None, c=None):
            if self.plex_down:
                raise ApiError("plex: no answer (connection refused)")
            if title.startswith("tmdb-"):
                t = title[5:]
                return [plex_result(t)] if t in TMDB else []
            return [plex_result(t) for t in self.search(title, year)]

        def apply_match(key, guid, name=None, year=None, c=None):
            t = next(t for t, g in PLEX_GUID.items() if g == guid)
            self.films[key].plex_tmdb = t
            self.writes.append(("plex", key, t))
            return 200

        def remote_search(jid, name, year=None, c=None):
            out = []
            for t in self.search(name, year):
                n, y = TMDB[t]
                out.append(
                    {
                        "Name": n,
                        "ProductionYear": y,
                        "ProviderIds": {"Tmdb": t},
                        "Overview": f"{n} ({y}), from TMDB",
                        "SearchProviderName": "TheMovieDb",
                    }
                )
            out.append(
                {
                    "Name": name,
                    "ProductionYear": year,
                    "ProviderIds": {"Imdb": "tt0000001"},
                    "SearchProviderName": "The Open Movie Database",
                }
            )
            return out

        def apply_remote(jid, result, c=None):
            key = jid[3:]
            self.films[key].jelly_tmdb = result["ProviderIds"]["Tmdb"]
            self.writes.append(("jellyfin", key, result["ProviderIds"]["Tmdb"]))
            return 204

        monkeypatch.setattr(plex_api, "match_search", match_search)
        monkeypatch.setattr(
            plex_api,
            "by_tmdb",
            lambda key, tmdb, c=None: (match_search(key, f"tmdb-{tmdb}") or [None])[0],
        )
        monkeypatch.setattr(plex_api, "apply_match", apply_match)
        monkeypatch.setattr(jellyfin_api, "remote_search", remote_search)
        monkeypatch.setattr(jellyfin_api, "apply_remote", apply_remote)


@pytest.fixture
def servers(box, monkeypatch, state_db) -> FakeServers:
    fake = FakeServers()
    root = "/Volumes/warmstore/movies"
    fake.films = {
        "201": Film("Dune 2021 (2160)", 2160, f"{root}/Dune 2021 (2160)/Dune.mkv"),
        "202": Film(
            "The Thing", 1982, f"{root}/The Thing (1982)/t.mkv", "1091", "60935"
        ),
        "203": Film(
            "Arrival", 2016, f"{root}/Arrival (2016)/a.mkv", "329865", "329865"
        ),
        "204": Film("Dune", 2021, f"{root}/Dune (2021)/d.mkv", on_jellyfin=False),
    }
    fake.install(monkeypatch)
    return fake


def approve(res: dict) -> dict:
    assert res["status"] == "approval_required", res
    plans.decide(res["plan_id"], True, "cli")
    return tools.call("plan_execute", plan_id=res["plan_id"])


def candidates(item: str, **kw) -> dict:
    return tools.call("media_match_candidates", item=item, **kw)


def test_media_items_names_each_movie(servers):
    rows = tools.call("media_items")["data"]["items"]["content"]
    assert {r["item"] for r in rows} == {"p201", "p202", "p203", "p204"}


@pytest.mark.parametrize("carry", [False, True])
def test_candidates_come_from_both_servers_merged_by_tmdb(servers, carry):
    servers.plex_results_carry_tmdb = carry
    r = candidates("p201", title="Dune", year=2021)
    assert r["status"] == "ok", r
    rows = r["data"]["candidates"]["content"]
    assert r["data"]["candidates"]["type"] == "data"
    assert [c["tmdb"] for c in rows] == ["438631", "841"]  # the year first
    assert rows[0]["servers"] == ["jellyfin", "plex"]
    assert rows[0]["title"] == "Dune" and rows[0]["year"] == 2021
    assert r["data"]["now"] == {"plex": None, "jellyfin": None}
    assert "2 offered by both servers" in r["summary"]
    assert not servers.writes  # a search changes nothing
    # Only results with a TMDB id are kept (OMDb's IMDb-only one isn't)
    kept = db.connect().execute("SELECT server, tmdb FROM media_candidates").fetchall()
    assert sorted(map(tuple, kept)) == [
        ("jellyfin", "438631"),
        ("jellyfin", "841"),
        ("plex", "438631"),
        ("plex", "841"),
    ]


def test_an_unmatched_movie_is_fixed_on_both_servers(servers):
    candidates("p201", title="Dune", year=2021)
    dry = tools.call("media_fix_match", item="p201", tmdb_id="438631")
    assert dry["data"]["dry_run"] is True and not servers.writes
    assert any(
        "Plex: match 'Dune 2021 (2160)' to Dune (2021)" in s
        for s in dry["data"]["plan"]
    )
    r = tools.call("media_fix_match", item="p201", tmdb_id="438631", dry_run=False)
    assert r["status"] == "ok", r
    assert r["data"]["now"] == {"plex": "438631", "jellyfin": "438631"}
    assert "both servers agree" in r["summary"]
    assert sorted(servers.writes) == [
        ("jellyfin", "201", "438631"),
        ("plex", "201", "438631"),
    ]
    (row,) = db.connect().execute("SELECT kind, detail FROM media_changes").fetchall()
    assert row["kind"] == "match" and '"tmdb": "438631"' in row["detail"]
    again = tools.call("media_fix_match", item="p201", tmdb_id="438631", dry_run=False)
    assert "already match it" in again["summary"]


def test_an_id_no_server_offered_is_refused(servers):
    candidates("p201", title="Dune", year=2021)
    r = tools.call("media_fix_match", item="p201", tmdb_id="603", dry_run=False)
    assert r["data"]["refused"] and "isn't a candidate" in r["summary"]
    assert not servers.writes


def test_candidates_go_stale_after_an_hour(servers, monkeypatch):
    candidates("p201", title="Dune", year=2021)
    later = movies._now() + timedelta(minutes=61)
    monkeypatch.setattr(movies, "_now", lambda: later)
    r = tools.call("media_fix_match", item="p201", tmdb_id="438631", dry_run=False)
    assert r["data"]["refused"] and "last hour" in r["summary"]
    assert not servers.writes


def test_a_matched_movie_is_rematched_only_through_a_plan(servers):
    candidates("p202", title="The Thing", year=1982)
    r = tools.call("media_fix_match", item="p202", tmdb_id="1091", dry_run=False)
    assert r["status"] == "approval_required"  # Jellyfin has it as the 2011 film
    plan = r["data"]["plan"]
    assert plan["summary"] == "Re-match 'The Thing' to TMDB 1091"
    assert any("now TMDB 60935" in s for s in plan["steps"])
    assert not servers.writes
    done = approve(r)
    assert done["status"] == "ok", done
    assert servers.writes == [("jellyfin", "202", "1091")]  # Plex had it right
    assert done["data"]["now"] == {"plex": "1091", "jellyfin": "1091"}


def test_a_movie_on_plex_only_is_fixed_there(servers):
    servers.films["204"].plex_tmdb = None
    servers.plex_results_carry_tmdb = True
    candidates("p204", title="Dune", year=2021)
    r = tools.call("media_fix_match", item="p204", tmdb_id="438631", dry_run=False)
    assert r["status"] == "ok", r
    assert servers.writes == [("plex", "204", "438631")]
    assert r["data"]["now"] == {"plex": "438631"}


def test_without_plex_the_candidates_say_so_and_the_fix_waits(servers):
    servers.plex_down = True
    r = candidates("p201", title="Dune", year=2021)
    assert any(c["id"] == "media.plex.search" for c in r["checks"])
    assert [c["servers"] for c in r["data"]["candidates"]["content"]] == [
        ["jellyfin"],
        ["jellyfin"],
    ]
    f = tools.call("media_fix_match", item="p201", tmdb_id="438631", dry_run=False)
    assert f["data"]["refused"] and "Plex didn't offer" in f["summary"]
    assert not servers.writes


def test_the_fix_needs_the_media_tier_mounted(servers, box):
    candidates("p201", title="Dune", year=2021)
    box.unmount(box.m.media.tier)
    r = tools.call("media_fix_match", item="p201", tmdb_id="438631", dry_run=False)
    assert r["data"]["refused"] and not servers.writes


@pytest.mark.parametrize("item", ["", "x1", "p1; rm -rf /", "p999"])
def test_unknown_or_malformed_items(servers, item):
    r = candidates(item)
    assert r["status"] == "error"
    assert not servers.writes


def test_plex_only_results_without_tmdb_ids_are_shown_not_fixable(servers):
    servers.films["204"].plex_tmdb = None
    r = candidates("p204", title="Dune", year=2021)
    rows = r["data"]["candidates"]["content"]
    assert [c["tmdb"] for c in rows] == [None, None]
    assert any(c["id"] == "media.plex.no_tmdb" for c in r["checks"])
    f = tools.call("media_fix_match", item="p204", tmdb_id="438631", dry_run=False)
    assert f["data"]["refused"] and not servers.writes


# --- what the adapters send ----------------------------------------------------------

import json as _json  # noqa: E402

from homelab import secrets  # noqa: E402
from homelab.adapters import http  # noqa: E402


@pytest.fixture
def wire(monkeypatch):
    """Every request the adapters make, answered from `answers` by path."""
    sent: list[dict] = []
    answers: dict[str, object] = {}

    def request(method, url, headers=None, body=None, timeout=5, max_bytes=0):
        path = url.split("://", 1)[1].split("/", 1)[1]
        sent.append(
            {
                "method": method,
                "path": "/" + path,
                "body": body,
                "timeout": timeout,
                "headers": headers or {},
            }
        )
        key = "/" + path.split("?", 1)[0]
        payload = answers.get(key, {})
        return http.Response(url, 200, _json.dumps(payload).encode())

    monkeypatch.setattr(http, "request", request)
    monkeypatch.setattr(secrets, "get", lambda name, fresh=False: "test-key")
    return type("Wire", (), {"sent": sent, "answers": answers})()


def test_plex_match_search_and_apply_requests(wire):
    wire.answers["/library/sections"] = {
        "MediaContainer": {
            "Directory": [
                {
                    "key": "1",
                    "type": "movie",
                    "agent": "tv.plex.agents.movie",
                    "language": "en-US",
                    "title": "Movies",
                }
            ]
        }
    }
    wire.answers["/library/metadata/101/matches"] = {
        "MediaContainer": {
            "SearchResult": [
                {"guid": "plex://movie/5d77", "name": "Dune", "year": 2021}
            ]
        }
    }
    found = plex_api.match_search("101", "Dune", 2021)
    assert found == [{"guid": "plex://movie/5d77", "name": "Dune", "year": 2021}]
    search = wire.sent[-1]
    assert search["method"] == "GET" and search["timeout"] == 30
    assert search["path"] == (
        "/library/metadata/101/matches?manual=1&title=Dune&year=2021"
        "&agent=tv.plex.agents.movie&language=en-US"
    )
    assert search["headers"]["X-Plex-Token"] == "test-key"  # a header, not the URL
    plex_api.apply_match("101", "plex://movie/5d77", "Dune", 2021)
    put = wire.sent[-1]
    assert put["method"] == "PUT" and put["path"] == (
        "/library/metadata/101/match?guid=plex%3A%2F%2Fmovie%2F5d77&name=Dune&year=2021"
    )
    with pytest.raises(ValueError):
        plex_api.apply_match("101/../../x", "plex://movie/5d77")


def test_jellyfin_identify_search_and_apply_requests(wire):
    wire.answers["/Items/RemoteSearch/Movie"] = [
        {"Name": "Dune", "ProductionYear": 2021, "ProviderIds": {"Tmdb": "438631"}}
    ]
    found = jellyfin_api.remote_search("abc-123", "Dune", 2021)
    assert jellyfin_api.result_tmdb(found[0]) == "438631"
    search = wire.sent[-1]
    assert search["method"] == "POST" and search["path"] == "/Items/RemoteSearch/Movie"
    assert search["body"] == {
        "SearchInfo": {"Name": "Dune", "Year": 2021},
        "ItemId": "abc-123",
        "IncludeDisabledProviders": False,
    }
    jellyfin_api.apply_remote("abc-123", found[0])
    apply = wire.sent[-1]
    assert apply["path"] == "/Items/RemoteSearch/Apply/abc-123?ReplaceAllImages=false"
    assert apply["body"] == found[0]  # the result exactly as the search returned it
    with pytest.raises(ValueError):
        jellyfin_api.apply_remote("../Users", found[0])


# --- media_label and media_unlabel ---------------------------------------------------

from homelab.domains import movie_labels  # noqa: E402


@dataclass
class Meta:
    rating: Optional[str] = "PG-13"
    genres: tuple = ("Science Fiction",)
    plex_rating: Optional[str] = None  # when Plex says otherwise
    labels: list = field(default_factory=list)  # Plex labels
    collections: list = field(default_factory=list)  # Plex collections
    tags: list = field(default_factory=list)  # Jellyfin tags


@pytest.fixture
def shelf(servers, monkeypatch):
    meta = {k: Meta() for k in servers.films}
    meta["203"].labels = ["Family movie night"]
    meta["203"].tags = ["Family movie night"]
    boxes: dict[str, set] = {}  # Jellyfin collections: name -> plex keys
    wrote: list[tuple] = []

    def pdetails(key, c=None):
        m = meta[key]
        return plex_api.Details(
            m.plex_rating or m.rating,
            m.genres,
            tuple(m.labels),
            tuple(m.collections),
            96,
            "A summary.",
        )

    def jdetails(jid, c=None):
        m = meta[jid[3:]]
        return jellyfin_api.Details(m.rating, m.genres, tuple(m.tags), 96, "A summary.")

    def pset(key, kind, names, c=None):
        wrote.append(("plex", kind, key, tuple(names)))
        setattr(meta[key], "labels" if kind == "label" else "collections", list(names))
        return 200

    def premove(key, kind, names, c=None):
        wrote.append(("plex-remove", kind, key, tuple(names)))
        attr = "labels" if kind == "label" else "collections"
        setattr(
            meta[key], attr, [n for n in getattr(meta[key], attr) if n not in names]
        )
        return 200

    def jset(jid, tags, c=None):
        wrote.append(("jellyfin", "tags", jid[3:], tuple(tags)))
        meta[jid[3:]].tags = list(tags)
        return 204

    def jadd(name, ids, c=None):
        boxes.setdefault(name, set()).update(i[3:] for i in ids)
        wrote.append(("jellyfin", "collection", name, tuple(sorted(ids))))
        return "box-1"

    def jremove(name, ids, c=None):
        boxes.get(name, set()).difference_update(i[3:] for i in ids)
        return "box-1"

    monkeypatch.setattr(plex_api, "details", pdetails)
    monkeypatch.setattr(jellyfin_api, "details", jdetails)
    monkeypatch.setattr(plex_api, "set_tags", pset)
    monkeypatch.setattr(plex_api, "remove_tags", premove)
    monkeypatch.setattr(jellyfin_api, "set_tags", jset)
    monkeypatch.setattr(jellyfin_api, "add_to_collection", jadd)
    monkeypatch.setattr(jellyfin_api, "remove_from_collection", jremove)
    return type("Shelf", (), {"meta": meta, "boxes": boxes, "wrote": wrote})()


def label(items, name, **kw):
    return tools.call("media_label", items=items, label=name, **kw)


def test_a_label_goes_on_both_servers_keeping_the_others(shelf):
    dry = label(["p201", "p203"], "Sci-fi night")
    assert dry["data"]["dry_run"] is True and not shelf.wrote
    r = label(["p201", "p203"], "Sci-fi night", dry_run=False)
    assert r["status"] == "ok", r
    assert shelf.meta["203"].labels == ["Family movie night", "Sci-fi night"]
    assert shelf.meta["203"].tags == ["Family movie night", "Sci-fi night"]
    assert shelf.meta["201"].labels == ["Sci-fi night"]
    assert r["data"]["change"].startswith("m-")
    again = label(["p201", "p203"], "Sci-fi night", dry_run=False)
    assert "already carry it" in again["summary"]


def test_a_collection_goes_on_both_servers(shelf):
    r = label(["p201", "p203"], "Dune and friends", kind="collection", dry_run=False)
    assert r["status"] == "ok", r
    assert shelf.meta["201"].collections == ["Dune and friends"]
    assert shelf.boxes["Dune and friends"] == {"201", "203"}


def test_an_access_label_is_always_a_plan_showing_what_a_parent_judges(shelf):
    shelf.meta["203"].rating = "G"
    shelf.meta["203"].genres = ("Animation", "Family")
    r = label(["p203"], "toddler", dry_run=False)
    assert r["status"] == "approval_required", r
    plan = r["data"]["plan"]
    assert plan["summary"] == "Add label 'Toddler' on 1 movie"
    assert "rated G, Animation, Family, 96 min" in plan["steps"][0]
    assert "will show this movie" in plan["effects"][0]
    assert not shelf.wrote
    done = approve(r)
    assert done["status"] == "ok", done
    assert "Toddler" in shelf.meta["203"].labels and "Toddler" in shelf.meta["203"].tags


@pytest.mark.parametrize(
    "rating, genres, plex_rating, why",
    [
        ("PG", ("Family",), None, "rated PG"),
        (None, ("Family",), None, "unrated"),
        ("G", ("Animation", "Horror"), None, "genre Horror"),
        ("G", ("Family",), "PG", "Plex: rated PG"),  # both servers must agree
    ],
)
def test_an_access_label_is_refused_outright_outside_its_rules(
    shelf, rating, genres, plex_rating, why
):
    m = shelf.meta["203"]
    m.rating, m.genres, m.plex_rating = rating, genres, plex_rating
    for dry in (True, False):
        r = label(["p203"], "Toddler", dry_run=dry)
        assert r["data"]["refused"] and why in r["summary"], r
        assert r["status"] != "approval_required"  # no plan to approve at all
    assert not shelf.wrote


def test_an_access_label_is_never_a_collection(shelf):
    shelf.meta["203"].rating = "G"
    r = label(["p203"], "Toddler", kind="collection", dry_run=False)
    assert r["data"]["refused"] and "never a collection" in r["summary"]


def test_taking_an_access_label_off_needs_no_approval(shelf):
    shelf.meta["203"].labels.append("Toddler")
    shelf.meta["203"].tags.append("Toddler")
    r = tools.call("media_unlabel", items=["p203"], label="Toddler", dry_run=False)
    assert r["status"] == "ok", r
    assert "Toddler" not in shelf.meta["203"].labels
    assert "Toddler" not in shelf.meta["203"].tags


def test_taking_any_other_label_off_is_a_plan(shelf):
    r = tools.call(
        "media_unlabel", items=["p203"], label="Family movie night", dry_run=False
    )
    assert r["status"] == "approval_required" and not shelf.wrote
    assert approve(r)["status"] == "ok"
    assert shelf.meta["203"].labels == [] and shelf.meta["203"].tags == []


def test_many_movies_at_once_is_a_plan(shelf, monkeypatch):
    monkeypatch.setattr(movie_labels, "DIRECT_MAX", 1)
    r = label(["p201", "p203"], "Weekend", dry_run=False)
    assert r["status"] == "approval_required" and not shelf.wrote


@pytest.mark.parametrize("name", ["", "a,b", "x" * 65, "bad\nname"])
def test_bad_label_names(shelf, name):
    r = label(["p201"], name, dry_run=False)
    assert r["data"]["refused"] and not shelf.wrote


def test_plex_label_edits_send_the_whole_list_locked(wire):
    wire.answers["/library/sections"] = {
        "MediaContainer": {
            "Directory": [
                {"key": "1", "type": "movie", "agent": "tv.plex.agents.movie"}
            ]
        }
    }
    plex_api.set_tags("101", "label", ["Family movie night", "Sci-fi night"])
    put = wire.sent[-1]
    assert put["method"] == "PUT" and put["path"] == (
        "/library/sections/1/all?type=1&id=101"
        "&label%5B0%5D.tag.tag=Family+movie+night"
        "&label%5B1%5D.tag.tag=Sci-fi+night&label.locked=1"
    )
    plex_api.remove_tags("101", "collection", ["Weekend"])
    assert wire.sent[-1]["path"] == (
        "/library/sections/1/all?type=1&id=101&collection%5B%5D.tag.tag-=Weekend"
    )
    with pytest.raises(ValueError):
        plex_api.set_tags("101", "contentRating", ["G"])


def test_jellyfin_tags_change_only_the_tags(wire):
    wire.answers["/Users"] = [{"Id": "admin1", "Policy": {"IsAdministrator": True}}]
    record = {"Id": "abc", "Name": "Arrival", "Tags": ["a"], "OfficialRating": "PG-13"}
    wire.answers["/Users/admin1/Items/abc"] = record
    jellyfin_api.set_tags("abc", ["a", "Sci-fi night"])
    post = wire.sent[-1]
    assert post["method"] == "POST" and post["path"] == "/Items/abc"
    assert post["body"] == {**record, "Tags": ["a", "Sci-fi night"]}


# --- media_enrich -------------------------------------------------------------------

from homelab.domains import movie_enrich  # noqa: E402


@pytest.mark.parametrize(
    "path, title, year, tmdb",
    [
        ("/m/Dune (2021)/Dune (2021).mkv", "Dune", 2021, None),
        ("/m/Dune (2021) {tmdb-438631}/Dune.mkv", "Dune", 2021, "438631"),
        ("/m/Dune (2021) [tmdbid-438631]/Dune.mkv", "Dune", 2021, "438631"),
        ("/m/Blade Runner 2049 (2017)/b.mkv", "Blade Runner 2049", 2017, None),
        ("/m/loose/Arrival (2016).mkv", "Arrival", 2016, None),
    ],
)
def test_what_a_folder_says(path, title, year, tmdb):
    assert movie_enrich.expected(path) == movie_enrich.Expected(title, year, tmdb)
    assert movie_enrich.expected("/m/Home videos/clip.mov") is None


def enrich(**kw) -> dict:
    return movie_enrich.run(say=lambda line: None, pause_s=0, **kw)


@pytest.mark.parametrize("carry", [False, True])
def test_a_backfill_fixes_only_the_unambiguous(servers, carry):
    servers.plex_results_carry_tmdb = carry
    out = enrich(scope="backfill")
    assert out["checked"] == 4 and out["ok"] == 1  # Arrival
    why = {r["item"]: r["why"] for r in out["review"]}
    if carry:  # Plex says which TMDB film each result is: Dune (2021) is fixable
        assert [f["item"] for f in out["fixed"]] == ["p204"]
        assert servers.writes == [("plex", "204", "438631")]
    else:  # Plex only, and its results don't say: nothing to fix it by
        assert out["fixed"] == [] and "no candidate" in why["p204"]
        assert servers.writes == []
    assert "servers disagree" in why["p202"]  # The Thing: a person decides
    assert "no candidate" in why["p201"]  # 'Dune 2021 (2160)': the old parser's name
    assert servers.films["202"].jelly_tmdb == "60935"  # nothing re-matched


def test_a_clean_folder_is_matched_on_both_servers(servers):
    servers.films["201"].file = "/Volumes/warmstore/movies/Dune (2021)/Dune.mkv"
    out = enrich(scope="item", item="p201")
    assert out["fixed"][0]["tmdb"] == "438631"
    assert sorted(servers.writes) == [
        ("jellyfin", "201", "438631"),
        ("plex", "201", "438631"),
    ]


def test_an_id_in_the_folder_decides_between_remakes(servers):
    folder = "Dune (1984) {tmdb-841}"
    servers.films["201"].file = f"/Volumes/warmstore/movies/{folder}/d.mkv"
    out = enrich(scope="item", item="p201")
    assert out["fixed"][0]["tmdb"] == "841"


def test_a_match_that_disagrees_with_its_folder_is_for_review(servers):
    servers.films["203"].file = "/Volumes/warmstore/movies/Arrival (2017)/a.mkv"
    out = enrich(scope="item", item="p203")
    assert out["review"][0]["why"] == "matched to a 2016 film; the folder says 2017"
    assert not servers.writes


def test_new_since_covers_only_recent_additions(servers):
    assert enrich(scope="new_since", since_s=3600)["checked"] == 0


def test_the_tool_runs_it_as_a_job(servers, box):
    dry = tools.call("media_enrich", scope="backfill")
    assert dry["data"]["dry_run"] is True and not box.submitted
    r = tools.call("media_enrich", scope="new_since", since="3d", dry_run=False)
    assert r["status"] == "pending", r
    (job,) = box.submitted
    assert job["argv"] == [
        "python",
        "-m",
        "homelab",
        "media-enrich",
        "--scope",
        "new_since",
        "--since",
        "3d",
    ]
    assert job["lock"] == "media"
    bad = tools.call("media_enrich", scope="item", dry_run=False)
    assert bad["status"] == "error"


def test_enrich_waits_for_the_media_tier(servers, box):
    box.unmount(box.m.media.tier)
    r = tools.call("media_enrich", scope="backfill", dry_run=False)
    assert r["data"]["refused"] and not box.submitted
