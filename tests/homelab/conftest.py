"""Every homelab test gets its own state database: never the mini's real one.

`box` is the fake mini for tests of actions and changes: tiers under tmp_path,
commands and HTTP answers as fixtures, and job submission captured, never run.
"""

import json
from pathlib import Path

import pytest
from fakes import Mini

from homelab import config, jobs
from homelab import exec as hexec
from homelab.adapters import diskutil, launchd
from homelab.adapters import http as hhttp


@pytest.fixture(autouse=True)
def state_db(tmp_path, monkeypatch):
    path = tmp_path / "state" / "state.db"
    monkeypatch.setenv("HOMELAB_STATE_DB", str(path))
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")
    real = config.load()
    m = real.model_copy(deep=True)
    mounted = {}
    real_mounts = {name: tier.mount for name, tier in m.storage.tiers.items()}
    for name, tier in m.storage.tiers.items():
        tier.mount = str(tmp_path / "vol" / name)
        Path(tier.mount).mkdir(parents=True)
        mounted[tier.mount] = True
    if m.storage.backup_root:  # never the real /Volumes
        for name, mount in real_mounts.items():
            if m.storage.backup_root.startswith(mount + "/"):
                rest = m.storage.backup_root[len(mount) + 1 :]
                m.storage.backup_root = str(tmp_path / "vol" / name / rest)
    monkeypatch.setattr(config, "load", lambda *a, **k: m)

    def volume(mount):
        if not mounted.get(mount):
            return None
        return diskutil.Volume(mount=mount, name="v", device="disk9s1", fs="apfs")

    mini = Mini()
    mini.install(tmp_path, monkeypatch)
    monkeypatch.setattr(diskutil, "volume", volume)
    submitted = []

    def submit(kind, argv, **kw):
        hexec.check(argv)  # what the real submit refuses, this refuses
        submitted.append({"kind": kind, "argv": argv, **kw})
        return {
            "id": f"j-20261127-000000-{len(submitted):04x}",
            "kind": kind,
            "state": "queued",
            "progress": None,
            "stage": None,
            "requested_by": kw.get("requested_by"),
            "created_at": "2026-11-27T00:00:00Z",
            "started_at": None,
            "ended_at": None,
            "exit_code": None,
            "error": None,
        }

    monkeypatch.setattr(jobs, "submit", submit)
    hexec.RECORDED.calls.clear()
    b = type("Box", (), {})()
    b.m, b.mini, b.mounted, b.submitted, b.tmp = m, mini, mounted, submitted, tmp_path
    b.media_root = Path(m.storage.tiers[m.media.tier].mount)

    def unmount(tier):
        mounted[m.storage.tiers[tier].mount] = False

    def http(method, url, status, body=None):
        rec = {"status": status}
        if body is not None:
            rec["json"] = body
        key = hhttp.fixture_key(method, url)
        (tmp_path / "http" / f"{key}.json").write_text(json.dumps(rec))

    b.unmount, b.http = unmount, http
    return b
