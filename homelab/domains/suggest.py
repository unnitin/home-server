"""New-album suggestions (08, "Beyond albums"): photos in no album, grouped by
time and place into private `Review: New …` albums. "12 days in Goa, 340
photos" becomes `Review: New Goa Dec 2025`; you keep it by renaming it in
Immich, or ignore it.

- trips: days in a row away from home (home is where most of your unsorted
  photos were taken), at least TRIP_MIN photos over two days or more.
- events: one busy day anywhere, at least EVENT_MIN photos within a few hours.

photos_suggest_albums is T1, a dry run unless dry_run=false. Each album it
fills is a change set curation_undo can take back. It only creates private
albums and adds photos to them: nothing is deleted, moved or shared.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from homelab import config
from homelab import result as R
from homelab.adapters import immich_api
from homelab.adapters.service_api import ApiError
from homelab.domains import actions, review
from homelab.domains.curation import IMMICH_KEY, _api_error

KINDS = ("trips", "events")
TRIP_GAP = timedelta(hours=36)  # a longer gap ends a trip
EVENT_GAP = timedelta(hours=3)
TRIP_MIN = 30
EVENT_MIN = 20
MAX_SUGGESTIONS = 5
MAX_PHOTOS = 500
SCAN_LIMIT = 2000
NEW_PREFIX = review.REVIEW_PREFIX + "New "


def _when(a: immich_api.Asset) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(a.taken.replace("Z", "+00:00"))
    except ValueError:
        return None


def _place(a: immich_api.Asset) -> str:
    return a.city or a.country


def clusters(assets: list[immich_api.Asset], kind: str) -> list[list[immich_api.Asset]]:
    """Runs of photos close in time (and, for trips, away from home)."""
    dated = sorted(
        ((w, a) for a in assets if (w := _when(a))), key=lambda pair: pair[0]
    )
    if not dated:
        return []
    if kind == "trips":
        home = Counter(_place(a) for _, a in dated if _place(a)).most_common(1)
        home_place = home[0][0] if home else ""
        dated = [(w, a) for w, a in dated if _place(a) and _place(a) != home_place]
    gap = TRIP_GAP if kind == "trips" else EVENT_GAP
    runs: list[list[tuple[datetime, immich_api.Asset]]] = []
    for w, a in dated:
        if runs and w - runs[-1][-1][0] <= gap:
            runs[-1].append((w, a))
        else:
            runs.append([(w, a)])
    out = []
    for run in runs:
        days = (run[-1][0].date() - run[0][0].date()).days + 1
        if kind == "trips" and (len(run) < TRIP_MIN or days < 2):
            continue
        if kind == "events" and len(run) < EVENT_MIN:
            continue
        out.append([a for _, a in run])
    return sorted(out, key=len, reverse=True)[:MAX_SUGGESTIONS]


def describe(photos: list[immich_api.Asset]) -> dict[str, Any]:
    dates = sorted(w for a in photos if (w := _when(a)))
    place = Counter(_place(a) for a in photos if _place(a)).most_common(1)
    people = Counter(p for a in photos for p in a.people).most_common(3)
    where = place[0][0] if place else "Somewhere"
    start, end = dates[0], dates[-1]
    return {
        "name": f"{NEW_PREFIX}{where} {start.strftime('%b %Y')}",
        "place": where,
        "from": start.date().isoformat(),
        "to": end.date().isoformat(),
        "days": (end.date() - start.date()).days + 1,
        "photos": len(photos),
        "people": [n for n, _ in people],
    }


def photos_suggest_albums(
    since: str = "180d", kind: str = "trips", dry_run: bool = True
) -> dict:
    from homelab.state.history import seconds

    tool = "photos_suggest_albums"
    if kind not in KINDS:
        return R.error(f"kind is one of {', '.join(KINDS)}")
    try:
        window = seconds(since)
    except ValueError as err:
        return R.error(str(err))
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool, "Immich must be up with its library mounted", checks=checks
        )
    after = datetime.now(timezone.utc) - timedelta(seconds=window)
    try:
        assets = immich_api.search(
            immich_api.Filters(
                not_in_album=True,
                taken_after=after.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            ),
            SCAN_LIMIT,
        )
        existing = {a.name for a in immich_api.albums()}
        user = immich_api.me()
    except ApiError as err:
        return _api_error(err, IMMICH_KEY)
    groups = [(describe(g), g) for g in clusters(assets, kind)]
    groups = [(d, g) for d, g in groups if d["name"] not in existing]
    found = [d for d, _ in groups]
    data: dict[str, Any] = {
        "since": since,
        "kind": kind,
        "unsorted_scanned": len(assets),
        "suggestions": R.untrusted("immich", found),
    }
    summary = (
        f"{len(found)} new {kind} among {len(assets)} unsorted photos"
        if found
        else f"No new {kind} among {len(assets)} unsorted photos"
    )
    if dry_run or not found:
        if not found:
            return R.make([], data, summary=summary)
        steps = [
            f"Make the private album {d['name']!r} with its "
            f"{min(d['photos'], MAX_PHOTOS)} photos ({d['from']} to {d['to']})"
            for d in found
        ]
        return actions._plan(tool, "Would suggest: " + summary, steps, data, checks)
    made = []
    try:
        for d, photos in groups:
            album_id = immich_api.create_album(d["name"])
            added: list[str] = []
            for chunk in review._batches([a.id for a in photos[:MAX_PHOTOS]]):
                added += immich_api.add_to_album(album_id, chunk)
            change = review.record_change(
                {"immich_user": user, "album_id": album_id, "album_name": d["name"]},
                added,
            )
            made.append({"album": d["name"], "photos": len(added), "change_id": change})
    except ApiError as err:
        return R.make(
            [R.check(f"{tool}.failed", "fail", str(err)[:180], "immich")],
            {"made": R.untrusted("immich", made)},
            status="fail",
        )
    data["made"] = R.untrusted("immich", made)
    return R.make(
        [],
        data,
        summary=f"Made {len(made)} {review.REVIEW_PREFIX.strip()} New albums",
        hints=[
            "Keep one by renaming it in Immich; curation_undo(change_id=…) takes its "
            "photos out again"
        ],
    )
