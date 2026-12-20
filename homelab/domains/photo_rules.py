"""Saved photo rules, direct album adds and the nightly engine (08).

- curation_rules (T0): the saved rule per album, for the key's Immich user.
- curation_rule_save (T2): a plan to save, change or remove one (changes.py,
  on save_plan() and save() here). Every version is kept in state.db.
- photos_album_add (T1): adds a few photos straight to a private album; for a
  shared album, or more than DIRECT_ADD_MAX photos, it makes a plan instead
  (the catalog's "escalates to T2").
- run_nightly (`homelab curate run`, io.homelab.curate): every saved rule runs
  on what's been added lately. With auto_apply on and the album private, what
  it finds goes straight in, at most NIGHTLY_MAX a night per album; otherwise
  into the album's review album for you to look at. No model is involved.

Everything added straight to an album is a change set curation_undo can take
back. Nothing here deletes or trashes a photo, deletes an album or shares one.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Union

from homelab import audit, config
from homelab import result as R
from homelab.adapters import immich_api
from homelab.adapters.service_api import ApiError, SecretMissing
from homelab.domains import actions, review
from homelab.domains.curation import IMMICH_KEY, _api_error, _find_album
from homelab.state import db

DIRECT_ADD_MAX = 20  # photos one photos_album_add adds without a plan
NIGHTLY_MAX = 200  # photos auto_apply adds to one album in one night
WINDOW_DAYS = 30  # the engine looks at what was added to Immich since then
ENGINE = "curate"  # who the nightly engine's changes are by


# --- saved rules ----------------------------------------------------------------------


def active_rules(user: str) -> list[dict[str, Any]]:
    rows = db.connect().execute(
        "SELECT * FROM curation_rules WHERE immich_user = ? AND active = 1 AND "
        "rule IS NOT NULL ORDER BY album_name",
        (user,),
    )
    return [{**dict(r), "rule": json.loads(r["rule"])} for r in rows]


def active_rule(user: str, album_id: str) -> Optional[dict[str, Any]]:
    return next((r for r in active_rules(user) if r["album_id"] == album_id), None)


def curation_rules() -> dict:
    try:
        user = immich_api.me()
    except ApiError as err:
        return _api_error(err, IMMICH_KEY)
    rules = [
        {
            "album": r["album_name"],
            "rule": r["rule"],
            "auto_apply": bool(r["auto_apply"]),
            "saved_at": r["saved_at"],
            "saved_by": r["saved_by"],
        }
        for r in active_rules(user)
    ]
    return R.make(
        [],
        {"rules": R.untrusted("homelab.curation", rules)},
        summary=f"{len(rules)} saved photo rules" if rules else "no saved photo rules",
        hints=[] if rules else ["curation_rule_test, then curation_rule_save"],
    )


def save_plan(
    album: str,
    rule: Optional[review.Rule],
    auto_apply: bool,
    remove: bool,
) -> Union[dict[str, Any], str]:
    """What curation_rule_save binds, or why it can't."""
    target = _find_album(album)
    if target is None:
        return f"no album {album!r}"
    if target.name.startswith(review.REVIEW_PREFIX):
        return "that's a review album: name the album the rule is for"
    if auto_apply and target.shared:
        return (
            f"{target.name!r} is shared: auto_apply is for private albums only, so "
            "its photos would collect in its review album instead (auto_apply=false)"
        )
    user = immich_api.me()
    current = active_rule(user, target.id)
    if remove and current is None:
        return f"{target.name!r} has no saved rule"
    return {
        "immich_user": user,
        "album_id": target.id,
        "album_name": target.name,
        "album_shared": target.shared,
        "rule": None if remove else asdict(rule),  # type: ignore[arg-type]
        "auto_apply": bool(auto_apply) and not remove,
        "replaces": current["rule"] if current else None,
    }


def save(bound: dict[str, Any]) -> dict:
    conn = db.connect()
    conn.execute(
        "UPDATE curation_rules SET active = 0 WHERE immich_user = ? AND album_id = ?",
        (bound["immich_user"], bound["album_id"]),
    )
    conn.execute(
        "INSERT INTO curation_rules (immich_user, album_id, album_name, rule, "
        "auto_apply, active, saved_by, saved_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?)",
        (
            bound["immich_user"],
            bound["album_id"],
            bound["album_name"],
            json.dumps(bound["rule"]) if bound["rule"] else None,
            int(bound["auto_apply"]),
            audit.CALLER.get(),
            db.now(),
        ),
    )
    what = "removed" if bound["rule"] is None else "saved"
    return R.make(
        [],
        {"album": R.untrusted("immich", bound["album_name"]), "rule": what},
        summary=f"The rule for the album is {what}"
        + (" (auto_apply on)" if bound["auto_apply"] else ""),
    )


# --- photos_album_add (T1, a plan for a shared album or many photos) ------------------


def _ids(asset_ids: Optional[list[str]]) -> Union[list[str], str]:
    ids = sorted({str(i).strip() for i in asset_ids or [] if str(i).strip()})
    if not ids:
        return "asset_ids: at least one photo"
    if len(ids) > NIGHTLY_MAX:
        return f"at most {NIGHTLY_MAX} photos at a time"
    return ids


def add_plan(album: str, asset_ids: list[str]) -> Union[dict[str, Any], str]:
    """What an album add binds: the photos not in it yet, or why it can't."""
    ids = _ids(asset_ids)
    if isinstance(ids, str):
        return ids
    target = _find_album(album)
    if target is None:
        return f"no album {album!r}"
    if target.name.startswith(review.REVIEW_PREFIX):
        return "that's a review album: photos_propose fills it"
    _, current = immich_api.album_assets(target.id)
    have = {a.id for a in current}
    return {
        "immich_user": immich_api.me(),
        "album_id": target.id,
        "album_name": target.name,
        "album_shared": target.shared,
        "add": [i for i in ids if i not in have],
    }


def add(bound: dict[str, Any]) -> dict:
    """Add exactly the bound photos, as one change set undo can take back."""
    try:
        added = immich_api.add_to_album(bound["album_id"], bound["add"])
    except ApiError as err:
        return R.make(
            [R.check("photos_album_add.failed", "fail", str(err)[:180], "immich")],
            status="fail",
        )
    change_id = review.record_change(bound, added) if added else None
    return R.make(
        [],
        {"added": len(added), "change_id": change_id},
        summary=f"Added {len(added)} photos to the album"
        + (f" (change {change_id})" if change_id else ""),
        hints=[f"curation_undo(change_id='{change_id}') takes them out again"]
        if change_id
        else [],
    )


def photos_album_add(
    album: str, asset_ids: Optional[list[str]] = None, dry_run: bool = True
) -> dict:
    tool = "photos_album_add"
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        return actions._refused(
            tool, "Immich must be up with its library mounted", checks=checks
        )
    try:
        bound = add_plan(album, asset_ids or [])
    except ApiError as err:
        return _api_error(err, IMMICH_KEY)
    if isinstance(bound, str):
        return R.error(bound, ["photos_albums()"])
    if bound["album_shared"] or len(bound["add"]) > DIRECT_ADD_MAX:
        from homelab.domains import changes  # a plan a person approves (05)

        return changes.propose("photos_album_add", album=album, asset_ids=asset_ids)
    if not bound["add"]:
        return R.make([], {"added": 0}, summary="Those photos are in the album already")
    if dry_run:
        return actions._plan(
            tool,
            f"Would add {len(bound['add'])} photos to the album",
            [f"Add {len(bound['add'])} photos to {bound['album_name']!r} (undoable)"],
            {"album": R.untrusted("immich", bound["album_name"])},
            checks=checks,
        )
    return add(bound)


# --- the nightly engine ---------------------------------------------------------------


Say = Callable[[str], None]


def _say(line: str) -> None:
    print(f"[INFO]  {datetime.now().strftime('%H:%M:%S')} {line}", flush=True)


def _record_run(user: str, album_id: str, added: int, proposed: int, note: str):
    db.connect().execute(
        "INSERT INTO curation_runs (immich_user, album_id, at, added, proposed, note) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (user, album_id, db.now(), added, proposed, note[:200]),
    )


def _auto_apply(user: str, target: immich_api.Album, rule: review.Rule) -> int:
    since = datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)
    found, _, _ = review.evaluate(
        rule, uploaded_after=since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    )
    _, current = immich_api.album_assets(target.id)
    skip = {a.id for a in current} | review.rejected(user, target.id)
    picked = [i for i in found if i not in skip][:NIGHTLY_MAX]
    if not picked:
        return 0
    added: list[str] = []
    for chunk in review._batches(picked):
        added += immich_api.add_to_album(target.id, chunk)
    if added:
        bound = {"immich_user": user, "album_id": target.id, "album_name": target.name}
        review.record_change(bound, added, by=ENGINE)
    return len(added)


def run_nightly(say: Say = _say) -> dict[str, Any]:
    """Every saved rule, once, on the photos added lately. Returns per album
    what happened. Never raises for a missing key or a stopped Immich."""
    m = config.load()
    checks = actions.guard_checks(m, ["immich", m.photos.tier])
    if actions._guards_fail(checks):
        say("Immich isn't up with its library mounted: nothing done")
        return {"outcome": "skipped", "why": "Immich or its tier"}
    try:
        user = immich_api.me()
        albums = {a.id: a for a in immich_api.albums()}
    except SecretMissing:
        say(f"No Immich API key ({IMMICH_KEY}): nothing done")
        return {"outcome": "no key"}
    except ApiError as err:
        say(f"Immich didn't answer ({err}): nothing done")
        return {"outcome": "unknown", "why": str(err)[:160]}
    token = audit.CALLER.set(ENGINE)
    results = []
    try:
        for saved in active_rules(user):
            target = albums.get(saved["album_id"])
            name = saved["album_name"]
            if target is None:
                say(f"{name!r} is gone: its rule is skipped")
                results.append({"album": name, "outcome": "album gone"})
                continue
            rule = review.Rule(**saved["rule"])
            try:
                if saved["auto_apply"] and not target.shared:
                    n = _auto_apply(user, target, rule)
                    _record_run(user, target.id, n, 0, "auto_apply")
                    say(f"{target.name!r}: added {n} photos (auto_apply)")
                    results.append({"album": target.name, "added": n})
                    continue
                res = review.photos_propose(
                    album=target.id, **asdict(rule), source="recent", dry_run=False
                )
                n = int((res.get("data") or {}).get("added") or 0)
                note = res.get("summary", "")
                _record_run(user, target.id, 0, n, note)
                say(f"{target.name!r}: {note}")
                results.append({"album": target.name, "proposed": n})
            except (ApiError, ValueError) as err:
                _record_run(user, target.id, 0, 0, f"failed: {err}")
                say(f"{target.name!r}: failed ({err})")
                results.append({"album": target.name, "outcome": f"failed: {err}"})
    finally:
        audit.CALLER.reset(token)
    if not results:
        say("No saved photo rules: nothing to do")
    return {"outcome": "done", "albums": results}
