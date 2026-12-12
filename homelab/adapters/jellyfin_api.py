"""Jellyfin's API (10.11): version, item counts, libraries, last library scan,
and for the movie tools (08) only: Identify's search, apply its result, tags and
collections. Nothing else that writes.

Needs an API key (Dashboard → API Keys). The key goes in the Authorization
header (`MediaBrowser Token="…"`), never the URL.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import quote

from homelab.adapters.service_api import ApiError, Client


def client() -> Client:
    return Client.for_service(
        "jellyfin", lambda key: {"Authorization": f'MediaBrowser Token="{key}"'}
    )


@dataclass(frozen=True)
class Library:
    name: str
    type: str  # movies, tvshows, mixed …
    paths: tuple[str, ...]


@dataclass(frozen=True)
class Scan:
    status: str  # Completed, Failed, Cancelled, Aborted, or "" (never ran)
    ended: str  # ISO time, UTC
    state: str  # Idle or Running


def version(c: Optional[Client] = None) -> str:
    return (c or client()).get("/System/Info/Public", public=True).get("Version", "")


def counts(c: Optional[Client] = None) -> dict[str, int]:
    data = (c or client()).get("/Items/Counts")
    keys = ("MovieCount", "SeriesCount", "EpisodeCount", "BoxSetCount")
    return {k.removesuffix("Count").lower(): int(data.get(k, 0)) for k in keys}


def libraries(c: Optional[Client] = None) -> list[Library]:
    return [
        Library(
            name=f.get("Name", ""),
            type=f.get("CollectionType", "") or "mixed",
            paths=tuple(f.get("Locations") or ()),
        )
        for f in (c or client()).get("/Library/VirtualFolders")
    ]


def last_scan(c: Optional[Client] = None) -> Optional[Scan]:
    for task in (c or client()).get("/ScheduledTasks"):
        if task.get("Key") == "RefreshLibrary" or task.get("Name") == (
            "Scan Media Library"
        ):
            last = task.get("LastExecutionResult") or {}
            return Scan(
                status=last.get("Status", ""),
                ended=last.get("EndTimeUtc", ""),
                state=task.get("State", ""),
            )
    return None


@dataclass(frozen=True)
class Movie:
    id: str
    title: str
    year: Optional[int]
    tmdb: Optional[str]
    path: str
    tags: tuple[str, ...]


def _movie(i: dict[str, Any]) -> Movie:
    return Movie(
        id=i.get("Id", ""),
        title=i.get("Name", ""),
        year=i.get("ProductionYear"),
        tmdb=(i.get("ProviderIds") or {}).get("Tmdb") or None,
        path=i.get("Path", ""),
        tags=tuple(i.get("Tags") or ()),
    )


def movies(c: Optional[Client] = None) -> list[Movie]:
    data = (c or client()).get(
        "/Items?IncludeItemTypes=Movie&Recursive=true&Fields=ProviderIds,Path,Tags"
    )
    return [_movie(i) for i in data.get("Items", [])]


def _id(item_id: str) -> str:
    if not item_id or not all(ch.isalnum() or ch == "-" for ch in item_id):
        raise ValueError(f"not a Jellyfin item id: {item_id!r}")
    return quote(item_id)


def movie(item_id: str, c: Optional[Client] = None) -> Optional[Movie]:
    data = (c or client()).get(
        f"/Items?Ids={_id(item_id)}&Fields=ProviderIds,Path,Tags"
    )
    found = data.get("Items", [])
    return _movie(found[0]) if found else None


# --- the movie tools' match search and fix (08) -----------------------------------

SEARCH_TIMEOUT = 30  # Identify's search goes to TMDB


def remote_search(
    item_id: str,
    name: str,
    year: Optional[int] = None,
    c: Optional[Client] = None,
) -> list[dict[str, Any]]:
    """Identify's search for one movie: RemoteSearchResult entries."""
    info: dict[str, Any] = {"Name": name}
    if year:
        info["Year"] = int(year)
    body = {"SearchInfo": info, "ItemId": item_id, "IncludeDisabledProviders": False}
    found = (c or client()).post(
        "/Items/RemoteSearch/Movie", body, timeout=SEARCH_TIMEOUT
    )
    return [r for r in found or [] if isinstance(r, dict)]


def result_tmdb(r: dict[str, Any]) -> Optional[str]:
    return (r.get("ProviderIds") or {}).get("Tmdb") or None


def result_view(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "title": r.get("Name"),
        "year": r.get("ProductionYear"),
        "overview": r.get("Overview"),
    }


def apply_remote(
    item_id: str, result: dict[str, Any], c: Optional[Client] = None
) -> int:
    """Identify's apply: the result exactly as its search returned it."""
    return (c or client()).act(
        "POST",
        f"/Items/RemoteSearch/Apply/{_id(item_id)}?ReplaceAllImages=false",
        result,
        timeout=60,
    )


# --- tags and collections (08) ------------------------------------------------------


def admin_id(c: Optional[Client] = None) -> str:
    """The first administrator: whose view of an item its full record comes from."""
    for u in (c or client()).get("/Users"):
        if (u.get("Policy") or {}).get("IsAdministrator"):
            return str(u.get("Id", ""))
    raise ApiError("jellyfin: no administrator user")


def full_item(item_id: str, c: Optional[Client] = None) -> dict[str, Any]:
    c = c or client()
    return c.get(f"/Users/{_id(admin_id(c))}/Items/{_id(item_id)}")


@dataclass(frozen=True)
class Details:
    rating: Optional[str]  # OfficialRating, or None (unrated)
    genres: tuple[str, ...]
    tags: tuple[str, ...]
    minutes: Optional[int]
    summary: str


def details(item_id: str, c: Optional[Client] = None) -> Details:
    i = full_item(item_id, c)
    ticks = i.get("RunTimeTicks")
    return Details(
        rating=i.get("OfficialRating") or None,
        genres=tuple(i.get("Genres") or ()),
        tags=tuple(i.get("Tags") or ()),
        minutes=round(ticks / 600_000_000) if ticks else None,
        summary=i.get("Overview") or "",
    )


def set_tags(item_id: str, tags: list[str], c: Optional[Client] = None) -> int:
    """Jellyfin updates an item from its whole record: read it, change Tags only,
    send it back (checked in a rehearsal VM: nothing else changes)."""
    c = c or client()
    item = full_item(item_id, c)
    item["Tags"] = list(tags)
    return c.act("POST", f"/Items/{_id(item_id)}", item)


def collection_id(name: str, c: Optional[Client] = None) -> Optional[str]:
    data = (c or client()).get("/Items?IncludeItemTypes=BoxSet&Recursive=true")
    for i in data.get("Items", []):
        if i.get("Name") == name:
            return str(i.get("Id"))
    return None


def collection_members(cid: str, c: Optional[Client] = None) -> set[str]:
    data = (c or client()).get(f"/Items?ParentId={_id(cid)}&Recursive=true")
    return {str(i.get("Id")) for i in data.get("Items", [])}


def add_to_collection(name: str, ids: list[str], c: Optional[Client] = None) -> str:
    """Into the collection named `name`, made if it's new. Returns its id."""
    c = c or client()
    joined = ",".join(_id(i) for i in ids)
    cid = collection_id(name, c)
    if cid is None:
        made = c.post(f"/Collections?Name={quote(name)}&Ids={joined}", None)
        return str((made or {}).get("Id", ""))
    c.act("POST", f"/Collections/{_id(cid)}/Items?Ids={joined}")
    return cid


def remove_from_collection(
    name: str, ids: list[str], c: Optional[Client] = None
) -> Optional[str]:
    c = c or client()
    cid = collection_id(name, c)
    if cid is not None:
        joined = ",".join(_id(i) for i in ids)
        c.act("DELETE", f"/Collections/{_id(cid)}/Items?Ids={joined}")
    return cid
