"""updates_apply and updates_rollback (T2, Immich): plans, guards, and the jobs
an approved plan runs. On the fake mini: Immich runs v2.1.0, GitHub answers
from fixtures, and job submission is captured (no test touches Docker).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from homelab import exec as hexec
from homelab import plans, tools
from homelab.domains import changes
from homelab.state import db

GITHUB = "http://localhost:1/github/immich-app/immich/releases"


def github(box, latest="v2.7.5", notes="Fixes and features.", tag=None):
    box.http("GET", f"{GITHUB}/latest", 200, {"tag_name": latest})
    box.http("GET", f"{GITHUB}/tags/{tag or latest}", 200, {"body": notes})


def backup(box, name="immich-db-20261130T070720Z-v2.1.0.sql.gz", size=4096) -> Path:
    folder = Path(box.m.storage.backup_root) / "immich"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"x" * size)
    return folder / name


def approve_and_run(plan_id: str) -> dict:
    plans.decide(plan_id, True, "cli")
    return tools.call("plan_execute", plan_id=plan_id)


def running(box, version: str) -> None:
    box.mini.immich_version = version
    box.mini.install(box.tmp, pytest.MonkeyPatch())


# --- updates_apply ---------------------------------------------------------------


def test_an_upgrade_is_a_plan_that_backs_up_first(box):
    github(box)
    res = tools.call("updates_apply", target="immich", version="v2.7.5")
    assert res["status"] == "approval_required", res
    plan = res["data"]["plan"]
    assert plan["summary"] == "Upgrade Immich v2.1.0 to v2.7.5"
    assert plan["steps"][0].startswith("Back up Immich's database at v2.1.0")
    assert any("IMMICH_VERSION=v2.7.5" in s for s in plan["steps"])
    assert any("database and Redis aren't touched" in s for s in plan["steps"])
    assert any("only restoring the backup" in e for e in plan["effects"])
    assert plan["rollback"][0].startswith(
        "updates_rollback(target='immich', to_version='v2.1.0')"
    )
    assert box.submitted == []  # nothing runs before approval


def test_without_a_version_it_plans_the_latest(box):
    github(box, latest="v2.7.5")
    res = tools.call("updates_apply")
    assert res["data"]["plan"]["summary"] == "Upgrade Immich v2.1.0 to v2.7.5"


def test_a_major_version_and_breaking_notes_are_flagged(box):
    github(box, latest="v3.4.2", notes="## Breaking changes\nThe API moved.")
    effects = " ".join(tools.call("updates_apply")["data"]["plan"]["effects"])
    assert "A major version (v2.1.0 to v3.4.2)" in effects
    assert "mention breaking changes" in effects
    assert "github.com/immich-app/immich/releases/tag/v3.4.2" in effects


def test_no_release_notes_says_to_read_them(box):
    box.http("GET", f"{GITHUB}/tags/v2.7.5", None)
    effects = " ".join(
        tools.call("updates_apply", version="v2.7.5")["data"]["plan"]["effects"]
    )
    assert "GitHub didn't give its release notes" in effects


@pytest.mark.parametrize(
    "args, status, words",
    [
        ({"version": "v2.1.0"}, "ok", "already runs v2.1.0"),
        (
            {"version": "v2.0.1"},
            "fail",
            "older than v2.1.0: going back is updates_rollback",
        ),
        ({"version": "latest"}, "error", "a version is a release"),
        ({"version": "v2.8.0-rc.1"}, "error", "a version is a release"),
        ({"target": "plex"}, "fail", "only Immich updates are built"),
    ],
)
def test_what_isnt_an_upgrade_makes_no_plan(box, args, status, words):
    github(box)
    res = tools.call("updates_apply", **args)
    assert res["status"] == status and words in res["summary"], res
    assert plans.plans() == []


def test_an_unpinned_immich_is_refused(box):
    running(box, "release")
    github(box)
    res = tools.call("updates_apply", version="v2.7.5")
    assert res["status"] == "fail" and "not a pinned version" in res["summary"]


def test_github_unreachable_needs_a_version(box):
    box.http("GET", f"{GITHUB}/latest", None)
    res = tools.call("updates_apply")
    assert res["status"] == "fail" and "name one" in res["summary"]


@pytest.mark.parametrize(
    "setup, guard",
    [
        (lambda b: setattr(b.mini, "docker_down", True), "guard.colima.up"),
        (lambda b: b.unmount("faststore"), "guard.faststore.mounted"),
    ],
)
def test_an_upgrade_needs_immich_up_and_its_tiers(box, setup, guard):
    setup(box)
    box.mini.install(box.tmp, pytest.MonkeyPatch())
    github(box)
    res = tools.call("updates_apply", version="v2.7.5")
    assert res["status"] == "fail" and any(c["id"] == guard for c in res["checks"])


def test_an_approved_upgrade_runs_the_script_as_a_job(box):
    github(box)
    plan_id = tools.call("updates_apply", version="v2.7.5")["plan_id"]
    ran = approve_and_run(plan_id)
    assert ran["status"] == "pending", ran
    (job,) = box.submitted
    script = str(changes.SERVICES / "update_immich.sh")
    assert job["argv"] == ["bash", script, "--from", "v2.1.0", "--to", "v2.7.5"]
    assert job["lock"] == "immich" and job["timeout"] == 3600


def test_an_upgrade_approved_before_a_newer_release_is_refused(box):
    github(box, latest="v2.7.5")
    plan_id = tools.call("updates_apply")["plan_id"]
    github(box, latest="v2.7.6")  # out between approval and execution
    ran = approve_and_run(plan_id)
    assert ran["status"] == "fail" and "changed since it was approved" in ran["summary"]
    assert box.submitted == []


def test_an_immich_upgraded_meanwhile_is_refused(box):
    github(box)
    plan_id = tools.call("updates_apply", version="v2.7.5")["plan_id"]
    running(box, "v2.5.0")
    ran = approve_and_run(plan_id)
    assert ran["status"] == "fail" and box.submitted == []


# --- updates_rollback --------------------------------------------------------------


def record(*versions: str) -> None:
    conn = db.connect()
    for i, v in enumerate(versions):
        conn.execute(
            "INSERT INTO versions (component, version, ts, actor) VALUES "
            "('immich', ?, ?, 'snapshot')",
            (v, f"2026-11-2{i}T00:00:00Z"),
        )


def test_a_rollback_is_a_plan_that_says_what_is_lost(box):
    running(box, "v2.7.5")
    record("2.1.0", "2.7.5")
    path = backup(box)
    res = tools.call("updates_rollback")
    assert res["status"] == "approval_required", res
    plan = res["data"]["plan"]
    assert plan["summary"] == "Roll Immich back from v2.7.5 to v2.1.0"
    steps = " ".join(plan["steps"])
    assert "Back up the database as it is now, at v2.7.5" in steps
    assert "renamed, never deleted" in steps and path.name in steps
    assert "put back" in steps
    effects = " ".join(plan["effects"])
    assert "is lost from its database" in effects and "stay on disk" in effects
    assert box.submitted == []


def test_a_rollback_needs_a_backup_at_that_version(box):
    running(box, "v2.7.5")
    record("2.1.0", "2.7.5")
    backup(box, "immich-db-20261130T070720Z-v2.7.5.sql.gz")  # the wrong version
    res = tools.call("updates_rollback")
    assert (
        res["status"] == "fail"
        and "no backup of the database at v2.1.0" in res["summary"]
    )
    assert plans.plans() == []


@pytest.mark.parametrize(
    "args, recorded, status, words",
    [
        ({}, ["2.7.5"], "fail", "no earlier Immich version is recorded"),
        ({"to_version": "v2.7.5"}, [], "ok", "already runs v2.7.5"),
        (
            {"to_version": "v2.8.0"},
            [],
            "fail",
            "newer than v2.7.5: that's updates_apply",
        ),
        ({"target": "plex"}, [], "fail", "only Immich rollbacks are built"),
    ],
)
def test_what_isnt_a_rollback_makes_no_plan(box, args, recorded, status, words):
    running(box, "v2.7.5")
    record(*recorded)
    res = tools.call("updates_rollback", **args)
    assert res["status"] == status and words in res["summary"], res
    assert plans.plans() == []


def test_an_approved_rollback_runs_the_script_with_that_backup(box):
    running(box, "v2.7.5")
    path = backup(box)
    plan_id = tools.call("updates_rollback", to_version="v2.1.0")["plan_id"]
    ran = approve_and_run(plan_id)
    assert ran["status"] == "pending", ran
    (job,) = box.submitted
    script = str(changes.SERVICES / "rollback_immich.sh")
    assert job["argv"] == [
        "bash",
        script,
        "--from",
        "v2.7.5",
        "--to",
        "v2.1.0",
        "--backup",
        str(path),
    ]
    assert job["lock"] == "immich"


def test_a_backup_changed_since_approval_is_refused(box):
    running(box, "v2.7.5")
    path = backup(box)
    plan_id = tools.call("updates_rollback", to_version="v2.1.0")["plan_id"]
    path.write_bytes(b"y" * 10)  # not the file that was approved
    ran = approve_and_run(plan_id)
    assert ran["status"] == "fail" and box.submitted == []


# --- what exec allows ------------------------------------------------------------


def test_the_update_scripts_take_versions_and_one_of_our_backups_only(box):
    up = str(changes.SERVICES / "update_immich.sh")
    rb = str(changes.SERVICES / "rollback_immich.sh")
    good = str(
        Path(box.m.storage.backup_root)
        / "immich"
        / "immich-db-20261130T070720Z-v2.1.0.sql.gz"
    )
    hexec.check(["bash", up, "--from", "v2.1.0", "--to", "v2.7.5"])
    hexec.check(["bash", rb, "--from", "v2.7.5", "--to", "v2.1.0", "--backup", good])
    for argv in (
        ["bash", up, "--from", "v2.1.0", "--to", "release"],
        ["bash", up, "--to", "v2.7.5", "--from", "v2.1.0"],
        ["bash", up, "--from", "v2.1.0", "--to", "v2.7.5", "--force"],
        ["bash", rb, "--from", "v2.7.5", "--to", "v2.1.0", "--backup", "/tmp/x.sql.gz"],
        ["bash", rb, "--from", "v2.7.5", "--to", "v2.0.0", "--backup", good],
        [
            "bash",
            rb,
            "--from",
            "v2.7.5",
            "--to",
            "v2.1.0",
            "--backup",
            good.replace("immich/", "immich/../"),
        ],
    ):
        with pytest.raises(hexec.ExecRefused):
            hexec.check(argv)


def test_both_are_t2_and_share_immichs_lock():
    from homelab import policy

    pol = policy.load()
    for name in ("updates_apply", "updates_rollback"):
        assert pol.tier(name) == "T2"
        assert pol.lock_key(name, {"target": "immich"}) == "immich"
    assert json.dumps(sorted(changes.CHANGES)).count("updates_") == 2
