"""The daily update offer (io.homelab.updatecheck): a newer Immich becomes a
plan you approve by text, and nothing more.

Once a day the job runs `python3 -m homelab updates offer`:

- It reads the version Immich runs (its image tag, as an upgrade plan does) and
  asks GitHub for Immich's releases.
- The newest release in the running major version (v2.x while v2 runs) becomes
  an `updates_apply` plan, made and texted as when a client asks for one: the
  same steps (a database backup first), a code for that plan only, and 15
  minutes to approve it. The plan says it was requested by `updatecheck`.
- A version is offered at most once a day while nobody has decided. A plan
  for it that is still open, was rejected, failed or already ran means it
  isn't offered again: reject it to stop the offers.
- A new major version (v3 while v2 runs) is never offered. It's texted once as
  a notice: a major version needs a rehearsal on a copy first.
- Then it waits while the plan is pending. Once you approve it, it runs it
  with plan_execute, which prepares it again and runs it only if nothing
  changed. It then waits for the upgrade job and texts you how it went.
  Rejected or expired, nothing runs.

It never approves or rejects a plan (nothing here calls `plans.decide`): only a
person does, with the texted code or on the mini.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from homelab import audit, jobs, notify, plans
from homelab.adapters import releases
from homelab.domains import changes
from homelab.state import db

REQUESTED_BY = "updatecheck"
TOOL = "updates_apply"
REOFFER_AFTER = 12 * 3600  # an undecided version again the next day, not sooner
POLL = 15  # seconds between looks at the plan, then at the upgrade job
JOB_WAIT = 75 * 60  # the upgrade job's own timeout is an hour
VERSION = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")

Say = Callable[[str], None]


def _say(line: str) -> None:
    print(f"[INFO]  {datetime.now().strftime('%H:%M:%S')} {line}", flush=True)


def _ver(tag: Optional[str]) -> Optional[tuple[int, int, int]]:
    found = VERSION.match(tag or "")
    return (int(found[1]), int(found[2]), int(found[3])) if found else None


def choose(running: str, tags: list[str]) -> tuple[Optional[str], Optional[str]]:
    """(the newest release newer than `running` in its major version, the
    newest release of a later major version), either None."""
    now = _ver(running)
    if now is None:
        return None, None
    same: list[tuple[tuple[int, int, int], str]] = []
    later: list[tuple[tuple[int, int, int], str]] = []
    for tag in tags:
        v = _ver(tag)
        if v is None:
            continue
        if v[0] == now[0] and v > now:
            same.append((v, tag))
        elif v[0] > now[0]:
            later.append((v, tag))
    return (max(same)[1] if same else None, max(later)[1] if later else None)


def offered(version: str) -> list[dict[str, Any]]:
    """The update plans for `version`, newest first."""
    return [
        p
        for p in plans.plans(None, 500)
        if p["tool"] == TOOL and (p.get("bound") or {}).get("to") == version
    ]


def blocked(version: str) -> Optional[str]:
    """Why `version` isn't offered now, or None."""
    earlier = offered(version)
    for p in earlier:
        state = p["state"]
        if state in ("pending", "approved", "executing"):
            return f"plan {p['id']} for it is still {state}"
        if state == "rejected":
            return f"plan {p['id']} for it was rejected: it isn't offered again"
        if state == "executed":
            return f"plan {p['id']} already ran it"
        if state == "failed":
            return f"plan {p['id']} for it failed: ask for it by hand (updates_apply)"
    if earlier:  # all expired: again once a day
        last = datetime.fromisoformat(earlier[0]["created_at"].replace("Z", "+00:00"))
        if (plans._now() - last).total_seconds() < REOFFER_AFTER:
            return f"plan {earlier[0]['id']} offered it at {earlier[0]['created_at']}"
    return None


def _as_updatecheck(fn: Callable[..., dict], *args: Any, **kw: Any) -> dict:
    token = audit.CALLER.set(REQUESTED_BY)
    try:
        return fn(*args, **kw)
    finally:
        audit.CALLER.reset(token)


def _noticed(key: str) -> bool:
    row = db.connect().execute("SELECT 1 FROM notices WHERE key = ?", (key,))
    return row.fetchone() is not None


def _major_notice(running: str, major: str, say: Say) -> str:
    """Text once that a new major version is out. Returns what happened."""
    key = f"immich-major-{_ver(major)[0]}"  # type: ignore[index]
    if _noticed(key):
        return "already sent"
    body = (
        f"Immich {major} is out, a new major version (this mini runs {running}). "
        "It isn't offered as an update: a major version needs a rehearsal on a "
        f"copy first. {releases.page('immich', major)}"
    )
    sent = notify.note(body)
    if not sent["texted"]:
        say(f"Immich {major} is out (a new major version); not texted: {sent['why']}")
        return "not texted"
    db.connect().execute(
        "INSERT INTO notices (key, sent_at, detail) VALUES (?, ?, ?)",
        (key, db.now(), body),
    )
    say(f"Immich {major} is out (a new major version): texted a notice, once")
    return "texted"


def _wait_for_decision(plan_id: str, sleep: Callable[[float], None]) -> dict:
    p = plans.get(plan_id)
    polls = (plans.ttl_seconds() + 120) // POLL  # past its expiry, in case
    while p["state"] == "pending" and polls > 0:
        sleep(POLL)
        polls -= 1
        p = plans.get(plan_id)
    return p


def _wait_for_job(job_id: str, sleep: Callable[[float], None]) -> dict:
    job = jobs.get(job_id)
    polls = JOB_WAIT // POLL
    while job["state"] not in jobs.FINISHED and polls > 0:
        sleep(POLL)
        polls -= 1
        job = jobs.get(job_id)
    return job


def _job_result(job: dict[str, Any]) -> dict[str, Any]:
    try:
        res = json.loads(job.get("result") or "{}")
    except ValueError:
        return {}
    return res if isinstance(res, dict) else {}


def upgraded(job: dict[str, Any]) -> bool:
    return job["state"] == "done" and bool(_job_result(job).get("ok"))


def result_text(bound: dict[str, Any], job: dict[str, Any]) -> str:
    """How an approved upgrade went, for the text."""
    res = _job_result(job)
    was, to = bound.get("from"), bound.get("to")
    if upgraded(job):
        backup = Path(str(res.get("backup") or "")).name
        return f"Immich is now {res.get('now') or to} (was {was})." + (
            f" The database backup from before is {backup}." if backup else ""
        )
    undo = (
        f"updates_rollback(target='immich', to_version='{was}') puts {was} back "
        "with that backup"
    )
    if job["state"] in jobs.ACTIVE:
        return (
            f"the Immich upgrade to {to} is still running after "
            f"{JOB_WAIT // 60} minutes (job {job['id']}). If it doesn't finish: " + undo
        )
    why = str(job.get("error") or f"exit {job.get('exit_code')}")[:160]
    return f"the Immich upgrade to {to} didn't finish (job {job['id']}: {why}). {undo}"


def offer(
    wait: bool = True,
    say: Say = _say,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """One daily run. Returns what happened, `outcome` first."""
    running = changes.immich_running()  # its image tag: what the plan starts from
    if not running:
        say("Immich isn't running a pinned version (vX.Y.Z): nothing offered")
        return {"outcome": "unknown", "why": "Immich's version"}
    tags = releases.tags("immich")
    if tags is None:
        say(f"Immich runs {running}; GitHub didn't list its releases: nothing offered")
        return {"outcome": "unknown", "running": running, "why": "GitHub"}
    candidate, major = choose(running, tags)
    out: dict[str, Any] = {"running": running, "candidate": candidate}
    if major:
        out["major"] = major
        out["notice"] = _major_notice(running, major, say)
    if not candidate:
        major_now = running.lstrip("v").split(".")[0]
        say(f"Immich {running} is the newest v{major_now}.x release")
        return {"outcome": "current", **out}
    reason = blocked(candidate)
    if reason:
        say(f"Immich {candidate} isn't offered: {reason}")
        return {"outcome": "skipped", "why": reason, **out}

    res = _as_updatecheck(changes.propose, TOOL, target="immich", version=candidate)
    if res.get("status") != "approval_required":
        say(f"Immich {candidate} couldn't be offered: {res.get('summary')}")
        return {"outcome": "refused", "why": res.get("summary"), **out}
    plan = res["data"]["plan"]
    out["plan_id"] = plan_id = res["plan_id"]
    say(
        f"Offered Immich {running} to {candidate} as plan {plan_id}, until "
        f"{plan['expires']} ("
        + ("texted" if plan.get("texted") else "not texted: approve it on the mini")
        + ")"
    )
    if not wait:
        return {"outcome": "offered", **out}

    p = _wait_for_decision(plan_id, sleep)
    if p["state"] in ("executing", "executed"):  # approved, and taken by another
        say(f"Plan {plan_id} was approved and run by {p.get('executed_by')}")
        return {"outcome": "run elsewhere", **out}
    if p["state"] != "approved":
        say(f"Plan {plan_id} is {p['state']}: nothing ran")
        return {"outcome": p["state"], **out}
    say(f"Plan {plan_id} was approved by {p.get('decided_by')}: running it")
    run = _as_updatecheck(changes.plan_execute, plan_id)
    out["job_id"] = job_id = run.get("job_id")
    if run.get("status") != "pending" or not job_id:
        say(f"Plan {plan_id} didn't start: {run.get('summary')}")
        return {"outcome": "not run", "why": run.get("summary"), **out}
    say(f"Upgrade job {job_id} started; waiting for it")
    job = _wait_for_job(job_id, sleep)
    body = result_text(p["bound"], job)
    sent = notify.note(body)
    say(
        f"Job {job_id} is {job['state']}; "
        + ("texted: " if sent["texted"] else f"not texted ({sent['why']}): ")
        + body
    )
    return {"outcome": "upgraded" if upgraded(job) else f"job {job['state']}", **out}
