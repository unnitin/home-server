"""Photo curation, the review flow (docs/mcp-refactor/08).

A rule finds candidates for one of your albums. They go into a private review
album, `Review: <album>`, which you prune in the Immich app. Once you approve
(review_apply, T2), what's left goes into the real album. The photos you
removed are remembered as "no" for that album and never proposed for it again,
and every addition can be undone.

- curation_rule_test (T0): how a rule does against the album as it is now
- photos_propose (T1, a dry run unless dry_run=false): fill the review album
- review_apply (T2): its plan and execution are in changes.py, built on
  review_plan() and apply() here
- curation_changes (T0) and curation_undo (T1)

Only ids, dates, city and country, people's names and album names come back:
never GPS coordinates, never an image. Names are Immich's text, so untrusted.
Nothing here deletes or trashes a photo, deletes an album or shares one.
"""

from __future__ import annotations

import json
import re
import secrets as _secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union

from homelab import audit, config
from homelab import result as R
from homelab.adapters import immich_api
from homelab.adapters.service_api import ApiError
from homelab.domains import actions
from homelab.domains.curation import IMMICH_KEY, _api_error, _find_album
from homelab.state import db

REVIEW_PREFIX = "Review: "
MAX_PROPOSE = 500  # candidates one photos_propose puts in a review album
BATCH = 500  # ids per album write
SEARCH_LIMIT = 2000
SAMPLES = 10
RECENT_DAYS = 30
SOURCES = ("unsorted", "recent", "all")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


# --- rules ---------------------------------------------------------------------------


@dataclass
class Rule:
    people: list[str] = field(default_factory=list)  # all of them in the photo
    places: list[str] = field(default_factory=list)  # any: a city or a country
    taken_from: str = ""  # YYYY-MM-DD
    taken_to: str = ""
    queries: list[str] = field(default_factory=list)  # smart-search phrases
    top: int = 200  # results per phrase

    def describe(self) -> str:
        parts = []
        if self.people:
            parts.append("with " + " and ".join(self.people))
        if self.places:
            parts.append("in " + " or ".join(self.places))
        if self.taken_from or self.taken_to:
            parts.append(f"taken {self.taken_from or '…'} to {self.taken_to or '…'}")
        return ", ".join(parts) or "any photo"


def make_rule(
    people: Optional[list[str]] = None,
    places: Optional[list[str]] = None,
    taken_from: Optional[str] = None,
    taken_to: Optional[str] = None,
    queries: Optional[list[str]] = None,
    top: int = 200,
) -> Union[Rule, str]:
    """A rule from a tool's arguments, or why it isn't one."""
    rule = Rule(
        people=[p.strip() for p in people or [] if p and p.strip()],
        places=[p.strip() for p in places or [] if p and p.strip()],
        taken_from=(taken_from or "").strip(),
        taken_to=(taken_to or "").strip(),
        queries=[q.strip() for q in queries or [] if q and q.strip()],
        top=top,
    )
    for name, value in (("taken_from", rule.taken_from), ("taken_to", rule.taken_to)):
        if value and not DATE.match(value):
            return f"{name} is a date, YYYY-MM-DD, not {value!r}"
    if rule.taken_from and rule.taken_to and rule.taken_from > rule.taken_to:
        return "taken_from is after taken_to"
    if not 1 <= rule.top <= 1000:
        return "top is 1 to 1000"
    if len(rule.people) > 10 or len(rule.places) > 10 or len(rule.queries) > 5:
        return "at most 10 people, 10 places and 5 phrases"
    if any(len(x) > 100 for x in rule.people + rule.places + rule.queries):
        return "a name, place or phrase is at most 100 characters"
    if not (rule.people or rule.places or rule.taken_from or rule.taken_to) and not (
        rule.queries
    ):
        return "a rule needs people, places, dates or search phrases"
    return rule


def _filters(rule: Rule, person_ids: tuple[str, ...], **extra: Any):
    after = f"{rule.taken_from}T00:00:00.000Z" if rule.taken_from else ""
    before = f"{rule.taken_to}T23:59:59.999Z" if rule.taken_to else ""
    base = dict(person_ids=person_ids, taken_after=after, taken_before=before)
    base.update(extra)
    if not rule.places:
        return [immich_api.Filters(**base)]
    return [
        immich_api.Filters(place=p, place_is_country=country, **base)
        for p in rule.places
        for country in (False, True)  # "Goa" is a city, "India" a country
    ]


def evaluate(
    rule: Rule, **extra: Any
) -> tuple[dict[str, immich_api.Asset], dict[str, str], list[dict]]:
    """What the rule finds in the library: the assets by id, why each was
    picked, and per phrase the ids in rank order. Raises ValueError for a
    person Immich doesn't know."""
    known = immich_api.people()
    missing = [p for p in rule.people if p.lower() not in known]
    if missing:
        raise ValueError(f"Immich has no named person {', '.join(missing)}")
    ids = tuple(known[p.lower()] for p in rule.people)
    found: dict[str, immich_api.Asset] = {}
    why: dict[str, str] = {}
    ranked: list[dict] = []
    for f in _filters(rule, ids, **extra):
        if rule.queries:
            for q in rule.queries:
                hits = immich_api.smart(q, f, limit=rule.top)
                ranked.append({"query": q, "ids": [a.id for a in hits]})
                for rank, a in enumerate(hits, 1):
                    found.setdefault(a.id, a)
                    why.setdefault(a.id, f'"{q}" #{rank}; {rule.describe()}')
        else:
            for a in immich_api.search(f, SEARCH_LIMIT):
                found.setdefault(a.id, a)
                why.setdefault(a.id, rule.describe())
    return found, why, ranked


def _row(a: immich_api.Asset) -> dict[str, Any]:
    """A photo as tools show it: never GPS coordinates."""
    return {
        "id": a.id,
        "taken": a.taken[:10],
        "place": ", ".join(x for x in (a.city, a.country) if x),
        "people": list(a.people),
    }


def _phrase_stats(ranked: list[dict], album: set[str]) -> list[dict]:
    """Per phrase: how many of its results are already in the album, and the
    rank of the last one. A phrase whose album photos stop early is a good one,
    and `top` belongs near that rank (08)."""
    merged: dict[str, dict] = {}
    for r in ranked:
        hits = [i for i, x in enumerate(r["ids"], 1) if x in album]
        m = merged.setdefault(r["query"], {"query": r["query"], "results": 0})
        m["results"] = max(m["results"], len(r["ids"]))
        m["album_hits"] = max(m.get("album_hits", 0), len(hits))
        m["last_album_rank"] = max(m.get("last_album_rank", 0), max(hits or [0]))
    return list(merged.values())


# --- state ---------------------------------------------------------------------------


def _new_id(prefix: str) -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"{prefix}-{now}-{_secrets.token_hex(2)}"


def rejected(user: str, album_id: str) -> set[str]:
    rows = db.connect().execute(
        "SELECT asset_id FROM curation_feedback WHERE immich_user = ? AND "
        "album_id = ? AND verdict = 'no'",
        (user, album_id),
    )
    return {r[0] for r in rows}


def open_review(user: str, album_id: str) -> Optional[dict]:
    return _last_review(user, album_id, "AND state = 'open'")


def _last_review(user: str, album_id: str, where: str = "") -> Optional[dict]:
    row = (
        db.connect()
        .execute(
            "SELECT * FROM curation_reviews WHERE immich_user = ? AND album_id = ? "
            f"{where} ORDER BY created_at DESC LIMIT 1",
            (user, album_id),
        )
        .fetchone()
    )
    return dict(row) if row else None


def get_review(review_id: str) -> Optional[dict]:
    row = (
        db.connect()
        .execute("SELECT * FROM curation_reviews WHERE id = ?", (review_id,))
        .fetchone()
    )
    return dict(row) if row else None


def candidates(review_id: str) -> set[str]:
    rows = db.connect().execute(
        "SELECT asset_id FROM curation_candidates WHERE review_id = ?", (review_id,)
    )
    return {r[0] for r in rows}


def _batches(ids: list[str]):
    for i in range(0, len(ids), BATCH):
        yield ids[i : i + BATCH]


# --- curation_rule_test (T0) ----------------------------------------------------------


def curation_rule_test(
    album: str,
    people: Optional[list[str]] = None,
    places: Optional[list[str]] = None,
    taken_from: Optional[str] = None,
    taken_to: Optional[str] = None,
    queries: Optional[list[str]] = None,
    top: int = 200,
) -> dict:
    rule = make_rule(people, places, taken_from, taken_to, queries, top)
    if isinstance(rule, str):
        return R.error(rule)
    try:
        found_album = _find_album(album)
        if found_album is None:
            return R.error(f"no album {album!r}", ["photos_albums()"])
        _, assets = immich_api.album_assets(found_album.id)
        user = immich_api.me()
        found, _, ranked = evaluate(rule)
    except ValueError as err:
        return R.error(str(err), ["photos_album_profile shows the album's people"])
    except ApiError as err:
        return _api_error(err, IMMICH_KEY)
    in_album = {a.id for a in assets}
    no = rejected(user, found_album.id)
    hits = in_album & set(found)
    new = [a for i, a in found.items() if i not in in_album and i not in no]
    pct = round(100 * len(hits) / len(in_album)) if in_album else 0
    text: dict[str, Any] = {
        "album": found_album.name,
        "rule": asdict(rule),
        "samples": [_row(a) for a in new[:SAMPLES]],
    }
    if ranked:
        text["phrases"] = _phrase_stats(ranked, in_album)
    data = {
        "album_photos": len(in_album),
        "album_photos_found": len(hits),
        "found_pct": pct,
        "would_add": len(new),
        "left_out_as_no": len(no & set(found)),
        "found": R.untrusted("immich", text),
    }
    return R.make(
        [],
        data,
        summary=f"The rule finds {len(hits)} of {found_album.name}'s "
        f"{len(in_album)} photos ({pct}%) and {len(new)} new ones",
        hints=[
            "photos_propose(album=…, same rule) puts the new ones in a review album"
        ],
    )


# --- photos_propose (T1) --------------------------------------------------------------


def photos_propose(
    album: str,
    people: Optional[list[str]] = None,
    places: Optional[list[str]] = None,
    taken_from: Optional[str] = None,
    taken_to: Optional[str] = None,
    queries: Optional[list[str]] = None,
    top: int = 200,
    source: str = "unsorted",
    dry_run: bool = True,
) -> dict:
    tool = "photos_propose"
    if source not in SOURCES:
        return R.error(f"source is one of {', '.join(SOURCES)}")
    rule = make_rule(people, places, taken_from, taken_to, queries, top)
    if isinstance(rule, str):
        return R.error(rule)
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool, "Immich must be up with its library mounted", checks=checks
        )
    extra: dict[str, Any] = {}
    if source == "unsorted":
        extra["not_in_album"] = True
    elif source == "recent":
        since = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
        extra["uploaded_after"] = since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        target = _find_album(album)
        if target is None:
            return R.error(f"no album {album!r}", ["photos_albums()"])
        if target.name.startswith(REVIEW_PREFIX):
            return R.error("that's a review album: name the album it's for")
        _, assets = immich_api.album_assets(target.id)
        user = immich_api.me()
        found, why, _ = evaluate(rule, **extra)
        review = open_review(user, target.id)
        existing = {a.id: a for a in immich_api.albums()}
    except ValueError as err:
        return R.error(str(err))
    except ApiError as err:
        return _api_error(err, IMMICH_KEY)
    in_album = {a.id for a in assets}
    skip = in_album | rejected(user, target.id)
    if review:
        skip |= candidates(review["id"])
    picked = [a for i, a in found.items() if i not in skip][:MAX_PROPOSE]
    review_name = REVIEW_PREFIX + target.name
    # The review album curation made for this album before (emptied by
    # review_apply) is used again; one it didn't make is never touched
    made = review or _last_review(user, target.id)
    review_album = existing.get(made["review_album_id"]) if made else None
    clash = next(
        (
            a
            for a in existing.values()
            if a.name == review_name
            and (review_album is None or a.id != review_album.id)
        ),
        None,
    )
    if clash is not None:
        return actions._refused(
            tool,
            f"an album named {review_name!r} exists that curation didn't make: "
            "rename it, or pick it as the target",
        )
    if review_album is not None and (review_album.shared or not review_album.owned):
        return actions._refused(
            tool, f"{review_name!r} is shared now: a review album stays private"
        )
    samples = [{**_row(a), "why": why[a.id]} for a in picked[:SAMPLES]]
    data: dict[str, Any] = {
        "source": source,
        "candidates": len(picked),
        "capped": len(picked) == MAX_PROPOSE,
        "album_shared": target.shared,
        "found": R.untrusted(
            "immich",
            {
                "album": target.name,
                "review_album": review_name,
                "rule": asdict(rule),
                "samples": samples,
            },
        ),
    }
    if dry_run:
        steps = [
            f"Put {len(picked)} photos the rule finds ({rule.describe()}) into the "
            f"private album {review_name!r}"
            + (" (made now)" if review_album is None else ""),
            "Nothing is added to the real album until review_apply is approved",
        ]
        return actions._plan(
            tool,
            f"Would propose {len(picked)} photos for {target.name}",
            steps,
            data,
            checks=checks,
        )
    if not picked:
        return R.make(
            [],
            data,
            summary=f"No new photos for {target.name}: the rule finds nothing that "
            "isn't in it, already proposed or removed before",
        )
    try:
        review_album_id = review_album.id if review_album else ""
        if not review_album_id:
            review_album_id = immich_api.create_album(review_name)
        added: list[str] = []
        for chunk in _batches([a.id for a in picked]):
            added += immich_api.add_to_album(review_album_id, chunk)
    except ApiError as err:
        return R.make(
            [R.check(f"{tool}.failed", "fail", str(err)[:180], "immich")],
            status="fail",
        )
    conn = db.connect()
    review_id = review["id"] if review else _new_id("r")
    if not review:
        conn.execute(
            "INSERT INTO curation_reviews (id, immich_user, album_id, album_name, "
            "review_album_id, rule, state, created_at) VALUES (?, ?, ?, ?, ?, ?, "
            "'open', ?)",
            (
                review_id,
                user,
                target.id,
                target.name,
                review_album_id,
                json.dumps(asdict(rule)),
                db.now(),
            ),
        )
    conn.executemany(
        "INSERT OR IGNORE INTO curation_candidates (review_id, asset_id, reason) "
        "VALUES (?, ?, ?)",
        [(review_id, i, why.get(i, "")[:200]) for i in added],
    )
    data.update(review_id=review_id, added=len(added))
    return R.make(
        [],
        data,
        summary=f"Put {len(added)} photos into {review_name!r} (review {review_id})",
        hints=[
            f"Remove what doesn't belong in the Immich app, then "
            f"review_apply(review_id='{review_id}')"
        ],
    )


# --- review_apply (T2): what it would do, and doing it --------------------------------


def review_plan(review_id: str) -> Union[dict, str]:
    """Everything review_apply binds: the review album as it is now, what goes
    into the real album, what's remembered as "no". Or why it can't."""
    review = get_review(review_id)
    if review is None:
        return f"no review {review_id!r}"
    if review["state"] != "open":
        return f"review {review_id} is {review['state']}"
    albums = {a.id: a for a in immich_api.albums()}
    target = albums.get(review["album_id"])
    if target is None:
        return f"the album {review['album_name']!r} is gone"
    if review["review_album_id"] not in albums:
        return f"the review album {REVIEW_PREFIX + review['album_name']!r} is gone"
    _, kept = immich_api.album_assets(review["review_album_id"])
    _, current = immich_api.album_assets(review["album_id"])
    kept_ids = {a.id for a in kept}
    in_album = {a.id for a in current}
    return {
        "review_id": review_id,
        "immich_user": review["immich_user"],
        "album_id": review["album_id"],
        "album_name": target.name,
        "album_shared": target.shared,
        "review_album_id": review["review_album_id"],
        "review": sorted(kept_ids),
        "add": sorted(kept_ids - in_album),
        "no": sorted(candidates(review_id) - kept_ids),
    }


def apply(bound: dict[str, Any]) -> dict:
    """Do exactly what review_apply's plan bound."""
    added: list[str] = []
    try:
        for chunk in _batches(bound["add"]):
            added += immich_api.add_to_album(bound["album_id"], chunk)
        for chunk in _batches(bound["review"]):
            immich_api.remove_from_album(bound["review_album_id"], chunk)
    except ApiError as err:
        summary = f"review_apply stopped: {err}"[:180]
        if added:
            summary += f" ({len(added)} added; curation_changes lists them)"
            record_change(bound, added)
        return R.make(
            [R.check("review_apply.failed", "fail", summary, "immich")], status="fail"
        )
    change_id = record_change(bound, added)
    conn = db.connect()
    now = db.now()
    conn.executemany(
        "INSERT OR REPLACE INTO curation_feedback (immich_user, album_id, asset_id, "
        "verdict, review_id, at) VALUES (?, ?, ?, 'no', ?, ?)",
        [
            (bound["immich_user"], bound["album_id"], i, bound["review_id"], now)
            for i in bound["no"]
        ],
    )
    conn.execute(
        "UPDATE curation_reviews SET state = 'applied', applied_at = ?, "
        "change_id = ? WHERE id = ?",
        (now, change_id, bound["review_id"]),
    )
    return R.make(
        [],
        {
            "album": R.untrusted("immich", bound["album_name"]),
            "added": len(added),
            "remembered_no": len(bound["no"]),
            "change_id": change_id,
        },
        summary=f"Added {len(added)} photos to the album; {len(bound['no'])} "
        f"remembered as not for it; the review album is empty (change {change_id})",
        hints=[f"curation_undo(change_id='{change_id}') takes them out again"],
    )


def record_change(
    bound: dict[str, Any], added: list[str], by: Optional[str] = None
) -> str:
    """A change set: the photos added to one album, for curation_undo."""
    change_id = _new_id("c")
    db.connect().execute(
        "INSERT INTO curation_changes (id, immich_user, kind, album_id, album_name, "
        "assets, by, at) VALUES (?, ?, 'album_add', ?, ?, ?, ?, ?)",
        (
            change_id,
            bound["immich_user"],
            bound["album_id"],
            bound["album_name"],
            json.dumps(added),
            by or audit.CALLER.get(),
            db.now(),
        ),
    )
    return change_id


# --- curation_changes (T0) and curation_undo (T1) -------------------------------------


def curation_changes(limit: int = 20) -> dict:
    rows = (
        db.connect()
        .execute(
            "SELECT * FROM curation_changes ORDER BY at DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        )
        .fetchall()
    )
    changes = [
        {
            "change_id": r["id"],
            "kind": r["kind"],
            "album": r["album_name"],
            "photos": len(json.loads(r["assets"])),
            "by": r["by"],
            "at": r["at"],
            "undone": r["undone_at"],
        }
        for r in rows
    ]
    return R.make(
        [],
        {"changes": R.untrusted("immich", changes)},  # album names: Immich's text
        summary=f"{len(changes)} curation changes"
        if changes
        else "no curation changes yet",
    )


def curation_undo(change_id: str, dry_run: bool = True) -> dict:
    tool = "curation_undo"
    row = (
        db.connect()
        .execute("SELECT * FROM curation_changes WHERE id = ?", (change_id,))
        .fetchone()
    )
    if row is None:
        return R.error(f"no change {change_id!r}", ["curation_changes()"])
    if row["undone_at"]:
        return actions._refused(tool, f"{change_id} was undone at {row['undone_at']}")
    ids = json.loads(row["assets"])
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool, "Immich must be up with its library mounted", checks=checks
        )
    what = f"{len(ids)} photos out of {row['album_name']!r}"
    if dry_run:
        return actions._plan(
            tool,
            f"Would take {what}",
            [f"Take {what}: the photos stay in your library"],
            {"change_id": change_id, "photos": len(ids)},
            checks=checks,
        )
    try:
        removed = 0
        for chunk in _batches(ids):
            removed += immich_api.remove_from_album(row["album_id"], chunk)
    except ApiError as err:
        return R.make(
            [R.check(f"{tool}.failed", "fail", str(err)[:180], "immich")],
            status="fail",
        )
    db.connect().execute(
        "UPDATE curation_changes SET undone_at = ?, undone_by = ? WHERE id = ?",
        (db.now(), audit.CALLER.get(), change_id),
    )
    return R.make(
        [],
        {"change_id": change_id, "removed": removed},
        summary=f"Took {removed} photos out of the album (change {change_id} undone)",
    )
