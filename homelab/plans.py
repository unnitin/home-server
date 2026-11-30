"""Plans: changes that wait for a person (docs/mcp-refactor/05, "Approvals for T2").

A T2 tool never changes anything when it's called. It works out exactly what
it would do (`bound`), and that becomes a plan: pending, for 15 minutes (the
policy's `plan_ttl`). A person approves or rejects it out of band, never
through a tool, so a model can't approve its own plan:

    python3 -m homelab plan approve p-20261129-101500-ab12    # on the mini

When a recipient is set (`homelab notify setup`), the server also texts the
plan with a 6-digit code (homelab/notify.py). The code approves or rejects
that plan only, typed into the harness or carried by the text's link to the
server's /approve page. No model ever sees it, and 5 wrong codes reject the
plan. Only a hash of it is kept, and it never leaves this module.

`plan_execute(plan_id)` then runs it, once, and only if it's approved and
unexpired. Before running, it works out the plan again from the same
arguments: if that no longer gives the same `bound` (the hash differs), the
world changed since the approval and the plan fails instead of running
something nobody approved.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets as _secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from homelab import policy
from homelab.state import db, history

STATES = (
    "pending",
    "approved",
    "rejected",
    "expired",
    "executing",
    "executed",
    "failed",
)
OPEN = ("pending", "approved")
DEFAULT_TTL = 15 * 60
CODE_TRIES = 5  # wrong codes before the plan is rejected
APPROVE_CLI = "python3 -m homelab plan approve {id}"


class PlanError(ValueError):
    """A plan that doesn't exist, or can't make the step asked of it."""


def _now() -> datetime:  # tests move the clock
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ttl_seconds() -> int:
    rule = policy.load().tiers.get("T2")
    if rule and rule.plan_ttl:
        return history.seconds(rule.plan_ttl)
    return DEFAULT_TTL


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def bound_hash(tool: str, bound: dict[str, Any]) -> str:
    """What a plan will do, as one value: the same tool and bound, the same hash."""
    text = canonical({"tool": tool, "bound": bound})
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def new_id(now: Optional[datetime] = None) -> str:
    now = now or _now()
    return f"p-{now:%Y%m%d-%H%M%S}-{_secrets.token_hex(2)}"


def _row(r) -> dict[str, Any]:
    out = dict(r)
    # A 6-digit code's hash is found by trying all of them: it stays in here.
    out["has_code"] = bool(out.pop("code_hash", None))
    for key in ("args", "bound", "steps", "effects", "rollback"):
        if out.get(key):
            try:
                out[key] = json.loads(out[key])
            except ValueError:
                pass
    return out


def expire(conn) -> int:
    """Mark every open plan past its expiry expired; returns how many."""
    cur = conn.execute(
        "UPDATE plans SET state = 'expired' WHERE state IN ('pending', 'approved') "
        "AND expires_at <= ?",
        (_iso(_now()),),
    )
    return cur.rowcount


def create(
    tool: str,
    args: dict[str, Any],
    bound: dict[str, Any],
    *,
    summary: str,
    steps: list[str],
    effects: Optional[list[str]] = None,
    rollback: Optional[list[str]] = None,
    requested_by: str,
    tailscale_user: Optional[str] = None,
    model: Optional[str] = None,
    ttl: Optional[int] = None,
    conn=None,
) -> dict[str, Any]:
    conn = conn or db.connect()
    now = _now()
    plan_id = new_id(now)
    expires = now + timedelta(seconds=ttl if ttl is not None else ttl_seconds())
    conn.execute(
        "INSERT INTO plans (id, tool, args, bound, bound_hash, summary, steps, "
        "effects, rollback, state, requested_by, tailscale_user, model, created_at, "
        "expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)",
        (
            plan_id,
            tool,
            canonical(args),  # as given: execution prepares the change again from it
            canonical(bound),
            bound_hash(tool, bound),
            summary[:200],
            json.dumps(steps),
            json.dumps(effects or []),
            json.dumps(rollback or []),
            requested_by,
            tailscale_user,
            model,
            _iso(now),
            _iso(expires),
        ),
    )
    return get(plan_id, conn=conn)


def get(plan_id: str, conn=None) -> dict[str, Any]:
    conn = conn or db.connect()
    expire(conn)
    row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise PlanError(f"no plan {plan_id!r}")
    return _row(row)


def plans(
    state: Optional[str] = None, limit: int = 20, conn=None
) -> list[dict[str, Any]]:
    conn = conn or db.connect()
    expire(conn)
    if state:
        if state not in STATES:
            raise PlanError(f"unknown state {state!r}: {', '.join(STATES)}")
        rows = conn.execute(
            "SELECT * FROM plans WHERE state = ? ORDER BY created_at DESC LIMIT ?",
            (state, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM plans ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_row(r) for r in rows]


def _why_not(p: dict[str, Any], wanted: str) -> str:
    state = p["state"]
    if state == "expired":
        return f"{p['id']} expired at {p['expires_at']}: ask for a new plan"
    if state == "executed":
        return f"{p['id']} has already run" + (
            f" (job {p['job_id']})" if p.get("job_id") else ""
        )
    return f"{p['id']} is {state}, not {wanted}"


def decide(
    plan_id: str, approve: bool, by: str, note: Optional[str] = None, conn=None
) -> dict[str, Any]:
    """Approve or reject a pending, unexpired plan. Only a person does this."""
    conn = conn or db.connect()
    p = get(plan_id, conn=conn)
    if p["state"] != "pending":
        raise PlanError(_why_not(p, "pending"))
    cur = conn.execute(
        "UPDATE plans SET state = ?, decided_at = ?, decided_by = ?, decision_note "
        "= ? WHERE id = ? AND state = 'pending' AND expires_at > ?",
        (
            "approved" if approve else "rejected",
            _iso(_now()),
            by,
            (note or None) and note[:500],
            plan_id,
            _iso(_now()),
        ),
    )
    if cur.rowcount != 1:  # expired or decided in between
        raise PlanError(_why_not(get(plan_id, conn=conn), "pending"))
    return get(plan_id, conn=conn)


def new_code() -> str:
    return f"{_secrets.randbelow(10**6):06d}"


def _code_hash(plan_id: str, code: str) -> str:
    return hashlib.sha256(f"{plan_id}:{code}".encode("utf-8")).hexdigest()


def set_code(
    plan_id: str, code: Optional[str], notified: str, conn=None
) -> dict[str, Any]:
    """Record the code texted for a plan (None: no text went) and how it went."""
    conn = conn or db.connect()
    conn.execute(
        "UPDATE plans SET code_hash = ?, notified = ? WHERE id = ?",
        (_code_hash(plan_id, code) if code else None, notified[:200], plan_id),
    )
    return get(plan_id, conn=conn)


def check_code(plan_id: str, code: str, conn=None) -> dict[str, Any]:
    """The pending plan, if `code` is the one texted for it.

    A wrong code counts against the plan, and the CODE_TRIES-th rejects it, so
    guessing can't get through (5 tries in a million)."""
    conn = conn or db.connect()
    p = get(plan_id, conn=conn)
    row = conn.execute(
        "SELECT code_hash FROM plans WHERE id = ?", (plan_id,)
    ).fetchone()
    if not row or not row[0]:
        raise PlanError(
            f"no code was texted for {plan_id}: approve it on the mini "
            f"({APPROVE_CLI.format(id=plan_id)})"
        )
    if p["state"] != "pending":
        raise PlanError(_why_not(p, "pending"))
    given = "".join(str(code or "").split())
    if hmac.compare_digest(row[0], _code_hash(plan_id, given)):
        return p
    conn.execute(
        "UPDATE plans SET code_tries = code_tries + 1 WHERE id = ?", (plan_id,)
    )
    tries = conn.execute(
        "SELECT code_tries FROM plans WHERE id = ?", (plan_id,)
    ).fetchone()[0]
    if tries >= CODE_TRIES:
        conn.execute(
            "UPDATE plans SET state = 'rejected', decided_at = ?, decided_by = "
            "'wrong codes', decision_note = ? WHERE id = ? AND state = 'pending'",
            (_iso(_now()), f"{tries} wrong codes", plan_id),
        )
        raise PlanError(f"wrong code {tries} times: {plan_id} is rejected")
    raise PlanError(f"wrong code ({tries} of {CODE_TRIES} tries used)")


def decide_with_code(
    plan_id: str, code: str, approve: bool, by: str, note: Optional[str] = None
) -> dict[str, Any]:
    """Approve or reject a plan with the code texted for it (the /approve page)."""
    conn = db.connect()
    check_code(plan_id, code, conn=conn)
    return decide(plan_id, approve, by, note, conn=conn)


def claim(plan_id: str, by: str, conn=None) -> dict[str, Any]:
    """Take an approved, unexpired plan for execution: once, by one caller."""
    conn = conn or db.connect()
    p = get(plan_id, conn=conn)
    if p["state"] != "approved":
        if p["state"] == "pending":
            how = (
                "with the code texted to them, or on the mini"
                if p.get("has_code")
                else "on the mini"
            )
            raise PlanError(
                f"{plan_id} isn't approved yet: a person approves it {how} "
                f"({APPROVE_CLI.format(id=plan_id)})"
            )
        raise PlanError(_why_not(p, "approved"))
    now = _iso(_now())
    cur = conn.execute(
        "UPDATE plans SET state = 'executing', executed_at = ?, executed_by = ? "
        "WHERE id = ? AND state = 'approved' AND expires_at > ?",
        (now, by, plan_id, now),
    )
    if cur.rowcount != 1:
        raise PlanError(_why_not(get(plan_id, conn=conn), "approved"))
    return get(plan_id, conn=conn)


def release(plan_id: str, conn=None) -> None:
    """Put a claimed plan back to approved: it didn't run (a guard failed)."""
    conn = conn or db.connect()
    conn.execute(
        "UPDATE plans SET state = 'approved', executed_at = NULL, executed_by = NULL "
        "WHERE id = ? AND state = 'executing'",
        (plan_id,),
    )


def finish(
    plan_id: str,
    ok: bool,
    outcome: str = "",
    job_id: Optional[str] = None,
    error: Optional[str] = None,
    conn=None,
) -> dict[str, Any]:
    conn = conn or db.connect()
    conn.execute(
        "UPDATE plans SET state = ?, outcome = ?, job_id = ?, error = ? WHERE id = ? "
        "AND state IN ('executing', 'approved')",
        (
            "executed" if ok else "failed",
            outcome[:200],
            job_id,
            (error or None) and error[:500],
            plan_id,
        ),
    )
    return get(plan_id, conn=conn)
