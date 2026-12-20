"""app_checks: what Immich's and Plex's own APIs and containers say is wrong
while the service answers its health check."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fakes import Mini  # noqa: E402

from homelab import config  # noqa: E402
from homelab.adapters import docker, launchd  # noqa: E402
from homelab.domains import app_checks, services  # noqa: E402


@pytest.fixture
def mini(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")
    box = Mini()
    box.ready = lambda: box.install(tmp_path, monkeypatch) or box
    return box


def report(service: str) -> tuple[dict, dict]:
    r = services.status(service, verbose=True)
    return r, {c["id"]: c for c in r["checks"]}


def test_a_healthy_immich_and_plex_add_nothing_but_say_they_were_asked(mini):
    mini.ready()
    for name in ("immich", "plex"):
        r, checks = report(name)
        assert r["data"]["state"] == "up", r["checks"]
        assert r["data"]["api"] == "ok"
        assert not [c for c in checks.values() if c["status"] != "ok"]


# --- Immich -------------------------------------------------------------------------


def test_failed_immich_jobs_degrade_it_and_name_the_queues(mini):
    mini.immich_failed = {"faceDetection": 3, "thumbnailGeneration": 40}
    mini.ready()
    r, checks = report("immich")
    c = checks["service.immich.jobs"]
    assert c["status"] == "warn"
    assert "43 failed jobs (faceDetection 3, thumbnailGeneration 40)" in c["message"]
    assert r["data"]["state"] == "degraded"


def test_a_paused_immich_queue_is_reported(mini):
    mini.immich_paused = {"smartSearch"}
    mini.ready()
    _, checks = report("immich")
    c = checks["service.immich.queues"]
    assert c["status"] == "warn" and c["message"].startswith("immich: smartSearch is")


@pytest.mark.parametrize(
    "status, words", [(401, "rejected its immich_api_key"), (403, "lacks a permission")]
)
def test_an_immich_key_it_refuses_is_named_with_the_fix(mini, status, words):
    mini.api_rejects = {"immich": status}
    mini.ready()
    r, checks = report("immich")
    c = checks["service.immich.api"]
    assert c["status"] == "warn" and words in c["message"]
    assert "homelab secrets set immich_api_key" in c["message"]
    assert r["data"]["api"] == "rejected"


def test_a_missing_key_is_said_in_the_data_not_as_a_fault(mini, monkeypatch):
    mini.ready()
    from homelab import secrets

    monkeypatch.delenv(secrets.env_name("immich_api_key"))
    monkeypatch.setattr(secrets, "get", lambda name: None)
    r, checks = report("immich")
    assert "service.immich.api" not in checks
    assert r["data"]["api"].startswith("not checked: immich: no API secret set")
    assert r["data"]["state"] == "up"


def test_a_down_service_is_not_asked(mini):
    mini.http_down = {"plex"}
    mini.ready()
    r, checks = report("plex")
    assert r["data"]["state"] == "down"
    assert "api" not in r["data"] and "service.plex.api" not in checks


# --- Plex ---------------------------------------------------------------------------


def test_a_rejected_plex_token_says_to_import_it_again(mini):
    mini.api_rejects = {"plex": 401}
    mini.ready()
    _, checks = report("plex")
    c = checks["service.plex.api"]
    assert "plex rejected its plex_token (HTTP 401)" in c["message"]
    assert c["message"].endswith("homelab secrets import-plex")


def test_plex_libraries_on_a_missing_tier_name_the_tier_as_cause(mini):
    mini.tiers["warmstore"].mounted = False
    mini.ready()
    r, checks = report("plex")
    c = checks["service.plex.libraries"]
    assert c["status"] == "warn" and c["cause"] == "storage.warmstore.mounted"
    assert "2 libraries are on warmstore, not mounted" in c["message"]
    libs = r["data"]["unavailable_libraries"]
    assert libs["type"] == "data" and libs["source"] == "plex"  # titles: untrusted
    assert checks["service.plex.depends"]["cause"] == "storage.warmstore.mounted"


# --- containers ---------------------------------------------------------------------


def test_a_container_killed_for_memory_says_so(mini):
    mini.container_state = {"immich-ml": {"State": "exited", "OOMKilled": True}}
    mini.ready()
    r, checks = report("immich")
    msg = checks["service.immich.containers"]["message"]
    assert "immich-ml exited: killed for running out of memory" in msg
    assert r["data"]["state"] == "down"


def test_exit_137_reads_as_killed(mini):
    mini.container_state = {"immich-server": {"State": "exited", "ExitCode": 137}}
    mini.ready()
    _, checks = report("immich")
    assert (
        "exited 137 (killed: out of memory"
        in checks["service.immich.containers"]["message"]
    )


def test_a_container_restarting_over_and_over_is_a_loop(mini):
    recent = datetime.now(timezone.utc) - timedelta(minutes=2)
    mini.container_state = {
        "immich-server": {
            "RestartCount": 5,
            "StartedAt": recent.strftime("%Y-%m-%dT%H:%M:%S.123456789Z"),
        }
    }
    mini.ready()
    _, checks = report("immich")
    c = checks["service.immich.restarts"]
    assert c["status"] == "warn"
    assert f"immich-server restarted 5 times, last at {recent:%H:%M}Z" in c["message"]
    assert "service_logs(service='immich')" in c["message"]


def test_old_restarts_are_not_a_loop(mini):
    mini.container_state = {"immich-server": {"RestartCount": 5}}  # started in Nov
    mini.ready()
    _, checks = report("immich")
    assert "service.immich.restarts" not in checks


def test_immich_server_and_ml_on_different_versions(mini):
    mini.immich_version, mini.ml_version = "v2.7.5", "v2.7.4"
    mini.ready()
    _, checks = report("immich")
    c = checks["service.immich.versions"]
    assert (
        "immich-server is v2.7.5 but immich-machine-learning is v2.7.4" in c["message"]
    )


@pytest.mark.parametrize(
    "fields, words",
    [
        ({"state": "exited", "exit_code": 1}, "immich-server exited 1"),
        (
            {"state": "restarting", "restarts": 7},
            "immich-server restarting (7 restarts)",
        ),
        (
            {"state": "running", "health": "unhealthy"},
            "immich-server running unhealthy",
        ),
    ],
)
def test_container_problem_in_a_few_words(fields, words):
    c = docker.Container(
        name="immich-server",
        service="immich-server",
        state="running",
        health="",
        image="x:v1",
        status="",
    )
    c = docker.Container(**{**c.__dict__, **fields})
    assert app_checks.container_problem(c) == words


def test_docker_start_times_parse_to_the_second():
    assert app_checks._started("2026-12-04T06:46:56.123456789Z") == datetime(
        2026, 12, 4, 6, 46, 56, tzinfo=timezone.utc
    )
    assert app_checks._started("") is None


# --- where an agent sees it -----------------------------------------------------------


def test_the_overview_shows_failed_immich_jobs_and_stays_small(mini):
    from homelab.domains import health

    mini.immich_failed = {"faceDetection": 3}
    mini.ready()
    r = health.overview()
    assert "service.immich.jobs" in [c["id"] for c in r["checks"]]
    assert len(json.dumps(r)) <= health.LIMIT


# --- an optional service nobody installed --------------------------------------------


def test_an_optional_service_that_isnt_loaded_is_off_not_down(mini):
    mini.jobs[config.load().services["ollama"].launchd]["loaded"] = False
    mini.http_down = {"ollama"}
    mini.ready()
    r, checks = report("ollama")
    assert r["data"]["state"] == "off"
    assert r["status"] == "ok", r["checks"]
    assert checks["service.ollama.health"]["message"].startswith("ollama is off")


def test_an_optional_service_whose_job_runs_but_fails_is_still_down(mini):
    mini.http_down = {"ollama"}
    mini.ready()
    r, checks = report("ollama")
    assert r["data"]["state"] == "down"
    assert checks["service.ollama.health"]["status"] == "fail"
