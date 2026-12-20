"""Movie labels and collections on Plex and Jellyfin (docs/mcp-refactor/08).

- media_label (T1): adds a label (Plex label, Jellyfin tag) or a collection to
  movies on both servers. More than 20 movies, or an access label, becomes a
  plan a person approves.
- media_unlabel: takes one off again. A plan, except for an access label:
  removing access is the safe direction (08), so that's T1.

Access labels (the manifest's media.access_labels, such as Toddler) gate what a
child's profile can see. The server checks their rules itself before anything
is proposed: an item that isn't rated as the rules allow, is unrated, or has an
excluded genre is refused outright, so no approval can let it through. Plex
and Jellyfin must both agree it qualifies. Labels are a label kind only; a
collection can't carry an access label's name.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Union

from homelab import config
from homelab import result as R
from homelab.adapters import jellyfin_api, plex_api
from homelab.adapters.service_api import ApiError
from homelab.domains import actions, movies

DIRECT_MAX = 20  # more movies than this in one call becomes a plan
MAX_ITEMS = 200
LABEL = re.compile(r"^[^\x00-\x1f,]{1,64}$")  # Plex removes by a comma list


def access_rules(label: str) -> tuple[Optional[str], Optional[config.AccessLabel]]:
    """(its configured spelling, its rules) when `label` is an access label."""
    for name, rules in config.load().media.access_labels.items():
        if name.lower() == label.strip().lower():
            return name, rules
    return None, None


def _why_not(rules: config.AccessLabel, rating: Optional[str], genres) -> str:
    if not rating:
        return "unrated"
    if rating not in rules.movie_ratings:
        return f"rated {rating}"
    bad = sorted({g for g in genres if g in rules.excluded_genres})
    return f"genre {', '.join(bad)}" if bad else ""


def label_plan(
    items: list[str], label: str, kind: str, adding: bool
) -> Union[dict[str, Any], str]:
    """Exactly which movies change on which server, or why it can't."""
    if kind not in ("label", "collection"):
        return f"kind is label or collection, not {kind!r}"
    label = (label or "").strip()
    if not LABEL.match(label):
        return "a label is 1 to 64 characters, with no commas"
    access_name, rules = access_rules(label)
    if access_name:
        label = access_name
        if kind != "label":
            return f"{label} is an access label: it's a label, never a collection"
    wanted = list(dict.fromkeys(items or []))
    if not wanted:
        return "no items: media_items gives each movie's"
    if len(wanted) > MAX_ITEMS:
        return f"at most {MAX_ITEMS} movies at a time"
    rows, refused = [], []
    for item in wanted:
        found = movies.find(item)
        if isinstance(found, str):
            return found
        row: dict[str, Any] = {"item": item, "title": found.title, "year": found.year}
        p = plex_api.details(found.plex.key) if found.plex else None
        j = jellyfin_api.details(found.jelly.id) if found.jelly else None
        if p is not None:
            have = p.labels if kind == "label" else p.collections
            row["plex"] = {"key": found.plex.key, "has": list(have)}
        if j is not None:
            row["jellyfin"] = {"id": found.jelly.id, "tags": list(j.tags)}
            if kind == "collection":
                row["jellyfin"]["has"] = None  # membership is read when applying
            else:
                row["jellyfin"]["has"] = list(j.tags)
        if rules is not None and adding:
            why = [
                f"{server}: {reason}"
                for server, d in (("Plex", p), ("Jellyfin", j))
                if d is not None
                for reason in [_why_not(rules, d.rating, d.genres)]
                if reason
            ]
            if why:
                refused.append(f"{found.title} ({'; '.join(why)})")
                continue
            d = p or j
            row["review"] = {
                "rating": d.rating,
                "genres": list(d.genres),
                "minutes": d.minutes,
                "summary": movies._short(d.summary),
            }
        rows.append(row)
    if refused:
        return (
            f"{label} is an access label, and these don't meet its rules (rated "
            f"{'/'.join(rules.movie_ratings)}, never "
            f"{', '.join(rules.excluded_genres) or 'any excluded genre'}): "
            + "; ".join(refused[:10])
        )

    def needs(server: dict[str, Any]) -> bool:
        has = server.get("has")
        if has is None:  # a Jellyfin collection: decided when applying
            return True
        return (label in has) == (not adding)

    for row in rows:
        row["change"] = [s for s in ("plex", "jellyfin") if s in row and needs(row[s])]
    return {
        "label": label,
        "kind": kind,
        "adding": adding,
        "access": access_name is not None,
        "items": [r for r in rows if r["change"]],
    }


def _describe(bound: dict[str, Any]) -> list[str]:
    verb = "Add" if bound["adding"] else "Remove"
    what = "label" if bound["kind"] == "label" else "collection"
    prep = "to" if bound["adding"] else "from"
    steps = []
    for r in bound["items"][:20]:
        line = (
            f"{verb} the {what} {bound['label']!r} {prep} {r['title']} ({r['year']}) "
            f"on {' and '.join(s.title() for s in r['change'])}"
        )
        if r.get("review"):
            v = r["review"]
            line += (
                f": rated {v['rating']}, {', '.join(v['genres']) or 'no genres'}, "
                f"{v['minutes'] or '?'} min. {v['summary']}"
            )
        steps.append(line)
    if len(bound["items"]) > 20:
        steps.append(f"… and {len(bound['items']) - 20} more")
    return steps


def apply(bound: dict[str, Any]) -> dict:
    """Make exactly the bound changes, then record them for media_unlabel."""
    label, kind, adding = bound["label"], bound["kind"], bound["adding"]
    checks, done = [], []
    jelly_ids = []
    for r in bound["items"]:
        changed = []
        try:
            if "plex" in r["change"]:
                p = r["plex"]
                if adding:
                    plex_api.set_tags(p["key"], kind, [*p["has"], label])
                else:
                    plex_api.remove_tags(p["key"], kind, [label])
                changed.append("plex")
            if "jellyfin" in r["change"] and kind == "label":
                j = r["jellyfin"]
                tags = [t for t in j["tags"] if t != label]
                jellyfin_api.set_tags(j["id"], [*tags, label] if adding else tags)
                changed.append("jellyfin")
            elif "jellyfin" in r["change"]:
                jelly_ids.append(r["jellyfin"]["id"])
        except ApiError as err:
            checks.append(
                R.check(
                    "media_label.failed", "fail", f"{r['title']}: {err}"[:180], "media"
                )
            )
        if changed:
            done.append({"item": r["item"], "title": r["title"], "on": changed})
    if jelly_ids:
        try:
            if adding:
                jellyfin_api.add_to_collection(label, jelly_ids)
            else:
                jellyfin_api.remove_from_collection(label, jelly_ids)
            by_id = {r["jellyfin"]["id"]: r for r in bound["items"] if "jellyfin" in r}
            for jid in jelly_ids:
                entry = next((d for d in done if d["item"] == by_id[jid]["item"]), None)
                if entry is None:
                    entry = {
                        "item": by_id[jid]["item"],
                        "title": by_id[jid]["title"],
                        "on": [],
                    }
                    done.append(entry)
                entry["on"].append("jellyfin")
        except ApiError as err:
            checks.append(
                R.check("media_label.failed", "fail", f"Jellyfin: {err}"[:180], "media")
            )
    change_id = None
    if done:
        change_id = movies._record(
            kind, {"label": label, "adding": adding, "items": done}
        )
    verb = "Added" if adding else "Removed"
    summary = (
        f"{verb} {kind} {label!r} on {len(done)} movies" if done else "Nothing changed"
    )
    hints = []
    if done and adding:
        hints = [f"media_unlabel(items=[…], label={label!r}, kind='{kind}') undoes it"]
    return R.make(
        checks,
        {"label": label, "kind": kind, "changed": done, "change": change_id},
        summary=summary,
        hints=hints,
        status="fail" if checks and not done else None,
    )


def _run(
    tool: str, items: list[str], label: str, kind: str, adding: bool, dry_run: bool
) -> dict:
    refused = movies._guard(tool, read_files=False)
    if refused:
        return refused
    try:
        bound = label_plan(items, label, kind, adding)
    except ApiError as err:
        return R.error(str(err)[:180])
    if isinstance(bound, str):
        return actions._refused(tool, bound)
    if not bound["items"]:
        state = "carry" if adding else "don't carry"
        return R.make([], {"changed": []}, summary=f"They already {state} it")
    plan_it = (
        (adding and bound["access"])  # access: a parent approves every addition
        or (not adding and not bound["access"])  # removing needs approval (08)
        or len(bound["items"]) > DIRECT_MAX
    )
    if plan_it:
        from homelab.domains import changes

        return changes.propose(tool, items=items, label=label, kind=kind)
    if dry_run:
        return actions._plan(
            tool,
            f"Would {'add' if adding else 'remove'} {bound['label']!r} on "
            f"{len(bound['items'])} movies",
            _describe(bound),
        )
    return apply(bound)


def media_label(
    items: list[str], label: str, kind: str = "label", dry_run: bool = True
) -> dict:
    return _run("media_label", items, label, kind, True, dry_run)


def media_unlabel(
    items: list[str], label: str, kind: str = "label", dry_run: bool = True
) -> dict:
    return _run("media_unlabel", items, label, kind, False, dry_run)
