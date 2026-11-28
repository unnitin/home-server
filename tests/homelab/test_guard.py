"""The memory guard before a scheduled local-model run (09), on the fake mini."""

from __future__ import annotations

import json

import pytest

from fakes import Mini
from homelab import cli, guard

IMMICH_JOBS = "http://localhost:2283/api/jobs"
PLEX_SESSIONS = "http://localhost:32400/status/sessions"


def queues(**active: int) -> str:
    names = ["smartSearch", "faceDetection", "thumbnailGeneration", "videoConversion"]
    return json.dumps(
        {
            n: {
                "jobCounts": {"active": active.get(n, 0), "waiting": 0, "failed": 0},
                "queueStatus": {"isActive": bool(active.get(n)), "isPaused": False},
            }
            for n in names
        }
    )


def sessions(*transcoding: bool) -> str:
    meta = [
        {"title": f"t{i}", **({"TranscodeSession": {}} if t else {})}
        for i, t in enumerate(transcoding)
    ]
    return json.dumps({"MediaContainer": {"size": len(meta), "Metadata": meta}})


@pytest.fixture
def mini(tmp_path, monkeypatch):
    m = Mini()
    m.install(tmp_path, monkeypatch)
    m.get(IMMICH_JOBS, 200, queues())
    m.get(PLEX_SESSIONS, 200, sessions())
    return m


def statuses(env):
    return {c["id"]: c["status"] for c in env["checks"]}


def test_a_quiet_mini_lets_the_run_go(mini):
    env = guard.check()
    assert env["status"] == "ok" and env["data"]["defer"] is False
    assert env["data"]["pressure"] == "normal" and env["data"]["immich_ml"] == []


@pytest.mark.parametrize(
    "setup, failing",
    [
        (
            lambda m: m.cmd(
                ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], "2\n"
            ),
            "guard.pressure",
        ),
        (
            lambda m: m.cmd(
                ["sysctl", "-n", "vm.swapusage"],
                "total = 4096.00M  used = 3584.00M  free = 512.00M  (encrypted)\n",
            ),
            "guard.swap",
        ),
        (lambda m: m.get(IMMICH_JOBS, 200, queues(smartSearch=1)), "guard.immich_ml"),
        (
            lambda m: m.get(PLEX_SESSIONS, 200, sessions(False, True)),
            "guard.plex_transcode",
        ),
    ],
)
def test_each_check_defers_the_run(mini, setup, failing):
    setup(mini)
    env = guard.check()
    assert env["data"]["defer"] is True and env["status"] == "fail"
    assert statuses(env)[failing] == "fail"
    assert env["summary"].startswith("Defer:")


def test_no_swap_in_use_is_fine_even_with_none_free(mini):
    mini.cmd(
        ["sysctl", "-n", "vm.swapusage"],
        "total = 0.00M  used = 0.00M  free = 0.00M  (encrypted)\n",
    )
    assert statuses(guard.check())["guard.swap"] == "ok"


def test_non_ml_immich_work_and_direct_play_dont_defer(mini):
    mini.get(IMMICH_JOBS, 200, queues(thumbnailGeneration=3))
    mini.get(PLEX_SESSIONS, 200, sessions(False, False))
    assert guard.check()["data"]["defer"] is False


def test_an_unanswered_check_warns_and_doesnt_defer(mini, monkeypatch):
    mini.get(PLEX_SESSIONS, None)
    monkeypatch.delenv("HOMELAB_SECRET_IMMICH_API_KEY")
    from homelab import secrets

    monkeypatch.setattr(secrets, "get", lambda name: None)
    env = guard.check()
    assert env["data"]["defer"] is False and env["status"] == "warn"
    assert statuses(env)["guard.immich_ml"] == "warn"
    assert statuses(env)["guard.plex_transcode"] == "warn"


def test_the_cli_exits_1_to_defer(mini, capsys):
    assert cli.main(["guard"]) == 0
    mini.cmd(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], "4\n")
    assert cli.main(["guard"]) == 1
    assert "memory pressure critical" in capsys.readouterr().out
