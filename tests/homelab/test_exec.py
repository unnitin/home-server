"""homelab/exec.py: the allowlist, TEST_MODE fixtures, timeouts and cleaning.

Nothing here runs a real system command: TEST_MODE=1 is set for every test,
except the ones that run a harmless script the test writes itself.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from homelab import exec as hexec  # noqa: E402


@pytest.fixture(autouse=True)
def test_mode(monkeypatch, tmp_path):
    monkeypatch.setenv("TEST_MODE", "1")
    monkeypatch.setenv("HOMELAB_EXEC_FIXTURES", str(tmp_path / "fixtures"))
    (tmp_path / "fixtures").mkdir()
    hexec.RECORDED.calls.clear()
    return tmp_path / "fixtures"


# --- the allowlist ----------------------------------------------------------------

ALLOWED = [
    ["diskutil", "appleRAID", "list", "-plist"],
    ["diskutil", "info", "-plist", "/Volumes/faststore"],
    ["diskutil", "apfs", "list", "-plist"],
    ["diskutil", "list", "-plist", "external"],
    ["launchctl", "print", "gui/501/io.homelab.plex"],
    ["launchctl", "print-disabled", "gui/501"],
    ["launchctl", "list"],
    ["pmset", "-g", "custom"],
    ["tailscale", "status", "--json"],
    ["tailscale", "serve", "status", "--json"],
    ["docker", "compose", "-f", "services/immich/docker-compose.yml", "ps"],
    ["docker", "compose", "--project-directory=services/immich", "logs", "--tail=5"],
    ["docker", "ps", "--format", "json"],
    ["brew", "outdated", "--json=v2"],
    ["security", "find-generic-password", "-s", "homelab", "-a", "plex_token", "-w"],
    ["smartctl", "-a", "--json", "/dev/disk5"],
    ["sysctl", "-n", "kern.boottime"],
    ["sw_vers", "-productVersion"],
    ["ps", "-o", "etime=", "-p", "123"],
    ["ps", "-axo", "pid=,rss=,comm="],  # system_resources: who uses the memory
    ["bash", "diagnostics/check_storage.sh"],
    ["bash", str(REPO / "diagnostics" / "check_raid_status.sh")],
]


@pytest.mark.parametrize("argv", ALLOWED, ids=lambda a: " ".join(a)[:60])
def test_read_only_uses_are_allowed(argv):
    hexec.check(argv)


# The destructive storage commands (T3) and anything that changes state.
REFUSED = [
    ["diskutil", "eraseDisk", "APFS", "x", "disk5"],
    ["diskutil", "eraseVolume", "APFS", "x", "disk9s1"],
    ["diskutil", "appleRAID", "create", "mirror", "faststore", "APFS", "disk4"],
    ["diskutil", "appleRAID", "delete", "disk8"],
    ["diskutil", "appleRAID", "remove", "disk5s2", "disk8"],
    ["diskutil", "appleRAID", "add", "member", "disk5", "disk8"],
    ["diskutil", "partitionDisk", "disk5", "1", "GPT", "APFS", "x", "100%"],
    ["diskutil", "unmount", "/Volumes/faststore"],
    ["diskutil", "mount", "disk9s1"],
    ["diskutil", "rename", "Archive", "coldstore"],
    ["launchctl", "bootout", "system/io.homelab.plex"],  # only the user's own domain
    ["launchctl", "remove", "io.homelab.plex"],
    [
        "launchctl",
        "kickstart",
        "-k",
        "gui/501/io.homelab.mcp",
    ],  # never the server itself
    ["launchctl", "disable", "gui/501/io.homelab.colima"],
    ["pmset", "-a", "sleep", "0"],
    ["tailscale", "serve", "reset"],
    ["tailscale", "funnel", "443", "on"],
    ["tailscale", "up"],
    ["docker", "compose", "-f", "x.yml", "down"],
    ["docker", "compose", "-f", "x.yml", "up", "-d"],
    ["docker", "rm", "-f", "immich_server"],
    ["docker", "exec", "immich_postgres", "psql"],
    ["docker", "compose", "--weird", "ps"],
    ["brew", "upgrade"],
    ["brew", "services", "restart", "x"],
    ["security", "add-generic-password", "-s", "homelab"],
    ["security", "delete-generic-password", "-s", "homelab"],
    ["smartctl", "-t", "long", "/dev/disk5"],
    ["smartctl", "-s", "off", "/dev/disk5"],
    ["sysctl", "-w", "kern.maxfiles=1"],
    ["sysctl", "kern.maxfiles=1"],
    ["bash", "-c", "rm -rf /"],
    ["bash", "scripts/storage/format_and_mount.sh"],
    ["bash", "scripts/storage/create_ssd_raid.sh"],
    ["bash", "diagnostics/../scripts/storage/format_and_mount.sh"],
    ["bash", "setup/setup_flags.sh"],
    ["bash", "scripts/core/health_check.sh"],  # only diagnostics/, in Phase 2
    ["bash", "diagnostics/no_such_script.sh"],
    ["rm", "-rf", "/Volumes/faststore"],
    ["sh", "-c", "true"],
    ["/usr/sbin/diskutil", "list"],  # a path, not a name from the allowlist
    ["python3", "-c", "print(1)"],
    ["ps", "aux"],
    ["ps", "-o", "command", "-p", "1;rm"],
    ["ps", "-axo", "pid=,rss=,command="],  # full command lines carry arguments
    ["ps", "-axo", "pid=,rss=,comm=", "-p", "1"],
]


@pytest.mark.parametrize("argv", REFUSED, ids=lambda a: " ".join(a)[:60])
def test_everything_else_is_refused(argv):
    with pytest.raises(hexec.ExecRefused):
        hexec.check(argv)


@pytest.mark.parametrize("argv", REFUSED[:6], ids=lambda a: " ".join(a)[:60])
def test_run_refuses_before_looking_for_a_fixture(argv, test_mode):
    with pytest.raises(hexec.ExecRefused):
        hexec.run(argv)
    assert hexec.RECORDED.calls == []


@pytest.mark.parametrize("bad", ["diskutil list", b"diskutil list", [], ()])
def test_a_shell_string_or_empty_argv_is_refused(bad):
    with pytest.raises(hexec.ExecRefused):
        hexec.check(bad)


def test_t3_scripts_are_refused_wherever_they_appear():
    for name in (
        "create_ssd_raid.sh",
        "create_nvme_raid.sh",
        "create_hdd_raid.sh",
        "delete_raid.sh",
        "format_and_mount.sh",
        "preclean_disks.sh",
        "cleanup_disks.sh",
        "rebuild_storage.sh",
    ):
        with pytest.raises(hexec.ExecRefused):
            hexec.check(["launchctl", "print", name])


def test_the_pattern_matches_the_repos_t3_scripts_and_nothing_else():
    names = {p.name for p in (REPO / "scripts").rglob("*.sh")}
    t3 = {n for n in names if hexec.T3_SCRIPT.search(n)}
    assert t3 == {
        "cleanup_disks.sh",
        "create_hdd_raid.sh",
        "create_nvme_raid.sh",
        "create_ssd_raid.sh",
        "format_and_mount.sh",
        "preclean_disks.sh",
        "rebuild_storage.sh",
    }


def test_programs_are_found_at_fixed_paths_only():
    for name, paths in hexec.PROGRAMS.items():
        assert paths and all(p.startswith("/") for p in paths), name
    assert set(hexec.PROGRAMS) == set(hexec.RULES)


# --- TEST_MODE fixtures -------------------------------------------------------------


def test_test_mode_returns_the_json_fixture(test_mode):
    key = hexec.fixture_key(["diskutil", "appleRAID", "list", "-plist"])
    assert key == "diskutil_appleRAID_list_-plist"
    (test_mode / f"{key}.json").write_text(
        json.dumps({"rc": 3, "stdout": "out", "stderr": "err"})
    )
    r = hexec.run(["diskutil", "appleRAID", "list", "-plist"])
    assert (r.rc, r.stdout, r.stderr, r.ok) == (3, "out", "err", False)
    assert hexec.RECORDED.calls == [("diskutil", "appleRAID", "list", "-plist")]


def test_an_out_fixture_is_stdout_with_exit_0(test_mode):
    (test_mode / "launchctl_list.out").write_text("PID\tStatus\tLabel\n")
    r = hexec.run(["launchctl", "list"])
    assert r.ok and r.stdout.startswith("PID")


def test_a_missing_fixture_is_an_error_that_names_the_file():
    with pytest.raises(hexec.FixtureMissing, match="launchctl_print_gui_7_nothing"):
        hexec.run(["launchctl", "print", "gui/7/nothing"])


def test_a_repo_path_is_keyed_relative_to_the_repo():
    absolute = hexec.fixture_key(["bash", str(REPO / "diagnostics/check_storage.sh")])
    assert absolute == hexec.fixture_key(["bash", "diagnostics/check_storage.sh"])
    assert absolute == "bash_diagnostics_check_storage.sh"


def test_a_long_key_is_shortened_but_stays_unique():
    a = hexec.fixture_key(["launchctl", "print", "x" * 200])
    b = hexec.fixture_key(["launchctl", "print", "x" * 199 + "y"])
    assert len(a) <= 120 and a != b


def test_the_committed_fixtures_are_valid():
    for path in hexec.FIXTURES.glob("*.json"):
        data = json.loads(path.read_text())
        assert set(data) <= {"rc", "stdout", "stderr", "timed_out"}, path.name


# --- really running (a script this test writes; no system command) ----------------


@pytest.fixture
def real_bash(monkeypatch, tmp_path):
    """Run for real, with diagnostics/ pointed at a temporary folder."""
    monkeypatch.delenv("TEST_MODE")
    diag = tmp_path / "diagnostics"
    diag.mkdir()
    monkeypatch.setattr(hexec, "DIAGNOSTICS", diag)

    def write(name, body):
        script = diag / name
        script.write_text("#!/usr/bin/env bash\n" + body)
        script.chmod(0o755)
        return str(script)

    return write


def test_output_is_captured_and_ansi_stripped(real_bash):
    script = real_bash("colors.sh", 'printf "\\033[32mOK\\033[0m\\n"; echo e >&2')
    r = hexec.run(["bash", script])
    assert (r.rc, r.stdout, r.stderr) == (0, "OK\n", "e\n")


def test_the_child_gets_no_color_a_fixed_path_and_the_manifest(real_bash):
    script = real_bash(
        "env.sh", 'echo "$NO_COLOR|$PATH|${HOMELAB_TIER_FASTSTORE_MOUNT:-}"'
    )
    r = hexec.run(["bash", script])
    no_color, path, mount = r.stdout.strip().split("|")
    assert no_color == "1" and path == hexec.SAFE_PATH
    assert mount == "/Volumes/faststore"


def test_a_caller_set_manifest_value_wins(real_bash, monkeypatch):
    monkeypatch.setenv("HOMELAB_TIER_FASTSTORE_MOUNT", "/tmp/x")
    script = real_bash("env.sh", 'echo "$HOMELAB_TIER_FASTSTORE_MOUNT"')
    assert hexec.run(["bash", script]).stdout.strip() == "/tmp/x"


def test_a_timeout_kills_the_program_and_its_children(real_bash, tmp_path):
    marker = tmp_path / "survived"
    script = real_bash("slow.sh", f'(sleep 3; touch "{marker}") & sleep 30\n')
    r = hexec.run(["bash", script], timeout=0.5)
    assert r.timed_out and r.rc == 124 and not r.ok
    import time

    time.sleep(3.5)
    assert not marker.exists(), "a child outlived the timeout"


def test_a_missing_program_is_rc_127_not_an_exception(monkeypatch):
    monkeypatch.delenv("TEST_MODE")
    monkeypatch.setitem(hexec.PROGRAMS, "colima", ("/nonexistent/colima",))
    r = hexec.run(["colima", "status"])
    assert r.rc == 127 and "not installed" in r.stderr
    assert not hexec.available("colima")


def test_non_utf8_output_does_not_raise(real_bash):
    script = real_bash("bytes.sh", "printf '\\xff\\xfe ok\\n'")
    assert "ok" in hexec.run(["bash", script]).stdout


def test_the_environment_is_not_shared_with_os_environ(real_bash):
    before = dict(os.environ)
    hexec.child_env({"X": "1"})
    assert dict(os.environ) == before


# --- jobs (Phase 3) ----------------------------------------------------------------


@pytest.mark.parametrize(
    "argv,allowed",
    [
        (["python", "-m", "homelab", "job-run", "j-20261127-101500-ab12"], True),
        (["python", "-m", "homelab", "job-run", "j-1; rm -rf /"], False),
        (["python", "-m", "homelab", "tool", "system_overview"], False),
        (["python", "-c", "import os"], False),
        (["python", "script.py"], False),
    ],
)
def test_python_runs_only_a_job_supervisor(argv, allowed):
    if allowed:
        hexec.check(argv)
    else:
        with pytest.raises(hexec.ExecRefused):
            hexec.check(argv)


def test_test_jobs_run_only_under_test_mode(monkeypatch):
    job = str(hexec.JOB_FIXTURES / "steps.sh")
    monkeypatch.setenv("TEST_MODE", "1")
    hexec.check(["bash", job])
    monkeypatch.setenv("TEST_MODE", "0")
    with pytest.raises(hexec.ExecRefused):
        hexec.check(["bash", job])


def test_spawn_and_popen_refuse_what_check_refuses(tmp_path):
    with pytest.raises(hexec.ExecRefused):
        hexec.spawn(["bash", "-c", "echo hi"], tmp_path / "log")
    with pytest.raises(hexec.ExecRefused):
        hexec.popen(["diskutil", "eraseDisk", "APFS", "x", "disk9"])


# --- the T1 actions ----------------------------------------------------------------

COMPOSE = str(REPO / "services" / "immich" / "docker-compose.yml")
SCRIPTS = REPO / "scripts"


@pytest.fixture
def gui501(monkeypatch):
    from homelab.adapters import launchd

    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")


@pytest.mark.parametrize(
    "argv,allowed",
    [
        (["launchctl", "kickstart", "gui/501/io.homelab.snapshot"], True),
        (["launchctl", "kickstart", "-k", "gui/501/io.homelab.plex"], True),
        (["launchctl", "kickstart", "-k", "gui/501/io.homelab.mcp"], False),
        (["launchctl", "kickstart", "gui/502/io.homelab.snapshot"], False),
        (["launchctl", "kickstart", "system/io.homelab.snapshot"], False),
        (["launchctl", "kickstart", "gui/501/com.apple.Finder"], False),
        (["launchctl", "bootout", "gui/501/io.homelab.plex"], True),  # T2, approved
        (["launchctl", "bootout", "gui/501/io.homelab.mcp"], False),
        (["launchctl", "bootout", "gui/502/io.homelab.plex"], False),
        (["launchctl", "disable", "gui/501/io.homelab.plex"], False),
        (["docker", "compose", "-f", COMPOSE, "restart"], True),
        (["docker", "compose", "-f", COMPOSE, "start"], True),
        (["docker", "compose", "-f", COMPOSE, "stop"], True),  # T2, approved
        (["docker", "compose", "-f", COMPOSE, "stop", "immich-db"], False),
        (["docker", "compose", "-f", COMPOSE, "rm", "-f"], False),
        (["docker", "compose", "-f", COMPOSE, "up", "-d"], False),
        (["docker", "compose", "-f", COMPOSE, "down"], False),
        (["docker", "compose", "-f", COMPOSE, "pull"], False),
        (["docker", "compose", "-f", COMPOSE, "restart", "immich-db"], False),
        (["docker", "compose", "-f", "/tmp/evil.yml", "restart"], False),
        (["docker", "compose", "restart"], False),
        (
            ["tailscale", "serve", "--bg", "--https=8765", "http://127.0.0.1:18765"],
            True,
        ),
        (["tailscale", "serve", "--bg", "--https=8765", "http://localhost:22"], False),
        (
            ["tailscale", "serve", "--bg", "--https=9999", "http://127.0.0.1:18765"],
            False,
        ),
        (["tailscale", "funnel", "--bg", "8765"], False),
        (["tailscale", "serve", "reset"], False),
        (["tailscale", "serve", "--https=443", "off"], False),
        (["bash", str(SCRIPTS / "services" / "restart_native_app.sh"), "plex"], True),
        (["bash", str(SCRIPTS / "services" / "stop_native_app.sh"), "jellyfin"], True),
        (["bash", str(SCRIPTS / "services" / "stop_native_app.sh"), "immich"], False),
        (["bash", str(SCRIPTS / "services" / "stop_native_app.sh")], False),
        (["bash", str(SCRIPTS / "automation" / "configure_launchd.sh"), "plex"], True),
        (["bash", str(SCRIPTS / "automation" / "configure_launchd.sh"), "mcp"], False),
        (
            ["bash", str(SCRIPTS / "automation" / "configure_launchd.sh"), "colima"],
            False,
        ),
        (["bash", str(SCRIPTS / "automation" / "configure_launchd.sh")], False),
        (
            ["bash", str(SCRIPTS / "services" / "restart_native_app.sh"), "immich"],
            False,
        ),
        (["bash", str(SCRIPTS / "media" / "processor.sh"), "--movies-only"], True),
        (["bash", str(SCRIPTS / "media" / "processor.sh"), "--cleanup-only"], False),
        (
            ["bash", str(SCRIPTS / "storage" / "setup_direct_mounts.sh"), "--dry-run"],
            True,
        ),
        (["bash", str(SCRIPTS / "storage" / "format_and_mount.sh")], False),
        (["bash", str(SCRIPTS / "services" / "deploy_containers.sh")], False),
        (["python", "-m", "homelab", "bundle", "--since", "24h"], True),
        (["python", "-m", "homelab", "bundle", "--since", "24h; id"], False),
        (["python", "-m", "homelab", "media-enrich", "--scope", "backfill"], True),
        (
            ["python", "-m", "homelab", "media-enrich", "--scope", "new_since"]
            + ["--since", "7d"],
            True,
        ),
        (
            ["python", "-m", "homelab", "media-enrich", "--scope", "item"]
            + ["--item", "p101"],
            True,
        ),
        (
            ["python", "-m", "homelab", "media-enrich", "--scope", "item"]
            + ["--item", "p1; rm -rf /"],
            False,
        ),
        (
            ["python", "-m", "homelab", "media-enrich", "--scope", "backfill"]
            + ["--since", "7d"],
            False,
        ),
        (["python", "-m", "homelab", "media-enrich", "--scope", "everything"], False),
    ],
)
def test_actions_are_allowed_only_with_the_manifests_arguments(gui501, argv, allowed):
    if allowed:
        hexec.check(argv)
    else:
        with pytest.raises(hexec.ExecRefused):
            hexec.check(argv)


def test_under_test_mode_a_real_action_never_runs_as_a_job(monkeypatch):
    monkeypatch.setenv("TEST_MODE", "1")
    argv = ["bash", str(SCRIPTS / "services" / "restart_native_app.sh"), "plex"]
    hexec.check(argv)  # allowed in itself
    with pytest.raises(hexec.ExecRefused, match="TEST_MODE"):
        hexec.popen(argv)


# --- T2: service_stop unloads a job after approval; service_start loads it again


def test_a_manifest_job_may_be_unloaded_and_loaded_again(tmp_path, monkeypatch):
    from homelab.adapters import launchd

    monkeypatch.setenv("LAUNCHD_PLIST_DIR", str(tmp_path))
    dom = launchd.domain()
    hexec.check(["launchctl", "bootout", f"{dom}/io.homelab.plex"])
    hexec.check(["launchctl", "bootout", f"{dom}/io.homelab.snapshot"])
    hexec.check(
        ["launchctl", "bootstrap", dom, str(tmp_path / "io.homelab.plex.plist")]
    )
    hexec.check(["docker", "compose", "-f", COMPOSE, "stop"])


@pytest.mark.parametrize(
    "label",
    [
        "io.homelab.mcp",  # the server itself
        "io.homelab.colima",  # every container
        "io.homelab.tailscale",  # the connection
        "com.apple.Finder",  # not the manifest's
    ],
)
def test_some_jobs_are_never_unloaded(label, tmp_path, monkeypatch):
    from homelab.adapters import launchd

    monkeypatch.setenv("LAUNCHD_PLIST_DIR", str(tmp_path))
    dom = launchd.domain()
    with pytest.raises(hexec.ExecRefused):
        hexec.check(["launchctl", "bootout", f"{dom}/{label}"])
    with pytest.raises(hexec.ExecRefused):
        hexec.check(["launchctl", "bootstrap", dom, str(tmp_path / f"{label}.plist")])


def test_a_job_is_loaded_only_from_where_its_plist_is_installed(tmp_path, monkeypatch):
    from homelab.adapters import launchd

    monkeypatch.setenv("LAUNCHD_PLIST_DIR", str(tmp_path / "agents"))
    dom = launchd.domain()
    for argv in (
        ["launchctl", "bootstrap", dom, str(tmp_path / "io.homelab.plex.plist")],
        ["launchctl", "bootstrap", dom, "/tmp/io.homelab.plex.plist"],
        [
            "launchctl",
            "bootstrap",
            "system",
            str(tmp_path / "agents/io.homelab.plex.plist"),
        ],
        ["launchctl", "bootstrap", dom, str(tmp_path / "agents/io.homelab.plex.txt")],
    ):
        with pytest.raises(hexec.ExecRefused):
            hexec.check(argv)
