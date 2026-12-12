"""Plex Media Server's local API: version, library sections, counts, new items,
and for the movie tools (08) only: match search, apply a match, labels and
collections. Nothing else that writes.

The token goes in the X-Plex-Token header, never the URL, so it can't land in
an access log. `homelab secrets import-plex` can copy the server's own token
from its preferences into the Keychain, if you choose to.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlencode

from homelab.adapters.service_api import Client


def client() -> Client:
    return Client.for_service("plex", lambda token: {"X-Plex-Token": token})


@dataclass(frozen=True)
class Section:
    key: str
    title: str
    type: str  # movie, show, artist, photo
    paths: tuple[str, ...]
    scanned_at: Optional[int]  # epoch seconds
    refreshing: bool
    items: Optional[int] = None
    agent: str = ""  # the metadata agent its match search asks
    language: str = ""


@dataclass(frozen=True)
class Added:
    title: str
    year: Optional[int]
    type: str
    section: str
    added_at: Optional[int]


def version(c: Optional[Client] = None) -> str:
    mc = (c or client()).get("/identity", public=True).get("MediaContainer", {})
    return mc.get("version", "")


def transcodes(c: Optional[Client] = None) -> int:
    """How many sessions Plex is transcoding now (for the memory guard)."""
    mc = (c or client()).get("/status/sessions").get("MediaContainer", {})
    return sum(1 for m in mc.get("Metadata") or [] if "TranscodeSession" in m)


def sections(c: Optional[Client] = None, counts: bool = True) -> list[Section]:
    c = c or client()
    dirs = c.get("/library/sections").get("MediaContainer", {}).get("Directory", [])
    out = []
    for d in dirs:
        key = str(d.get("key", ""))
        items = None
        if counts and key:
            mc = c.get(
                f"/library/sections/{key}/all"
                "?X-Plex-Container-Start=0&X-Plex-Container-Size=0"
            ).get("MediaContainer", {})
            items = mc.get("totalSize", mc.get("size"))
        out.append(
            Section(
                key=key,
                title=d.get("title", ""),
                type=d.get("type", ""),
                paths=tuple(loc.get("path", "") for loc in d.get("Location", [])),
                scanned_at=d.get("scannedAt"),
                refreshing=bool(d.get("refreshing")),
                items=items,
                agent=d.get("agent", ""),
                language=d.get("language", ""),
            )
        )
    return out


def recently_added(limit: int = 5, c: Optional[Client] = None) -> list[Added]:
    mc = (
        (c or client())
        .get(
            "/library/recentlyAdded"
            f"?X-Plex-Container-Start=0&X-Plex-Container-Size={int(limit)}"
        )
        .get("MediaContainer", {})
    )
    return [
        Added(
            title=(
                f"{m['grandparentTitle']}: {m.get('title', '')}"
                if m.get("grandparentTitle")
                else m.get("title", "")
            ),
            year=m.get("year"),
            type=m.get("type", ""),
            section=m.get("librarySectionTitle", ""),
            added_at=m.get("addedAt"),
        )
        for m in mc.get("Metadata", [])[:limit]
    ]


@dataclass(frozen=True)
class Movie:
    key: str  # Plex's ratingKey
    title: str
    year: Optional[int]
    tmdb: Optional[str]
    matched: bool  # Plex's agent found it (not a local:// item)
    files: tuple[str, ...]
    labels: tuple[str, ...]
    added_at: Optional[int]


def _tmdb(guids: list[dict[str, Any]]) -> Optional[str]:
    ids = [g.get("id", "") for g in guids or []]
    return next((g.split("://", 1)[1] for g in ids if g.startswith("tmdb://")), None)


def _movie(m: dict[str, Any]) -> Movie:
    files = tuple(
        p.get("file", "") for media in m.get("Media", []) for p in media.get("Part", [])
    )
    return Movie(
        key=str(m.get("ratingKey", "")),
        title=m.get("title", ""),
        year=m.get("year"),
        tmdb=_tmdb(m.get("Guid", [])),
        matched=not str(m.get("guid", "")).startswith("local://"),
        files=files,
        labels=tuple(lab.get("tag", "") for lab in m.get("Label", [])),
        added_at=m.get("addedAt"),
    )


def movies(section: str, c: Optional[Client] = None) -> list[Movie]:
    c = c or client()
    mc = c.get(f"/library/sections/{section}/all?type=1&includeGuids=1").get(
        "MediaContainer", {}
    )
    return [_movie(m) for m in mc.get("Metadata", [])]


def _key(key: str) -> str:
    if not str(key).isdigit():
        raise ValueError(f"not a Plex ratingKey: {key!r}")
    return str(key)


def movie(key: str, c: Optional[Client] = None) -> Optional[Movie]:
    mc = (c or client()).get(f"/library/metadata/{_key(key)}?includeGuids=1")
    found = mc.get("MediaContainer", {}).get("Metadata", [])
    return _movie(found[0]) if found else None


# --- the movie tools' match search and fix (08) -----------------------------------

SEARCH_TIMEOUT = 30  # the search goes to Plex's metadata provider


def match_search(
    key: str,
    title: str,
    year: Optional[int] = None,
    c: Optional[Client] = None,
) -> list[dict[str, Any]]:
    """Plex's Fix Match search for one item: its SearchResult entries."""
    c = c or client()
    section = movie_section(c)
    params = {"manual": 1, "title": title}
    if year:
        params["year"] = int(year)
    if section and section.agent:
        params.update(agent=section.agent, language=section.language)
    mc = c.get(
        f"/library/metadata/{_key(key)}/matches?{urlencode(params)}",
        timeout=SEARCH_TIMEOUT,
    ).get("MediaContainer", {})
    return [r for r in mc.get("SearchResult", []) if isinstance(r, dict)]


def by_tmdb(key: str, tmdb: str, c: Optional[Client] = None) -> Optional[dict]:
    """Plex's own answer for a TMDB id (searching "tmdb-N"): one result or None."""
    found = match_search(key, f"tmdb-{int(tmdb)}", c=c)
    return found[0] if len(found) == 1 else None


def result_tmdb(r: dict[str, Any]) -> Optional[str]:
    return _tmdb(r.get("Guid", []))


def result_view(r: dict[str, Any]) -> dict[str, Any]:
    return {"title": r.get("name"), "year": r.get("year"), "overview": r.get("summary")}


def apply_match(
    key: str,
    guid: str,
    name: Optional[str] = None,
    year: Optional[int] = None,
    c: Optional[Client] = None,
) -> int:
    params: dict[str, Any] = {"guid": guid}
    if name:
        params["name"] = name
    if year:
        params["year"] = int(year)
    return (c or client()).act(
        "PUT", f"/library/metadata/{_key(key)}/match?{urlencode(params)}", timeout=60
    )


def movie_section(c: Optional[Client] = None) -> Optional[Section]:
    return next((s for s in sections(c, counts=False) if s.type == "movie"), None)


# --- labels and collections (08), the way python-plexapi edits them ---------------

TAG_FIELDS = ("label", "collection")


@dataclass(frozen=True)
class Details:
    """What an access label's rules and its approval need to see."""

    rating: Optional[str]  # contentRating: "G", "PG-13" … or None (unrated)
    genres: tuple[str, ...]
    labels: tuple[str, ...]
    collections: tuple[str, ...]
    minutes: Optional[int]
    summary: str


def details(key: str, c: Optional[Client] = None) -> Optional[Details]:
    mc = (c or client()).get(f"/library/metadata/{_key(key)}")
    found = mc.get("MediaContainer", {}).get("Metadata", [])
    if not found:
        return None
    m = found[0]

    def tags(field: str) -> tuple[str, ...]:
        return tuple(t.get("tag", "") for t in m.get(field, []))

    duration = m.get("duration")
    return Details(
        rating=m.get("contentRating") or None,
        genres=tags("Genre"),
        labels=tags("Label"),
        collections=tags("Collection"),
        minutes=round(duration / 60000) if duration else None,
        summary=m.get("summary", ""),
    )


def _edit(key: str, params: dict[str, Any], c: Optional[Client]) -> int:
    c = c or client()
    section = movie_section(c)
    if section is None:
        raise ValueError("Plex has no movie library")
    query = urlencode({"type": 1, "id": _key(key), **params})
    return c.act("PUT", f"/library/sections/{section.key}/all?{query}")


def set_tags(key: str, field: str, names: list[str], c: Optional[Client] = None) -> int:
    """The item's whole list for `field` (label or collection), locked so a
    metadata refresh keeps it. Send what it has plus what's added."""
    if field not in TAG_FIELDS:
        raise ValueError(f"not a tag field: {field!r}")
    params: dict[str, Any] = {f"{field}[{i}].tag.tag": n for i, n in enumerate(names)}
    params[f"{field}.locked"] = 1
    return _edit(key, params, c)


def remove_tags(
    key: str, field: str, names: list[str], c: Optional[Client] = None
) -> int:
    if field not in TAG_FIELDS:
        raise ValueError(f"not a tag field: {field!r}")
    return _edit(key, {f"{field}[].tag.tag-": ",".join(names)}, c)
