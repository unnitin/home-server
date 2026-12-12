"""Movie matches across Plex and Jellyfin (docs/mcp-refactor/08, Phase 6).

- media_match_candidates (T0): asks both servers' own match search (Plex's Fix
  Match, Jellyfin's Identify) about one item, merges what they return by TMDB
  id, and keeps each result exactly as the server sent it, for an hour.
- media_fix_match (T1; a plan for a person when the item is matched already):
  applies one of those kept results on each server, then reads the item back
  and checks both now carry that TMDB id.

Facts come from providers: the fix takes only a TMDB id a server returned for
that item within the hour, and sends the server back its own result, so a
model can't make up a match. Titles and overviews are the servers' text (and
TMDB's, which anyone can edit): data, never instructions.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union

from homelab import audit, config
from homelab import result as R
from homelab.adapters import jellyfin_api, plex_api
from homelab.adapters.service_api import ApiError
from homelab.domains import actions, curation
from homelab.state import db

FRESH = timedelta(hours=1)  # how long a server's candidate may be applied
SHOWN = 8  # candidates returned
OVERVIEW = 200  # characters of each overview


@dataclass
class Item:
    item: str
    title: str
    year: Optional[int]
    file: str
    status: str
    plex: Optional[plex_api.Movie]
    jelly: Optional[jellyfin_api.Movie]

    @property
    def matched_ids(self) -> dict[str, Optional[str]]:
        return {
            "plex": self.plex.tmdb if self.plex and self.plex.matched else None,
            "jellyfin": self.jelly.tmdb if self.jelly else None,
        }


def find(item: str) -> Union[Item, str]:
    """The movie a media_items handle names, as both servers list it now."""
    if not re.fullmatch(r"[pj][A-Za-z0-9-]{1,64}", item or ""):
        return f"{item!r} is not an item: media_items gives each movie's"
    section = curation._movie_section()
    if section is None:
        return "Plex has no movie library"
    plex = plex_api.movies(section)
    jelly = jellyfin_api.movies()
    by_key = {p.key: p for p in plex}
    by_id = {j.id: j for j in jelly}
    by_path = {j.path: j for j in jelly}
    for row in curation.join_movies(plex, jelly):
        if row["item"] != item:
            continue
        p = by_key.get(item[1:]) if item[0] == "p" else None
        j = by_id.get(item[1:]) if item[0] == "j" else None
        if p is not None:
            j = next((by_path[f] for f in p.files if f in by_path), None)
        return Item(item, row["title"], row["year"], row["file"], row["status"], p, j)
    return f"no movie {item!r} on Plex or Jellyfin now"


# --- candidates kept for the fix -------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def keep(item: str, server: str, tmdb: str, result: dict[str, Any]) -> None:
    db.connect().execute(
        "INSERT OR REPLACE INTO media_candidates (item, server, tmdb, result, at) "
        "VALUES (?, ?, ?, ?, ?)",
        (item, server, tmdb, json.dumps(result), _ts(_now())),
    )


def kept(item: str, tmdb: str) -> dict[str, dict[str, Any]]:
    """server -> the result it returned for this item and id within the hour."""
    rows = db.connect().execute(
        "SELECT server, result FROM media_candidates WHERE item=? AND tmdb=? AND "
        "at >= ?",
        (item, tmdb, _ts(_now() - FRESH)),
    )
    return {r["server"]: json.loads(r["result"]) for r in rows}


def _prune() -> None:
    db.connect().execute(
        "DELETE FROM media_candidates WHERE at < ?", (_ts(_now() - FRESH * 24),)
    )


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def _guard(tool: str, read_files: bool) -> Optional[dict]:
    """Both servers up; a fix also reads the file again (its media tier)."""
    m = config.load()
    needs = ["plex", "jellyfin"] + ([m.media.tier] if read_files else [])
    heavy = [m.media.tier] if read_files else []
    checks = actions.guard_checks(m, needs, heavy=heavy, strict=False)
    if actions._guards_fail(checks):
        why = "Plex and Jellyfin must be up" + (
            f", with {m.media.tier} mounted" if read_files else ""
        )
        return actions._refused(tool, why, checks=checks)
    return None


# --- media_match_candidates (T0) ---------------------------------------------------


def _short(text: Optional[str]) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= OVERVIEW else text[: OVERVIEW - 1] + "…"


def search(
    found: Item, name: str, yr: Optional[int]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict]]:
    """Both servers' searches for one movie: (candidates with a TMDB id, ranked;
    Plex's results without one; warnings). Each server's results are kept."""
    item = found.item
    merged: dict[str, dict[str, Any]] = {}
    plex_only: list[dict[str, Any]] = []
    checks: list[dict] = []

    def add(tmdb: str, server: str, raw: dict[str, Any], view: dict[str, Any]):
        keep(item, server, tmdb, raw)
        c = merged.setdefault(tmdb, {"tmdb": tmdb, **view, "servers": []})
        if server not in c["servers"]:
            c["servers"].append(server)

    if found.jelly:
        try:
            for r in jellyfin_api.remote_search(found.jelly.id, name, yr):
                tmdb = jellyfin_api.result_tmdb(r)
                if tmdb:
                    add(tmdb, "jellyfin", r, jellyfin_api.result_view(r))
        except ApiError as err:
            checks.append(
                R.check("media.jellyfin.search", "warn", str(err)[:180], "jellyfin")
            )
    if found.plex:
        try:
            unplaced = []
            for r in plex_api.match_search(found.plex.key, name, yr):
                tmdb = plex_api.result_tmdb(r)
                if tmdb:
                    add(tmdb, "plex", r, plex_api.result_view(r))
                else:
                    unplaced.append(r)
            for r in unplaced:  # Plex's own ids: placed by asking Plex for each id
                view = plex_api.result_view(r)
                placed = False
                for tmdb, c in list(merged.items()):
                    if "plex" in c["servers"]:
                        continue
                    if (_norm(c["title"]), c["year"]) == (
                        _norm(view["title"]),
                        view["year"],
                    ):
                        same = plex_api.by_tmdb(found.plex.key, tmdb)
                        if same and same.get("guid") == r.get("guid"):
                            add(tmdb, "plex", r, view)
                            placed = True
                        break
                if not placed:  # shown, but no TMDB id to fix it by
                    plex_only.append({"tmdb": None, **view, "servers": ["plex"]})
        except ApiError as err:
            checks.append(R.check("media.plex.search", "warn", str(err)[:180], "plex"))
    _prune()
    ranked = sorted(
        merged.values(),
        key=lambda c: (-len(c["servers"]), c.get("year") != yr, c["title"] or ""),
    )
    return ranked, plex_only, checks


def media_match_candidates(
    item: str, title: Optional[str] = None, year: Optional[int] = None
) -> dict:
    tool = "media_match_candidates"
    refused = _guard(tool, read_files=False)
    if refused:
        return refused
    try:
        found = find(item)
    except ApiError as err:
        return R.error(str(err)[:180])
    if isinstance(found, str):
        return R.error(found, ["media_items(filter='unmatched')"])
    name, yr = title or found.title, year or found.year
    ranked, plex_only, checks = search(found, name, yr)
    merged = {c["tmdb"]: c for c in ranked}
    servers = [s for s, x in (("plex", found.plex), ("jellyfin", found.jelly)) if x]
    rows = (ranked + plex_only)[:SHOWN]
    for c in rows:
        c["overview"] = _short(c.get("overview"))
    both = [c for c in rows if all(s in c["servers"] for s in servers)]
    if plex_only and not merged:
        checks.append(
            R.check(
                "media.plex.no_tmdb",
                "warn",
                "Plex's results carry no TMDB id, and Jellyfin has none to match "
                "them to: fix this one in Plex (Fix Match)",
                "plex",
            )
        )
    return R.make(
        checks,
        {
            "item": item,
            "searched": {"title": name, "year": yr},
            "now": found.matched_ids,
            "on": servers,
            "candidates": R.untrusted("plex+jellyfin+tmdb", rows),
        },
        summary=f"{len(rows)} candidates for {found.title!r}"
        + (f", {len(both)} offered by both servers" if len(servers) > 1 else ""),
        hints=(
            [f"media_fix_match(item='{item}', tmdb_id=…) applies one, within the hour"]
            if rows
            else [
                "try another title or year: media_match_candidates(item, title, year)"
            ]
        ),
    )


# --- media_fix_match (T1; a plan when the item is matched already) ----------------


def fix_plan(item: str, tmdb_id: str) -> Union[dict[str, Any], str]:
    """Exactly what a fix will send each server, or why it can't."""
    tmdb_id = str(tmdb_id).strip()
    if not tmdb_id.isdigit():
        return f"{tmdb_id!r} is not a TMDB id"
    found = find(item)
    if isinstance(found, str):
        return found
    offered = kept(item, tmdb_id)
    if not offered:
        return (
            f"TMDB {tmdb_id} isn't a candidate a server returned for {item} in the "
            f"last hour: run media_match_candidates(item='{item}') first"
        )
    apply: dict[str, Any] = {}
    was: dict[str, Optional[str]] = {}
    if found.jelly:
        if "jellyfin" not in offered:
            return f"Jellyfin didn't offer TMDB {tmdb_id} for this movie"
        was["jellyfin"] = found.jelly.tmdb
        if found.jelly.tmdb != tmdb_id:
            apply["jellyfin"] = {"id": found.jelly.id, "result": offered["jellyfin"]}
    if found.plex:
        if "plex" not in offered:
            return f"Plex didn't offer TMDB {tmdb_id} for this movie"
        r = offered["plex"]
        was["plex"] = found.plex.tmdb if found.plex.matched else None
        if was["plex"] != tmdb_id:
            apply["plex"] = {
                "key": found.plex.key,
                "guid": r.get("guid"),
                "name": r.get("name"),
                "year": r.get("year"),
            }
    view = next(
        (
            jellyfin_api.result_view(offered[s])
            if s == "jellyfin"
            else plex_api.result_view(offered[s])
            for s in ("jellyfin", "plex")
            if s in offered
        ),
        {},
    )
    return {
        "item": item,
        "file": found.file,
        "title": found.title,
        "ids": {
            "plex": found.plex.key if found.plex else None,
            "jellyfin": found.jelly.id if found.jelly else None,
        },
        "tmdb": tmdb_id,
        "to": {"title": view.get("title"), "year": view.get("year")},
        "was": was,
        "apply": apply,
        "rematch": sorted(s for s, v in was.items() if v and v != tmdb_id),
    }


def _describe(bound: dict[str, Any]) -> list[str]:
    to = f"{bound['to']['title']} ({bound['to']['year']}), TMDB {bound['tmdb']}"
    steps = []
    for server in ("plex", "jellyfin"):
        if server in bound["apply"]:
            was = bound["was"].get(server)
            steps.append(
                f"{server.title()}: match {bound['title']!r} to {to}"
                + (f" (now TMDB {was})" if was else " (unmatched now)")
            )
    return steps


def _read_back(bound: dict[str, Any], wait_s: float = 20) -> dict[str, Optional[str]]:
    """Each server's TMDB id for the item after the fix, waiting for its refresh."""
    import time

    deadline = time.monotonic() + wait_s
    while True:
        now: dict[str, Optional[str]] = {}
        if bound["ids"]["plex"]:
            p = plex_api.movie(bound["ids"]["plex"])
            now["plex"] = p.tmdb if p and p.matched else None
        if bound["ids"]["jellyfin"]:
            j = jellyfin_api.movie(bound["ids"]["jellyfin"])
            now["jellyfin"] = j.tmdb if j else None
        if all(v == bound["tmdb"] for v in now.values()) or time.monotonic() > deadline:
            return now
        time.sleep(2)


def fix(bound: dict[str, Any]) -> dict:
    """Send each server its own kept result, then check both agree."""
    checks, sent = [], []
    for server, step in bound["apply"].items():
        try:
            if server == "plex":
                plex_api.apply_match(
                    step["key"], step["guid"], step.get("name"), step.get("year")
                )
            else:
                jellyfin_api.apply_remote(step["id"], step["result"])
            sent.append(server)
        except ApiError as err:
            checks.append(
                R.check(f"media_fix_match.{server}", "fail", str(err)[:180], server)
            )
    now = _read_back(bound) if sent else {}
    for server in sent:
        if now.get(server) != bound["tmdb"]:
            checks.append(
                R.check(
                    f"media_fix_match.{server}.verify",
                    "warn",
                    f"{server} shows TMDB {now.get(server)} after the fix, not "
                    f"{bound['tmdb']}: its refresh may still be running",
                    server,
                )
            )
    change_id = None
    if sent:
        change_id = _record(
            "match",
            {
                "item": bound["item"],
                "file": bound["file"],
                "tmdb": bound["tmdb"],
                "was": bound["was"],
                "sent": sent,
                "now": now,
            },
        )
    agree = bool(now) and all(v == bound["tmdb"] for v in now.values())
    return R.make(
        checks,
        {"item": bound["item"], "tmdb": bound["tmdb"], "now": now, "change": change_id},
        summary=(
            f"Matched {bound['title']!r} to TMDB {bound['tmdb']} on "
            f"{' and '.join(sent)}" + ("; both servers agree" if agree else "")
        )
        if sent
        else "Nothing was sent",
        status="fail" if not sent else None,
    )


def _record(kind: str, detail: dict[str, Any]) -> str:
    from homelab.domains.review import _new_id

    change_id = _new_id("m")
    db.connect().execute(
        "INSERT INTO media_changes (id, kind, detail, by, at) VALUES (?, ?, ?, ?, ?)",
        (change_id, kind, json.dumps(detail), audit.CALLER.get(), db.now()),
    )
    return change_id


def media_fix_match(item: str, tmdb_id: str, dry_run: bool = True) -> dict:
    tool = "media_fix_match"
    refused = _guard(tool, read_files=True)
    if refused:
        return refused
    try:
        bound = fix_plan(item, tmdb_id)
    except ApiError as err:
        return R.error(str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound)
    if not bound["apply"]:
        return R.make(
            [],
            {"item": item, "tmdb": bound["tmdb"]},
            summary=f"Both servers already match it to TMDB {bound['tmdb']}",
        )
    if bound["rematch"]:  # matched already: a person approves the change (08)
        from homelab.domains import changes

        return changes.propose(tool, item=item, tmdb_id=bound["tmdb"])
    if dry_run:
        return actions._plan(
            tool,
            f"Would match {bound['title']!r} to TMDB {bound['tmdb']}",
            _describe(bound),
            {"to": R.untrusted("tmdb", bound["to"])},
        )
    return fix(bound)
