"""photos_import_takeout (T2): the plan, its guards, and the job an approved
plan runs. On the fake mini, with small synthetic Takeout zips on a temporary
faststore; job submission is captured, so nothing is extracted or uploaded.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from homelab import exec as hexec
from homelab import plans, secrets, tools
from homelab.adapters import diskutil, takeout

PHOTOS = "Takeout/Google Photos"


def allowed(argv: list[str]) -> bool:
    try:
        hexec.check(argv)
    except hexec.ExecRefused:
        return False
    return True


def archive(folder: Path, name: str, entries: dict[str, bytes]) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / name, "w") as z:
        for entry, data in entries.items():
            z.writestr(entry, data)
    return folder / name


@pytest.fixture
def source(box) -> Path:
    """The manifest's takeout folder on the fake faststore, with two archives."""
    folder = Path(box.m.storage.tiers[box.m.photos.tier].mount) / (
        box.m.photos.takeout_downloads
    )
    archive(
        folder,
        "takeout-001.zip",
        {
            f"{PHOTOS}/Trip 2024/IMG_0001.jpg": b"j" * 1000,
            f"{PHOTOS}/Trip 2024/IMG_0001.jpg.json": b"{}",
            f"{PHOTOS}/Photos from 2023/VID_0002.mp4": b"v" * 3000,
        },
    )
    archive(
        folder, "takeout-002.zip", {f"{PHOTOS}/Trip 2024/IMG_0003.heic": b"h" * 500}
    )
    return folder


@pytest.fixture(autouse=True)
def importer(box, tmp_path):
    """The importer's Python, set up (setup_takeout_env.sh), in a test folder."""
    box.m.storage.state_dir = str(tmp_path / "state")
    python = tmp_path / "state" / "takeout-venv" / "bin" / "python3"
    python.parent.mkdir(parents=True)
    python.write_text("")
    return python


@pytest.fixture(autouse=True)
def space(monkeypatch):
    """1 TB free on every tier, unless a test says otherwise."""
    monkeypatch.setattr(
        diskutil, "usage", lambda vol: diskutil.Usage(2 * 10**12, 10**12)
    )


def work(box) -> Path:
    return Path(box.m.storage.tiers[box.m.photos.tier].mount) / (
        box.m.photos.takeout_work_dir
    )


def refused(res: dict, words: str) -> None:
    assert res["status"] == "fail" and res["data"].get("refused"), res
    assert words in res["summary"], res["summary"]


# --- the plan --------------------------------------------------------------------


def test_an_import_is_a_plan_that_binds_the_archives(box, source):
    res = tools.call("photos_import_takeout")
    assert res["status"] == "approval_required", res
    plan = res["data"]["plan"]
    assert plan["summary"].startswith("Import 2 Takeout archives (")
    assert plan["summary"].endswith(" GB) into Immich")
    steps = " ".join(plan["steps"])
    assert f"{work(box)}/extracted: only paths inside that folder" in steps
    assert "Upload " in steps and "one album per folder" in steps
    assert "the archives in" in steps and "are kept" in steps
    assert any("3 photos and videos in 2 folders" in e for e in plan["effects"])
    p = plans.get(res["plan_id"])
    assert [z[0] for z in p["bound"]["zips"]] == ["takeout-001.zip", "takeout-002.zip"]
    assert p["bound"]["upload"] is True and p["bound"]["album_mode"] == "folder"
    assert box.submitted == []  # nothing runs before approval


def test_without_uploading_it_only_processes(box, source):
    res = tools.call("photos_import_takeout", upload=False, album_mode="none")
    plan = res["data"]["plan"]
    assert plan["summary"].endswith("without uploading")
    assert any(s.startswith("Upload nothing") for s in plan["steps"])


def test_an_approved_import_runs_the_job_script(box, source):
    res = tools.call("photos_import_takeout", upload=False, album_mode="none")
    plans.decide(res["plan_id"], True, "cli")
    run = tools.call("plan_execute", plan_id=res["plan_id"])
    assert run["status"] == "pending", run
    (job,) = box.submitted
    assert job["kind"] == "photos_import_takeout" and job["lock"] == "immich"
    assert job["argv"][1].endswith("scripts/takeout/import_takeout_job.sh")
    assert job["argv"][2:] == [
        "--source",
        str(Path(source).resolve()),
        "--work",
        str(work(box)),
        "--skip-upload",
        "--no-albums",
    ]
    assert "zips" not in job["args"] and job["args"]["archives"] == 2


def test_an_archive_changed_after_approval_stops_the_plan(box, source):
    res = tools.call("photos_import_takeout")
    plans.decide(res["plan_id"], True, "cli")
    archive(source, "takeout-003.zip", {f"{PHOTOS}/New/IMG_9.jpg": b"n"})
    run = tools.call("plan_execute", plan_id=res["plan_id"])
    assert run["status"] == "fail" and "changed since it was approved" in run["summary"]
    assert box.submitted == []


# --- guards ------------------------------------------------------------------------


def test_no_archives_is_refused(box):
    refused(tools.call("photos_import_takeout"), "isn't a folder on a mounted")
    folder = Path(box.m.storage.tiers["faststore"].mount) / "empty"
    folder.mkdir()
    refused(
        tools.call("photos_import_takeout", source_path=str(folder)),
        "no takeout-*.zip files",
    )


def test_an_entry_outside_the_folder_is_refused(box, source):
    archive(source, "takeout-009.zip", {"../../escape.txt": b"x"})
    refused(tools.call("photos_import_takeout"), "can't be imported safely")


def test_a_source_off_the_tiers_is_refused_even_through_a_link(box, source, tmp_path):
    outside = tmp_path / "elsewhere"
    archive(outside, "takeout-001.zip", {f"{PHOTOS}/A/IMG.jpg": b"x"})
    refused(
        tools.call("photos_import_takeout", source_path=str(outside)),
        "isn't a folder on a mounted storage tier",
    )
    link = source.parent / "linked"
    link.symlink_to(outside)
    refused(
        tools.call("photos_import_takeout", source_path=str(link)),
        "isn't a folder on a mounted storage tier",
    )


def test_a_previous_imports_files_are_never_overwritten(box, source):
    (work(box) / "processed").mkdir(parents=True)
    refused(tools.call("photos_import_takeout"), "holds a previous import's files")


def test_not_enough_space_is_refused(box, source, monkeypatch):
    monkeypatch.setattr(diskutil, "usage", lambda vol: diskutil.Usage(10**12, 10_000))
    refused(tools.call("photos_import_takeout"), "the import needs about")


def test_the_importer_must_be_set_up_first(box, source, importer):
    importer.unlink()
    res = tools.call("photos_import_takeout")
    refused(res, "the importer's Python isn't set up")
    assert any("setup_takeout_env.sh" in h for h in res["hints"])


def test_uploading_needs_an_api_key_and_processing_doesnt(box, source, monkeypatch):
    monkeypatch.delenv(secrets.env_name("immich_api_key"))
    secrets.forget_cache()
    refused(tools.call("photos_import_takeout"), "needs an Immich API key")
    res = tools.call("photos_import_takeout", upload=False)
    assert res["status"] == "approval_required"


def test_faststore_must_be_mounted(box, source):
    box.unmount("faststore")
    refused(tools.call("photos_import_takeout", upload=False), "must be mounted")


def test_an_unknown_album_mode_is_an_error(box, source):
    res = tools.call("photos_import_takeout", album_mode="everything")
    assert res["status"] == "error"


# --- what the job may run ---------------------------------------------------------


@pytest.mark.parametrize(
    "tail, ok",
    [
        ([], True),
        (["--skip-upload"], True),
        (["--skip-upload", "--no-albums"], True),
        (["--skip-upload", "--skip-upload"], False),
        (["--api-key", "x"], False),
        (["--delete-everything"], False),
    ],
)
def test_the_job_script_takes_only_its_own_arguments(box, source, tail, ok):
    script = str(hexec.REPO / "scripts" / "takeout" / "import_takeout_job.sh")
    argv = ["bash", script, "--source", str(source), "--work", str(work(box)), *tail]
    assert allowed(argv) is ok


@pytest.mark.parametrize(
    "src, wk",
    [
        ("relative/folder", None),
        ("{mount}/../escape", None),
        ("/tmp/not-a-tier", None),
        (None, "/tmp/other-work"),
    ],
)
def test_the_job_script_takes_only_tier_folders(box, source, src, wk):
    mount = box.m.storage.tiers["faststore"].mount
    script = str(hexec.REPO / "scripts" / "takeout" / "import_takeout_job.sh")
    argv = [
        "bash",
        script,
        "--source",
        (src or str(source)).format(mount=mount),
        "--work",
        wk or str(work(box)),
    ]
    assert allowed(argv) is False


# --- the scan ------------------------------------------------------------------------


def test_the_scan_reads_only_the_zips_directories(source):
    found = takeout.scan(source)
    assert found.zips == [
        ["takeout-001.zip", (source / "takeout-001.zip").stat().st_size],
        ["takeout-002.zip", (source / "takeout-002.zip").stat().st_size],
    ]
    assert found.uncompressed == 1000 + 2 + 3000 + 500
    assert (found.media, found.albums) == (3, 2)
    assert not found.unsafe and not found.unreadable
    assert sorted(p.name for p in source.iterdir()) == [
        "takeout-001.zip",
        "takeout-002.zip",
    ]  # nothing extracted


@pytest.mark.parametrize(
    "name, ok",
    [
        ("Takeout/Google Photos/A/IMG.jpg", True),
        ("../x", False),
        ("a/../../x", False),
        ("/etc/passwd", False),
        ("C:/x", False),
        ("a\\..\\x", False),
        ("", False),
    ],
)
def test_safe_member(name, ok):
    assert takeout.safe_member(name) is ok
