"""enhanced_takeout_import.py: log location and metadata on a synthetic Takeout zip.

Skipped unless the importer's dependencies (piexif, Pillow, ffmpeg-python) are installed
"""

import importlib
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

piexif = pytest.importorskip("piexif")
pytest.importorskip("ffmpeg")
Image = pytest.importorskip("PIL.Image")

REPO_ROOT = Path(__file__).parent.parent.parent
SCRIPT = REPO_ROOT / "scripts" / "takeout" / "enhanced_takeout_import.py"
sys.path.insert(0, str(SCRIPT.parent))


def _jpeg():
    buf = io.BytesIO()
    Image.new("RGB", (32, 24), "orange").save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def takeout(tmp_path):
    src = tmp_path / "takeout"
    src.mkdir()
    meta = {
        "photoTakenTime": {"timestamp": "1703764800"},
        "geoData": {"latitude": 15.2993, "longitude": 74.124, "altitude": 10.0},
    }
    root = "Takeout/Google Photos/Trip 2024"
    with zipfile.ZipFile(src / "takeout-001.zip", "w") as z:
        z.writestr(f"{root}/IMG_0001.jpg", _jpeg())
        z.writestr(f"{root}/IMG_0001.jpg.supplemental-metadata.json", json.dumps(meta))
    return src


def test_import_does_not_create_a_log_in_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    sys.modules.pop("enhanced_takeout_import", None)
    importlib.import_module("enhanced_takeout_import")
    assert list(tmp_path.iterdir()) == []


def test_default_log_file_honors_env(monkeypatch, tmp_path):
    module = importlib.import_module("enhanced_takeout_import")
    monkeypatch.setenv("TAKEOUT_LOG_FILE", str(tmp_path / "x.log"))
    assert module.default_log_file() == tmp_path / "x.log"


def test_default_log_file_falls_back_to_library_logs(monkeypatch, tmp_path):
    module = importlib.import_module("enhanced_takeout_import")
    monkeypatch.delenv("TAKEOUT_LOG_FILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(module.os, "access", lambda *a: False)
    path = module.default_log_file()
    assert path.parent == tmp_path / "Library" / "Logs" / "homelab" / "takeout"


def test_processes_takeout_with_metadata_and_logs_where_told(takeout, tmp_path):
    out, log, cwd = tmp_path / "out", tmp_path / "logs" / "import.log", tmp_path / "cwd"
    cwd.mkdir()
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "-i", str(takeout), "-o", str(out)]
        + ["--skip-upload", "--log-file", str(log)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert log.exists() and "Processing complete" in log.read_text()
    assert list(cwd.iterdir()) == []

    exif = piexif.load(str(out / "processed" / "Trip 2024" / "IMG_0001.jpg"))
    taken = exif["Exif"][piexif.ExifIFD.DateTimeOriginal].decode()
    assert taken == "2023:12:28 12:00:00"
    assert exif["GPS"][piexif.GPSIFD.GPSLatitudeRef] == b"N"


def test_default_log_file_skips_a_log_root_whose_volume_isnt_mounted(
    monkeypatch, tmp_path
):
    """An empty mount-point folder isn't the volume (D22): use ~/Library/Logs."""
    module = importlib.import_module("enhanced_takeout_import")
    monkeypatch.delenv("TAKEOUT_LOG_FILE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOMELAB_LOG_ROOT", "/Volumes/warmstore/logs")
    monkeypatch.setattr(module.os.path, "ismount", lambda p: False)
    monkeypatch.setattr(module.os, "access", lambda *a: True)
    path = module.default_log_file()
    assert path.parent == tmp_path / "Library" / "Logs" / "homelab" / "takeout"


def test_default_log_file_uses_the_manifests_log_root(monkeypatch, tmp_path):
    module = importlib.import_module("enhanced_takeout_import")
    monkeypatch.delenv("TAKEOUT_LOG_FILE", raising=False)
    (tmp_path / "logs").mkdir()
    monkeypatch.setenv("HOMELAB_LOG_ROOT", str(tmp_path / "logs"))
    assert module.default_log_file().parent == tmp_path / "logs" / "takeout"


def _run(takeout, tmp_path, *extra, env=None):
    out, log = tmp_path / "out", tmp_path / "logs" / "import.log"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "-i", str(takeout), "-o", str(out)]
        + ["--log-file", str(log), *extra],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    return result, out


def test_job_mode_reports_progress_and_removes_the_extracted_copy(takeout, tmp_path):
    """As photos_import_takeout's job runs it: status lines, and only the
    processed copy left (the archives untouched)."""
    result, out = _run(
        takeout, tmp_path, "--skip-upload", "--progress", "--remove-extracted"
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert "::stage extract" in lines and "::stage process" in lines
    assert lines.index("::stage extract") < lines.index("::stage process")
    assert "::progress 40" in lines and "::progress 100" in lines
    res = json.loads(next(x for x in lines if x.startswith("::result "))[9:])
    assert res["processed"] == str(out / "processed") and res["uploaded"] is False
    assert res["processed_images"] == 1
    assert not (out / "extracted").exists()
    assert (out / "processed" / "Trip 2024" / "IMG_0001.jpg").exists()
    assert sorted(p.name for p in takeout.iterdir()) == ["takeout-001.zip"]


def test_an_entry_outside_the_folder_is_never_written(takeout, tmp_path):
    with zipfile.ZipFile(takeout / "takeout-002.zip", "w") as z:
        z.writestr("../../escape.txt", "x")
    result, out = _run(takeout, tmp_path, "--skip-upload", "--progress")
    assert result.returncode == 0, result.stderr
    assert not any(tmp_path.rglob("escape.txt"))
    res = json.loads(
        next(x for x in result.stdout.splitlines() if x.startswith("::result "))[9:]
    )
    assert res["errors"] >= 1


def test_an_upload_that_cant_happen_fails_the_run(takeout, tmp_path):
    """It used to log and exit 0, so a job would report done with nothing
    uploaded. The key comes from IMMICH_API_KEY, never the command line."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "IMMICH_API_KEY": "k-123"}
    result, _ = _run(
        takeout,
        tmp_path,
        "--immich-server",
        "http://localhost:1",
        "--progress",
        env=env,
    )
    assert result.returncode == 1
    assert "immich-go not found" in result.stderr
    assert "k-123" not in result.stdout + result.stderr


def test_dates_are_right_for_every_kind_of_file(tmp_path):
    """D20: a JPEG without a date gets Google's time in UTC marked +00:00; a
    camera's own (local) date is kept; a PNG is copied, not counted as an
    error; and every file's modification time is when it was taken."""
    src = tmp_path / "takeout"
    src.mkdir()
    root = "Takeout/Google Photos/Dates"
    taken = 1703764800  # 2023-12-28 12:00:00 UTC
    meta = json.dumps({"photoTakenTime": {"timestamp": str(taken)}})
    camera_exif = piexif.dump(
        {
            "0th": {},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: b"2023:12:28 17:30:00"},
            "GPS": {},
            "1st": {},
            "thumbnail": None,
        }
    )
    camera, png = io.BytesIO(), io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(camera, "JPEG", exif=camera_exif)
    Image.new("RGB", (8, 8), "green").save(png, "PNG")
    with zipfile.ZipFile(src / "takeout-001.zip", "w") as z:
        for name, data in (
            ("plain.jpg", _jpeg()),
            ("camera.jpg", camera.getvalue()),
            ("shot.png", png.getvalue()),
        ):
            z.writestr(f"{root}/{name}", data)
            z.writestr(f"{root}/{name}.supplemental-metadata.json", meta)

    result, out = _run(src, tmp_path, "--skip-upload", "--progress")
    assert result.returncode == 0, result.stderr
    done = out / "processed" / "Dates"

    plain = piexif.load(str(done / "plain.jpg"))["Exif"]
    assert plain[piexif.ExifIFD.DateTimeOriginal] == b"2023:12:28 12:00:00"
    assert plain[36881] == b"+00:00"  # OffsetTimeOriginal: it's UTC
    kept = piexif.load(str(done / "camera.jpg"))["Exif"]
    assert kept[piexif.ExifIFD.DateTimeOriginal] == b"2023:12:28 17:30:00"
    assert 36881 not in kept
    for name in ("plain.jpg", "camera.jpg", "shot.png"):
        assert int((done / name).stat().st_mtime) == taken, name

    res = json.loads(
        next(x for x in result.stdout.splitlines() if x.startswith("::result "))[9:]
    )
    assert res["errors"] == 0 and res["processed_images"] == 3
    assert res["dated_by_file_time"] == 1
