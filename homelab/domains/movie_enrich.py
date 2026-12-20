"""media_enrich (docs/mcp-refactor/08): every movie's match, checked without a model.

For each movie in scope, its folder says what it should be: `Dune (2021)`, and
`Dune (2021) {tmdb-438631}` once named with its id. Then:

- ok: matched on every server it's on, to one TMDB id, and that agrees with
  the folder (its id, or its title and year);
- fixed: unmatched everywhere, and exactly one candidate, offered by every
  server it's on, has the folder's title and year (or its id). That one is
  applied with media_fix_match's own fix: the T1 case, nothing re-matched;
- review: anything else, with why. A person or the curation agent looks
  (media_match_candidates, media_fix_match, which makes a plan for a movie
  that's matched already). Nothing uncertain is ever applied here.

Saved movie rules (labels from ratings or genres) don't exist yet; when they
do, they run on the "ok" movies here.

Runs as a job (`python -m homelab media-enrich`), one movie at a time: a fix
makes each server re-read one file, and warmstore's dock stalls under
parallel reads (D33).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Callable, Optional

from homelab.adapters import jellyfin_api, plex_api
from homelab.adapters.service_api import ApiError
from homelab.domains import curation, movies

FOLDER = re.compile(
    r"^(?P<title>.+?)\s*\((?P<year>\d{4})\)\s*"
    r"(?:[\[{(]tmdb(?:id)?-(?P<tmdb>\d+)[\]})])?"  # {tmdb-N}, [tmdbid-N]
)
SCOPES = ("item", "new_since", "backfill")
PAUSE_S = 1.0  # between movies that needed a search


@dataclass(frozen=True)
class Expected:
    title: str
    year: Optional[int]
    tmdb: Optional[str]


def expected(path: str) -> Optional[Expected]:
    """What the movie's folder (or, failing that, its file) says it is."""
    p = PurePosixPath(path)
    for name in (p.parent.name, p.stem):
        m = FOLDER.match(name)
        if m:
            return Expected(m["title"].strip(), int(m["year"]), m["tmdb"])
    return None


def _agrees(c: dict[str, Any], want: Expected) -> bool:
    if want.tmdb:
        return c.get("tmdb") == want.tmdb
    return movies._norm(c.get("title") or "") == movies._norm(want.title) and (
        c.get("year") == want.year
    )


def check(found: movies.Item) -> dict[str, Any]:
    """One movie's verdict: ok, fixed or review, and why."""
    out: dict[str, Any] = {"item": found.item, "title": found.title, "file": found.file}
    want = expected(found.file)
    ids = {k: v for k, v in found.matched_ids.items() if k in _servers(found)}
    if want is None:
        return {**out, "verdict": "review", "why": "the folder isn't 'Title (Year)'"}
    out["expected"] = {"title": want.title, "year": want.year, "tmdb": want.tmdb}
    matched = {v for v in ids.values() if v}
    if len(matched) == 1 and all(ids.values()):
        tmdb = matched.pop()
        if want.tmdb and tmdb != want.tmdb:
            why = f"matched to TMDB {tmdb}; the folder says tmdb-{want.tmdb}"
            return {**out, "verdict": "review", "why": why}
        if not want.tmdb and found.year and found.year != want.year:
            why = f"matched to a {found.year} film; the folder says {want.year}"
            return {**out, "verdict": "review", "why": why}
        return {**out, "verdict": "ok", "tmdb": tmdb}
    if len(matched) > 1:
        why = "the servers disagree: " + ", ".join(f"{s} {v}" for s, v in ids.items())
        return {**out, "verdict": "review", "why": why}
    ranked, _, warnings = movies.search(found, want.title, want.year)
    servers = _servers(found)
    sure = [
        c
        for c in ranked
        if all(s in c["servers"] for s in servers) and _agrees(c, want)
    ]
    if len(sure) != 1:
        why = (
            "no candidate offered by every server has the folder's title and year"
            if not sure
            else f"{len(sure)} candidates fit the folder"
        )
        if warnings:
            why += f" ({warnings[0]['message']})"
        return {**out, "verdict": "review", "why": why, "candidates": len(ranked)}
    bound = movies.fix_plan(found.item, sure[0]["tmdb"])
    if isinstance(bound, str):
        return {**out, "verdict": "review", "why": bound}
    if bound["rematch"]:  # matched on one server already: a person decides
        why = f"matched on {', '.join(bound['rematch'])} already; a re-match is a plan"
        return {**out, "verdict": "review", "why": why}
    result = movies.fix(bound)
    if result["status"] != "ok":
        return {**out, "verdict": "review", "why": result["summary"]}
    return {
        **out,
        "verdict": "fixed",
        "tmdb": sure[0]["tmdb"],
        "summary": result["summary"],
    }


def _servers(found: movies.Item) -> list[str]:
    return [s for s, x in (("plex", found.plex), ("jellyfin", found.jelly)) if x]


def in_scope(scope: str, since_s: Optional[int], item: Optional[str]) -> list[str]:
    """The item handles a run covers, oldest first."""
    if scope == "item":
        return [item] if item else []
    section = curation._movie_section()
    plex = plex_api.movies(section) if section else []
    rows = curation.join_movies(plex, jellyfin_api.movies())
    if scope == "new_since":
        cutoff = time.time() - (since_s or 0)
        rows = [r for r in rows if r.get("added_at") and r["added_at"] >= cutoff]
    rows.sort(key=lambda r: r.get("added_at") or 0)
    return [r["item"] for r in rows]


def run(
    scope: str,
    since_s: Optional[int] = None,
    item: Optional[str] = None,
    say: Callable[[str], None] = print,
    pause_s: float = PAUSE_S,
) -> dict[str, Any]:
    """Check every movie in scope; returns the counts and each fix and review."""
    handles = in_scope(scope, since_s, item)
    say(f"::stage checking {len(handles)} movies")
    fixed, review, ok, errors = [], [], 0, []
    for n, handle in enumerate(handles, 1):
        try:
            found = movies.find(handle)
            if isinstance(found, str):
                review.append({"item": handle, "verdict": "review", "why": found})
                continue
            searched = not (found.matched_ids and all(found.matched_ids.values()))
            v = check(found)
        except ApiError as err:
            errors.append({"item": handle, "error": str(err)[:180]})
            continue
        if v["verdict"] == "ok":
            ok += 1
        elif v["verdict"] == "fixed":
            fixed.append(v)
        else:
            review.append(v)
        say(f"::progress {round(100 * n / max(1, len(handles)))}")
        if searched and pause_s:
            time.sleep(pause_s)
    return {
        "scope": scope,
        "checked": len(handles),
        "ok": ok,
        "fixed": fixed,
        "review": review[:100],
        "review_count": len(review),
        "errors": errors[:20],
    }


# --- the tool (T1 → job) ----------------------------------------------------------

ITEM = re.compile(r"^[pj][A-Za-z0-9-]{1,64}$")
SINCE = re.compile(r"^\d{1,4}[hd]$")


def media_enrich(
    scope: str = "new_since",
    since: str = "7d",
    item: Optional[str] = None,
    dry_run: bool = True,
) -> dict:
    from homelab import config, jobs
    from homelab import result as R
    from homelab.domains import actions

    tool = "media_enrich"
    if scope not in SCOPES:
        return R.error(f"scope is one of {', '.join(SCOPES)}")
    if scope == "item" and not (item and ITEM.match(item)):
        return R.error("scope 'item' needs an item from media_items", ["media_items()"])
    if scope == "new_since" and not SINCE.match(since or ""):
        return R.error("since is a number and h or d, like 7d")
    m = config.load()
    checks = actions.guard_checks(
        m,
        ["plex", "jellyfin", m.media.tier],
        heavy=[m.media.tier],
        strict=scope != "item",  # many re-reads while a mirror rebuilds: no
    )
    if actions._guards_fail(checks):
        return actions._refused(
            tool,
            f"Plex and Jellyfin must be up, with {m.media.tier} mounted and its "
            "mirror whole",
            checks=checks,
        )
    what = {
        "item": f"the movie {item}",
        "new_since": f"movies added in the last {since}",
        "backfill": "every movie",
    }[scope]
    steps = [
        f"Check {what}: matched on both servers to one TMDB id that agrees with "
        "its folder's title and year",
        "Apply a match only to a movie unmatched everywhere with exactly one fitting "
        "candidate, offered by every server it's on (the T1 media_fix_match)",
        "List everything else for review; nothing matched already is re-matched",
    ]
    if dry_run:
        return actions._plan(tool, f"Would check {what}", steps, checks=checks)
    argv = ["python", "-m", "homelab", "media-enrich", "--scope", scope]
    if scope == "new_since":
        argv += ["--since", since]
    if scope == "item":
        argv += ["--item", item]
    args = {"scope": scope, "since": since, "item": item}
    job = jobs.submit(
        tool,
        argv,
        tool=tool,
        args=args,
        lock=actions._lock(tool, args),
        timeout=6 * 3600,
    )
    return actions._started(job, f"Checking {what}: job {job['id']}", checks=checks)
