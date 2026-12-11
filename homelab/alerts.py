"""Texting you when a storage tier starts or stops failing.

Every 15 minutes the snapshot opens an incident for each component with a
failing check, and resolves it once nothing of that component fails
(homelab/state/incidents.py). When the component is a storage tier (warmstore
not mounted, a mirror with a Failed member, a disk failing SMART, a tier past
its critical use), `after_snapshot` also texts the person who gets the
approval texts (homelab/notify.py): once when it starts failing, once when
it's over. On 2026-12-09 warmstore went offline at midnight and nobody heard
until the next deploy's checks (D33). Services don't text: stopping Plex on
purpose opens an incident too.

- One text per snapshot at most, carrying every change in it.
- One per incident per hour at most. A flapping disk texts when it fails;
  later snapshots text only where it stands once the hour is up, if that
  differs from the last text.
- An incident is texted as failing only by the snapshot that opens or
  reopens it. Incidents already open before this ran, or whose text didn't
  go, stay quiet, and so does their end.
- What's texted is the incident's title, which server code writes from
  diskutil's output and the manifest's tier names. No tool calls this, and no
  tool or model chooses the words or the recipient.

Each text is kept as an incident event ("texted failing: …"), so
`incident_list` shows what you were told and when.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from homelab import notify
from homelab.state import incidents

EVERY = timedelta(hours=1)  # at most one text per incident per hour
LOOKBACK = timedelta(days=7)  # how far back a texted incident is still followed
MARK = "texted "


def _parse(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _last_text(conn: sqlite3.Connection, incident: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT ts, body FROM incident_events WHERE incident_id=? AND "
        "actor='snapshot' AND kind='note' AND body LIKE ? "
        "ORDER BY ts DESC, rowid DESC LIMIT 1",
        (incident, MARK + "%"),
    ).fetchone()


def _told(last: Optional[sqlite3.Row]) -> str:
    """What the last text said: 'failing', or 'over' (also when never texted)."""
    return "failing" if last and last["body"].startswith(MARK + "failing") else "over"


def took(opened: str, closed: str) -> str:
    """'25 min', '3 h 10 min', '2 days'."""
    mins = max(0, int((_parse(closed) - _parse(opened)).total_seconds() // 60))
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    if h < 48:
        return f"{h} h {m} min" if m else f"{h} h"
    return f"{h // 24} days"


def due(
    conn: sqlite3.Connection,
    tiers: Iterable[str],
    changes: dict[str, list[int]],
    ts: str,
) -> list[tuple[sqlite3.Row, str]]:
    """(incident, 'failing' | 'over') for each storage tier's incident whose
    state differs from what you were last texted, and may be texted now."""
    tiers = set(tiers)
    fresh = set(changes.get("opened", [])) | set(changes.get("reopened", []))
    since = (_parse(ts) - LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    followed = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT incident_id FROM incident_events WHERE actor='snapshot' "
            "AND kind='note' AND body LIKE ? AND ts >= ?",
            (MARK + "%", since),
        )
    }
    out = []
    for iid in sorted(fresh | followed):
        row = conn.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone()
        if row is None or row["component"] not in tiers:
            continue
        if not (row["key"] or "").startswith("auto:"):
            continue  # opened by hand: the person already knows
        state = "over" if row["status"] == "resolved" else "failing"
        last = _last_text(conn, iid)
        if state == _told(last):
            continue
        if last is None and iid not in fresh:
            continue  # was open before it could be texted
        if last is not None and _parse(ts) - _parse(last["ts"]) < EVERY:
            continue  # the next snapshot after the hour says where it stands
        out.append((row, state))
    return out


def message(items: list[tuple[sqlite3.Row, str]]) -> str:
    parts = []
    for row, state in items:
        if state == "failing":
            parts.append(f"{row['title']}.")
        else:
            parts.append(
                f"Over after {took(row['opened_ts'], row['closed_ts'])}: "
                f"{row['title']}."
            )
    if any(state == "failing" for _, state in items):
        parts.append("storage_status has the details.")
    return " ".join(parts)


def after_snapshot(
    conn: sqlite3.Connection,
    changes: dict[str, list[int]],
    ts: str,
    tiers: Iterable[str],
) -> dict[str, Any]:
    """Text what changed for the storage tiers. {"texted": n, "why"?: str}."""
    items = due(conn, tiers, changes, ts)
    if not items:
        return {"texted": 0}
    sent = notify.note(message(items))
    if not sent["texted"]:
        return {"texted": 0, "why": sent["why"]}
    for row, state in items:
        incidents.event(
            conn, row["id"], "note", f"{MARK}{state}: {row['title']}", "snapshot", ts
        )
    return {"texted": len(items)}
