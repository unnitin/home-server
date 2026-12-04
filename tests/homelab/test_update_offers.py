"""The daily update offer (homelab/update_offers.py) on the fake mini: Immich
runs v2.1.0 with its database on a volume, GitHub answers from fixtures, texts
are kept instead of sent, and job submission is captured. The test plays the
person: only the test ever approves or rejects a plan.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from homelab import cli, exec as hexec, jobs, plans, update_offers
from homelab.adapters import imessage, releases

GITHUB = "http://localhost:1/github/immich-app/immich/releases"
TO = "+15550000000"
URL = "https://mini.example-tailnet.ts.net:8765"
BACKUP = "/Volumes/faststore/backups/immich/immich-db-20261204T100000Z-v2.1.0.sql.gz"


def github(box, *tags, notes="Fixes and features.", status=200):
    """GitHub's release list, newest first, and each release's notes."""
    box.http(
        "GET",
        f"{GITHUB}?per_page=50",
        status,
        [{"tag_name": t, "draft": False, "prerelease": False} for t in tags],
    )
    if tags:
        box.http("GET", f"{GITHUB}/latest", 200, {"tag_name": tags[0]})
    for t in tags:
        box.http("GET", f"{GITHUB}/tags/{t}", 200, {"body": notes})


def running(box, version: str = "v2.1.0", db: str = "volume") -> None:
    box.mini.immich_version = version
    box.mini.db_mount = db
    box.mini.install(box.tmp, pytest.MonkeyPatch())


@pytest.fixture(autouse=True)
def mini(box):
    running(box)
    return box


@pytest.fixture
def texts(monkeypatch):
    sent = []

    def send(to, text, timeout=20):
        hexec.check(["osascript", str(imessage.SCRIPT), to, text])
        sent.append(text)
        return hexec.ExecResult(("osascript",), 0, "sent\n", "")

    monkeypatch.setenv("HOMELAB_SECRET_IMESSAGE_TO", TO)
    monkeypatch.setenv("HOMELAB_SECRET_APPROVAL_URL", URL)
    monkeypatch.setattr(imessage, "send", send)
    return sent


@pytest.fixture
def clock(monkeypatch):
    state = {"now": datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(plans, "_now", lambda: state["now"])

    def move(**delta):
        state["now"] += timedelta(**delta)

    return move


def finished(monkeypatch, state="done", result=None, error=None):
    """The upgrade job as the supervisor would leave it (the box only captures
    submissions, so jobs.get answers for it here)."""

    def get(job_id, conn=None):
        return {
            "id": job_id,
            "state": state,
            "exit_code": 0 if state == "done" else 1,
            "error": error,
            "result": json.dumps(result) if result is not None else None,
        }

    monkeypatch.setattr(jobs, "get", get)


def person(decision: str, then=None):
    """A sleep that, the first time, is a person deciding the newest plan."""
    calls = []

    def sleep(seconds):
        calls.append(seconds)
        if len(calls) == 1:
            plan_id = plans.plans(None, 1)[0]["id"]
            if decision in ("approve", "reject"):
                plans.decide(plan_id, decision == "approve", "text code via page (t)")
            elif decision == "wait":
                then()

    return sleep


# --- what's offered ----------------------------------------------------------------


def test_it_offers_the_newest_2x_and_only_notices_v3(mini, texts):
    github(mini, "v3.4.2", "v2.7.5", "v2.7.4", "v2.6.0")
    out = update_offers.offer(wait=False, say=lambda line: None)
    assert out["outcome"] == "offered" and out["candidate"] == "v2.7.5"
    p = plans.get(out["plan_id"])
    assert p["tool"] == "updates_apply" and p["state"] == "pending"
    assert p["bound"]["from"] == "v2.1.0" and p["bound"]["to"] == "v2.7.5"
    assert p["requested_by"] == "updatecheck"
    notice, plan_text = texts
    assert notice.startswith("Home server: Immich v3.4.2 is out, a new major version")
    assert "isn't offered as an update" in notice and "Code" not in notice
    assert plan_text.startswith(
        'Home server: approve "Upgrade Immich v2.1.0 to v2.7.5"?'
    )
    assert f"/approve/{p['id']}?c=" in plan_text
    assert mini.submitted == []  # nothing runs before approval


def test_a_new_major_is_noticed_once_and_never_offered(mini, texts):
    github(mini, "v3.4.2")
    first = update_offers.offer(wait=False, say=lambda line: None)
    again = update_offers.offer(wait=False, say=lambda line: None)
    assert first["outcome"] == again["outcome"] == "current"
    assert (first["notice"], again["notice"]) == ("texted", "already sent")
    assert len(texts) == 1 and plans.plans(None, 10) == []


def test_without_a_recipient_the_notice_waits_for_one(mini):
    github(mini, "v3.4.2")
    out = update_offers.offer(wait=False, say=lambda line: None)
    assert out["notice"] == "not texted"
    assert not update_offers._noticed("immich-major-3")


def test_nothing_newer_offers_nothing(mini, texts):
    running(mini, "v2.7.5")
    github(mini, "v2.7.5", "v2.7.4")
    out = update_offers.offer(wait=False, say=lambda line: None)
    assert out["outcome"] == "current" and texts == [] and plans.plans(None, 5) == []


def test_unknown_when_github_or_immich_dont_answer(mini, texts):
    github(mini, status=503)
    assert (
        update_offers.offer(wait=False, say=lambda line: None)["outcome"] == "unknown"
    )
    assert texts == [] and plans.plans(None, 5) == []


def test_a_refused_plan_is_reported_and_nothing_is_texted(mini, texts):
    running(mini, db="bind")  # the faststore folder
    github(mini, "v2.7.5")
    lines = []
    out = update_offers.offer(wait=False, say=lines.append)
    assert out["outcome"] == "refused" and "faststore folder" in out["why"]
    assert texts == [] and "couldn't be offered" in lines[-1]


# --- not twice -----------------------------------------------------------------------


def test_a_version_isnt_offered_again_while_open_or_once_rejected(mini, texts, clock):
    github(mini, "v2.7.5")
    first = update_offers.offer(wait=False, say=lambda line: None)
    second = update_offers.offer(wait=False, say=lambda line: None)
    assert second["outcome"] == "skipped" and "still pending" in second["why"]
    plans.decide(first["plan_id"], False, "cli")
    clock(days=2)
    third = update_offers.offer(wait=False, say=lambda line: None)
    assert third["outcome"] == "skipped" and "was rejected" in third["why"]
    assert len(plans.plans(None, 10)) == 1


def test_an_undecided_version_is_offered_again_the_next_day(mini, texts, clock):
    github(mini, "v2.7.5")
    first = update_offers.offer(wait=False, say=lambda line: None)
    clock(minutes=20)
    assert plans.get(first["plan_id"])["state"] == "expired"
    same_day = update_offers.offer(wait=False, say=lambda line: None)
    assert same_day["outcome"] == "skipped" and first["plan_id"] in same_day["why"]
    clock(hours=13)
    next_day = update_offers.offer(wait=False, say=lambda line: None)
    assert next_day["outcome"] == "offered" and next_day["plan_id"] != first["plan_id"]


def test_a_newer_release_is_offered_even_after_one_was_rejected(mini, texts, clock):
    github(mini, "v2.7.4")
    first = update_offers.offer(wait=False, say=lambda line: None)
    plans.decide(first["plan_id"], False, "cli")
    github(mini, "v2.7.5", "v2.7.4")
    assert (
        update_offers.offer(wait=False, say=lambda line: None)["candidate"] == "v2.7.5"
    )


# --- waiting for the person ---------------------------------------------------------


def test_once_approved_it_runs_the_plan_and_texts_how_it_went(mini, texts, monkeypatch):
    github(mini, "v2.7.5")
    result = {"from": "v2.1.0", "to": "v2.7.5", "backup": BACKUP, "now": "v2.7.5"}
    finished(monkeypatch, result={**result, "ok": True})
    out = update_offers.offer(sleep=person("approve"), say=lambda line: None)
    assert out["outcome"] == "upgraded", out
    (job,) = mini.submitted
    assert job["kind"] == "updates_apply"
    assert job["argv"][-4:] == ["--from", "v2.1.0", "--to", "v2.7.5"]
    p = plans.get(out["plan_id"])
    assert p["state"] == "executed" and p["executed_by"] == "updatecheck"
    assert p["decided_by"] == "text code via page (t)"  # the person, not the job
    assert texts[-1] == (
        "Home server: Immich is now v2.7.5 (was v2.1.0). The database backup from "
        "before is immich-db-20261204T100000Z-v2.1.0.sql.gz."
    )


def test_a_failed_upgrade_is_texted_with_its_rollback(mini, texts, monkeypatch):
    github(mini, "v2.7.5")
    finished(monkeypatch, state="failed", error="Immich didn't answer as v2.7.5")
    out = update_offers.offer(sleep=person("approve"), say=lambda line: None)
    assert out["outcome"] == "job failed"
    assert "the Immich upgrade to v2.7.5 didn't finish" in texts[-1]
    assert "Immich didn't answer as v2.7.5" in texts[-1]
    assert "updates_rollback(target='immich', to_version='v2.1.0')" in texts[-1]


@pytest.mark.parametrize("decision", ["reject", "expire"])
def test_rejected_or_expired_nothing_runs(mini, texts, clock, decision):
    github(mini, "v2.7.5")
    sleep = (
        person("reject")
        if decision == "reject"
        else person("wait", then=lambda: clock(minutes=16))
    )
    out = update_offers.offer(sleep=sleep, say=lambda line: None)
    assert out["outcome"] == ("rejected" if decision == "reject" else "expired")
    assert mini.submitted == [] and len(texts) == 1  # the plan's text only


def test_a_plan_run_by_someone_else_first_isnt_run_twice(mini, texts, monkeypatch):
    github(mini, "v2.7.5")

    def approve_and_take(seconds):
        p = plans.plans(None, 1)[0]
        plans.decide(p["id"], True, "cli")
        plans.claim(p["id"], "harness")  # the person's own client runs it

    out = update_offers.offer(sleep=approve_and_take, say=lambda line: None)
    assert out["outcome"] == "run elsewhere" and mini.submitted == []


# --- what it may never do -------------------------------------------------------------


def test_the_offer_never_decides_a_plan():
    """Only a person approves: nothing in the module calls decide, check_code or
    anything else that settles a plan."""
    tree = ast.parse(Path(update_offers.__file__).read_text())
    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert not called & {"decide", "decide_with_code", "check_code", "set_code"}


def test_releases_lists_only_real_releases(mini):
    mini.http(
        "GET",
        f"{GITHUB}?per_page=50",
        200,
        [
            {"tag_name": "v3.0.0-rc.1", "prerelease": True},
            {"tag_name": "v2.8.0", "draft": True},
            {"tag_name": "nightly"},
            {"tag_name": "v2.7.5"},
        ],
    )
    assert releases.tags("immich") == ["v2.7.5"]


def test_choose_picks_by_version_not_by_text():
    tags = ["v2.10.0", "v2.9.9", "v3.0.1", "v3.0.0", "v1.99.0"]
    assert update_offers.choose("v2.7.5", tags) == ("v2.10.0", "v3.0.1")
    assert update_offers.choose("v2.10.0", tags) == (None, "v3.0.1")
    assert update_offers.choose("garbage", tags) == (None, None)


def test_the_cli_runs_one_offer_without_waiting(mini, texts, capsys):
    github(mini, "v2.7.5")
    assert cli.main(["updates", "offer", "--no-wait"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["outcome"] == "offered" and out["candidate"] == "v2.7.5"
