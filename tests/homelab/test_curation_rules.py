"""Saved photo rules, direct album adds and the nightly engine
(homelab/domains/photo_rules.py, 08) against the in-memory Immich.
"""

from __future__ import annotations

import pytest
from fake_immich import AlbumRow, FakeImmich, Photo

from homelab import cli, plans, tools
from homelab.adapters import immich_api
from homelab.adapters.service_api import SecretMissing
from homelab.domains import photo_rules, review

GOA = "Goa Dec 2025"
SHARED = "Family"
REVIEW = review.REVIEW_PREFIX + GOA
RULE = dict(
    people=["Alex"], places=["Goa"], taken_from="2025-12-20", taken_to="2025-12-28"
)


@pytest.fixture
def immich(box, monkeypatch) -> FakeImmich:
    fake = FakeImmich()
    fake.add(
        *[
            Photo(f"p{i}", f"2025-12-2{i}T10:00:00", "Goa", "India", ("Alex",))
            for i in range(1, 8)
        ],
        *[Photo(f"q{i}", "2025-06-01T10:00:00", "Pune", "India") for i in range(30)],
    )
    fake.albums["alb-goa"] = AlbumRow(GOA, ["p1", "p2"])
    fake.albums["alb-fam"] = AlbumRow(SHARED, [], shared=True)
    fake.install(monkeypatch)
    return fake


def approve(res: dict) -> dict:
    assert res["status"] == "approval_required", res
    plans.decide(res["plan_id"], True, "cli")
    return tools.call("plan_execute", plan_id=res["plan_id"])


def save(**kw) -> dict:
    return approve(tools.call("curation_rule_save", album=GOA, **{**RULE, **kw}))


# --- curation_rule_save and curation_rules --------------------------------------------


def test_a_rule_is_saved_only_through_an_approved_plan(immich):
    res = tools.call("curation_rule_save", album=GOA, **RULE, auto_apply=True)
    plan = res["data"]["plan"]
    assert plan["summary"] == f"Save a photo rule for {GOA!r} with auto_apply"
    assert "at most 200 a night" in plan["steps"][-1]
    assert tools.call("curation_rules")["data"]["rules"]["content"] == []
    assert approve(res)["status"] == "ok"
    (saved,) = tools.call("curation_rules")["data"]["rules"]["content"]
    assert saved["album"] == GOA and saved["auto_apply"] is True
    assert saved["rule"]["people"] == ["Alex"] and saved["saved_by"] == "cli"


def test_a_new_version_replaces_the_rule_and_the_old_one_is_kept(immich):
    save()
    res = tools.call("curation_rule_save", album=GOA, places=["Goa"])
    assert any(
        "replaces the album's current rule" in e for e in res["data"]["plan"]["effects"]
    )
    approve(res)
    (saved,) = tools.call("curation_rules")["data"]["rules"]["content"]
    assert saved["rule"]["people"] == [] and saved["rule"]["places"] == ["Goa"]
    from homelab.state import db

    versions = db.connect().execute("SELECT count(*) FROM curation_rules").fetchone()[0]
    assert versions == 2


def test_removing_a_rule(immich):
    save()
    res = approve(tools.call("curation_rule_save", album=GOA, remove=True))
    assert res["status"] == "ok"
    assert tools.call("curation_rules")["data"]["rules"]["content"] == []
    again = tools.call("curation_rule_save", album=GOA, remove=True)
    assert again["status"] == "fail" and "has no saved rule" in again["summary"]


def test_auto_apply_is_for_private_albums_only(immich):
    res = tools.call("curation_rule_save", album=SHARED, **RULE, auto_apply=True)
    assert res["status"] == "fail" and "private albums only" in res["summary"]
    assert tools.call("curation_rule_save", album=SHARED, **RULE)["status"] == (
        "approval_required"
    )


def test_a_bad_rule_is_an_error_before_any_plan(immich):
    res = tools.call("curation_rule_save", album=GOA, taken_from="yesterday")
    assert res["status"] == "error" and plans.plans(None, 5) == []


# --- photos_album_add ---------------------------------------------------------------


def test_a_few_photos_go_straight_into_a_private_album_undoably(immich):
    dry = tools.call("photos_album_add", album=GOA, asset_ids=["p3", "p4"])
    assert dry["data"]["dry_run"] is True and immich.assets(GOA) == ["p1", "p2"]
    res = tools.call(
        "photos_album_add", album=GOA, asset_ids=["p3", "p4", "p1"], dry_run=False
    )
    assert res["status"] == "ok" and res["data"]["added"] == 2
    assert immich.assets(GOA) == ["p1", "p2", "p3", "p4"]
    undo = tools.call(
        "curation_undo", change_id=res["data"]["change_id"], dry_run=False
    )
    assert undo["data"]["removed"] == 2 and immich.assets(GOA) == ["p1", "p2"]


def test_a_shared_album_or_many_photos_becomes_a_plan(immich):
    shared = tools.call(
        "photos_album_add", album=SHARED, asset_ids=["p3"], dry_run=False
    )
    assert shared["status"] == "approval_required"
    assert "everyone it's shared with" in shared["data"]["plan"]["effects"][0]
    assert immich.assets(SHARED) == []
    many = [f"q{i}" for i in range(21)]
    big = tools.call("photos_album_add", album=GOA, asset_ids=many, dry_run=False)
    assert big["status"] == "approval_required" and len(immich.assets(GOA)) == 2
    assert approve(big)["data"]["added"] == 21 and len(immich.assets(GOA)) == 23


def test_photos_already_there_or_none_given(immich):
    res = tools.call("photos_album_add", album=GOA, asset_ids=["p1"], dry_run=False)
    assert res["summary"] == "Those photos are in the album already"
    assert tools.call("photos_album_add", album=GOA, asset_ids=[])["status"] == "error"
    res = tools.call("photos_album_add", album=REVIEW, asset_ids=["p3"])
    assert res["status"] == "error"


# --- the nightly engine ---------------------------------------------------------------


def test_the_engine_puts_matches_straight_in_with_auto_apply(immich):
    save(auto_apply=True)
    out = photo_rules.run_nightly(say=lambda line: None)
    assert out["albums"] == [{"album": GOA, "added": 5}]
    assert immich.assets(GOA) == [f"p{i}" for i in range(1, 8)]
    (change,) = tools.call("curation_changes")["data"]["changes"]["content"]
    assert change["by"] == "curate" and change["photos"] == 5
    again = photo_rules.run_nightly(say=lambda line: None)
    assert again["albums"] == [{"album": GOA, "added": 0}]


def test_the_engine_leaves_out_photos_the_person_said_no_to(immich):
    review_id = tools.call("photos_propose", album=GOA, **RULE, dry_run=False)["data"][
        "review_id"
    ]
    immich.prune(REVIEW, "p7")
    approve(tools.call("review_apply", review_id=review_id))
    save(auto_apply=True)
    photo_rules.run_nightly(say=lambda line: None)
    assert "p7" not in immich.assets(GOA)


def test_without_auto_apply_matches_collect_in_the_review_album(immich):
    save()
    out = photo_rules.run_nightly(say=lambda line: None)
    assert out["albums"] == [{"album": GOA, "proposed": 5}]
    assert immich.assets(GOA) == ["p1", "p2"] and len(immich.assets(REVIEW)) == 5


def test_the_engine_caps_each_album_per_night(immich, monkeypatch):
    monkeypatch.setattr(photo_rules, "NIGHTLY_MAX", 3)
    save(auto_apply=True)
    assert photo_rules.run_nightly(say=lambda line: None)["albums"][0]["added"] == 3


def test_a_shared_album_never_gets_photos_straight_in(immich):
    approve(tools.call("curation_rule_save", album=SHARED, **RULE))
    from homelab.state import db

    db.connect().execute("UPDATE curation_rules SET auto_apply = 1")  # even if set
    photo_rules.run_nightly(say=lambda line: None)
    assert immich.assets(SHARED) == []
    assert len(immich.assets(review.REVIEW_PREFIX + SHARED)) == 7


def test_without_a_key_or_with_a_gone_album_it_does_nothing(immich, monkeypatch):
    save(auto_apply=True)
    del immich.albums["alb-goa"]
    out = photo_rules.run_nightly(say=lambda line: None)
    assert out["albums"] == [{"album": GOA, "outcome": "album gone"}]

    def no_key(c=None):
        raise SecretMissing("immich", "immich_api_key")

    monkeypatch.setattr(immich_api, "me", no_key)
    assert photo_rules.run_nightly(say=lambda line: None)["outcome"] == "no key"


def test_the_cli_runs_the_engine(immich, capsys):
    save(auto_apply=True)
    assert cli.main(["curate", "run"]) == 0
    assert '"added": 5' in capsys.readouterr().out
