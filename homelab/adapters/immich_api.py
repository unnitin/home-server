"""Immich's API (v2): version, library statistics and background job queues,
and for curation (08) albums, people and search, plus the few writes curation
makes: create a private review album, add photos to an album, take photos out
of one. Nothing here deletes or trashes a photo, deletes an album or shares one.

Statistics and jobs need an admin's API key (Account settings → API keys).
Per-user statistics carry people's names, so only totals are returned.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from homelab.adapters.service_api import Client


def client() -> Client:
    return Client.for_service("immich", lambda key: {"x-api-key": key})


@dataclass(frozen=True)
class Stats:
    photos: int
    videos: int
    usage_bytes: int
    users: int


@dataclass(frozen=True)
class Queue:
    name: str
    active: int
    waiting: int
    failed: int
    delayed: int
    paused: int
    is_active: bool
    is_paused: bool

    @property
    def backlog(self) -> int:
        return self.active + self.waiting + self.delayed


def version(c: Optional[Client] = None) -> str:
    v = (c or client()).get("/server/version", public=True)
    return f"{v.get('major', 0)}.{v.get('minor', 0)}.{v.get('patch', 0)}"


def statistics(c: Optional[Client] = None) -> Stats:
    s = (c or client()).get("/server/statistics")
    return Stats(
        photos=int(s.get("photos", 0)),
        videos=int(s.get("videos", 0)),
        usage_bytes=int(s.get("usage", 0)),
        users=len(s.get("usageByUser") or []),
    )


def queues(c: Optional[Client] = None) -> list[Queue]:
    data = (c or client()).get("/jobs")
    out = []
    for name, q in sorted(data.items()):
        counts = q.get("jobCounts") or {}
        status = q.get("queueStatus") or {}
        out.append(
            Queue(
                name=name,
                active=int(counts.get("active", 0)),
                waiting=int(counts.get("waiting", 0)),
                failed=int(counts.get("failed", 0)),
                delayed=int(counts.get("delayed", 0)),
                paused=int(counts.get("paused", 0)),
                is_active=bool(status.get("isActive")),
                is_paused=bool(status.get("isPaused")),
            )
        )
    return out


# --- curation reports (read-only; 08-curation.md) --------------------------------
# Only ids, dates, city/country, people's names and album names leave here:
# never GPS coordinates, never an image.


@dataclass(frozen=True)
class Album:
    id: str
    name: str
    assets: int
    shared: bool
    owned: bool
    start: str  # ISO date of the earliest photo, "" when empty
    end: str


@dataclass(frozen=True)
class Asset:
    id: str
    type: str  # IMAGE or VIDEO
    taken: str  # ISO date-time
    city: str
    country: str
    people: tuple[str, ...]


def _album(a: dict, me: str) -> Album:
    return Album(
        id=a.get("id", ""),
        name=a.get("albumName", ""),
        assets=int(a.get("assetCount", 0)),
        shared=bool(a.get("shared")),
        owned=(a.get("ownerId") == me) if me else True,
        start=(a.get("startDate") or "")[:10],
        end=(a.get("endDate") or "")[:10],
    )


def _asset(a: dict) -> Asset:
    exif = a.get("exifInfo") or {}
    return Asset(
        id=a.get("id", ""),
        type=a.get("type", ""),
        taken=exif.get("dateTimeOriginal") or a.get("fileCreatedAt") or "",
        city=exif.get("city") or "",
        country=exif.get("country") or "",
        people=tuple(p.get("name") for p in a.get("people") or [] if p.get("name")),
    )


def me(c: Optional[Client] = None) -> str:
    return (c or client()).get("/users/me").get("id", "")


def albums(c: Optional[Client] = None) -> list[Album]:
    c = c or client()
    mine = me(c)
    seen: dict[str, Album] = {}
    for shared in ("false", "true"):
        for a in c.get(f"/albums?shared={shared}"):
            seen.setdefault(a.get("id", ""), _album(a, mine))
    return sorted(seen.values(), key=lambda a: a.name.lower())


def album_assets(
    album_id: str, c: Optional[Client] = None
) -> tuple[Album, list[Asset]]:
    c = c or client()
    a = c.get(f"/albums/{album_id}?withoutAssets=false")
    return _album(a, ""), [_asset(x) for x in a.get("assets") or []]


def not_in_album(taken_after: str, limit: int = 1000, c: Optional[Client] = None):
    """Photos and videos in no album, taken after an ISO date (metadata search)."""
    c = c or client()
    found: list[Asset] = []
    page = 1
    while len(found) < limit:
        body = {
            "isNotInAlbum": True,
            "takenAfter": taken_after,
            "withExif": True,
            "withPeople": True,
            "size": min(250, limit - len(found)),
            "page": page,
        }
        assets = c.post("/search/metadata", body).get("assets") or {}
        found += [_asset(x) for x in assets.get("items") or []]
        nxt = assets.get("nextPage")
        if not nxt:
            break
        page = int(nxt)
    return found


# --- curation: search and the writes review makes (08) ----------------------------

SEARCH_PAGE = 250
# The first smart search after Immich's machine learning has sat idle loads
# its model (it unloads after 5 minutes by default): seconds, not the usual 10.
SMART_TIMEOUT = 60.0


@dataclass(frozen=True)
class Filters:
    """What a rule narrows a search to. Place is a city or a country."""

    person_ids: tuple[str, ...] = ()
    place: str = ""
    place_is_country: bool = False
    taken_after: str = ""  # ISO date-time
    taken_before: str = ""
    not_in_album: bool = False
    uploaded_after: str = ""  # ISO date-time: added to Immich since

    def body(self) -> dict:
        b: dict = {"withExif": True, "withPeople": True}
        if self.person_ids:
            b["personIds"] = list(self.person_ids)
        if self.place:
            b["country" if self.place_is_country else "city"] = self.place
        if self.taken_after:
            b["takenAfter"] = self.taken_after
        if self.taken_before:
            b["takenBefore"] = self.taken_before
        if self.not_in_album:
            b["isNotInAlbum"] = True
        if self.uploaded_after:
            b["createdAfter"] = self.uploaded_after
        return b


def people(c: Optional[Client] = None) -> dict[str, str]:
    """Named people: lowercased name -> person id (unnamed faces left out)."""
    data = (c or client()).get("/people?withHidden=false&size=1000")
    rows = data.get("people") if isinstance(data, dict) else data
    return {
        p["name"].strip().lower(): p["id"]
        for p in rows or []
        if p.get("name") and p.get("id")
    }


def _pages(
    c: Client, path: str, body: dict, limit: int, timeout: Optional[float] = None
) -> list[Asset]:
    found: list[Asset] = []
    page = 1
    while len(found) < limit:
        req = {**body, "size": min(SEARCH_PAGE, limit - len(found)), "page": page}
        assets = (c.post(path, req, timeout=timeout) or {}).get("assets") or {}
        found += [_asset(x) for x in assets.get("items") or []]
        nxt = assets.get("nextPage")
        if not nxt:
            break
        page = int(nxt)
    return found


def search(filters: Filters, limit: int = 2000, c: Optional[Client] = None):
    """Photos and videos matching the filters (metadata search), newest first."""
    return _pages(c or client(), "/search/metadata", filters.body(), limit)


def smart(
    query: str, filters: Filters, limit: int = 200, c: Optional[Client] = None
) -> list[Asset]:
    """Immich's CLIP search for a phrase, best match first, within the filters."""
    body = {**filters.body(), "query": query}
    return _pages(c or client(), "/search/smart", body, limit, SMART_TIMEOUT)


def create_album(name: str, c: Optional[Client] = None) -> str:
    """A new album owned by the key's user, shared with no one. Returns its id."""
    made = (c or client()).send(
        "POST",
        "/albums",
        {"albumName": name, "description": "Made by homelab curation for review"},
    )
    return (made or {}).get("id", "")


def add_to_album(
    album_id: str, ids: list[str], c: Optional[Client] = None
) -> list[str]:
    """Add photos to an album. Returns the ids Immich added (it skips those
    already there), so undo takes out exactly those."""
    if not ids:
        return []
    answer = (c or client()).send("PUT", f"/albums/{album_id}/assets", {"ids": ids})
    return [r.get("id", "") for r in answer or [] if r.get("success")]


def remove_from_album(album_id: str, ids: list[str], c: Optional[Client] = None) -> int:
    """Take photos out of an album (the photos themselves stay)."""
    if not ids:
        return 0
    answer = (c or client()).send("DELETE", f"/albums/{album_id}/assets", {"ids": ids})
    return sum(1 for r in answer or [] if r.get("success"))
