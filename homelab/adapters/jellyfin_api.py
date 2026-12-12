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

from homelab.adapters.service_api import Client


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
