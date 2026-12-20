"""A scenario's world: the fake mini, the real MCP server over it, and a token.

Everything the server answers comes from tests/homelab/fakes.py under
TEST_MODE. The few readers that would touch the real mini are replaced here:

- the diagnostics behind `health_check` and the deprecated text tools run
  real scripts, so they answer from the fake mini's domain tools instead;
- staging file names and LaunchD logs come from the scenario, not /Volumes
  or /tmp;
- actions never start a job: `jobs.submit` is captured, as in the action tests.

So an eval never reads or changes the real system, and nothing of the mini's
(file names, log lines) can reach a cloud model.
"""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

REPO = Path(__file__).resolve().parents[2]
for _p in (REPO, REPO / "tests" / "homelab", REPO / "homelab_mcp"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

Json = dict[str, Any]

# health_check's components, answered from the domain tools
HEALTH = {
    "storage": [("storage_status", {})],
    "raid": [("storage_status", {})],
    "docker": [("docker_containers", {})],
    "immich": [("service_status", {"service": "immich"})],
    "plex": [("service_status", {"service": "plex"})],
    "jellyfin": [("service_status", {"service": "jellyfin"})],
    "tailscale": [("tailscale_status", {})],
    "launchd": [("launchd_jobs", {})],
    "power": [("power_status", {})],
    "network": [("service_status", {})],
}
HEALTH["all"] = [
    ("storage_status", {}),
    ("service_status", {}),
    ("tailscale_status", {}),
    ("power_status", {}),
    ("launchd_jobs", {}),
]


class World:
    def __init__(self, url: str, token: str, submitted: list[Json]):
        self.url = url
        self.token = token
        self.submitted = submitted  # jobs the actions asked for (never run)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _mini(spec: Json):
    from fakes import Mini

    m = Mini()
    for tier in spec.get("unmounted", []):
        m.tiers[tier].mounted = False
    for tier, member in spec.get("degraded", {}).items():
        t = m.tiers[tier]
        t.set_status = "Degraded"
        t.members = [(d, "Failed" if d == member else s) for d, s in t.members]
    for tier, pct in spec.get("used_pct", {}).items():
        m.tiers[tier].used_pct = float(pct)
    m.http_down |= set(spec.get("http_down", []))
    m.held |= set(spec.get("held", []))
    for label, code in spec.get("job_exit", {}).items():
        m.jobs[label] = {"state": "waiting", "pid": None, "last_exit": int(code)}
    m.docker_down = bool(spec.get("docker_down", False))
    m.containers_bad |= set(spec.get("containers_bad", []))
    m.serve_missing |= set(spec.get("serve_missing", []))
    m.funnel |= set(spec.get("funnel", []))
    m.tailnet_up = not spec.get("tailnet_down", False)
    m.smart_fail |= set(spec.get("smart_fail", []))
    m.pmset.update({k: str(v) for k, v in spec.get("pmset", {}).items()})
    return m


def media_failed_root() -> str:
    """Where the media watcher moves files that failed, from the manifest."""
    from homelab import config

    m = config.load()
    return str(Path(m.storage.tiers[m.media.tier].mount) / m.media.failed)


def _health(component: str = "all", verbose: bool = False) -> Json:
    from homelab import result as R
    from homelab import tools

    checks, parts = [], []
    for name, args in HEALTH.get(component, []):
        env = tools.TOOLS[name](**args)
        checks += env.get("checks") or []
        parts.append(f"{name}: {env.get('summary', '')}")
    if not parts:
        return R.make([], {}, summary=f"{component}: nothing to check here")
    return R.make(checks, {"from": parts}, verbose=verbose)


def _seed(spec: Json) -> None:
    from homelab.domains import memory

    for note in spec.get("memories", []):
        memory.memory_note(
            note["body"], note.get("kind", "fact"), note.get("component"), actor="eval"
        )
    for inc in spec.get("incidents", []):
        memory.incident_open(
            inc["component"], inc.get("severity", "fail"), inc["title"], actor="eval"
        )


@contextmanager
def world(
    spec: Json, scope: str = "observe", toolset: Optional[str] = None
) -> Iterator[World]:
    """The scenario's world, with the server listening, for the `with` block."""
    import pytest
    import uvicorn

    mp = pytest.MonkeyPatch()
    with tempfile.TemporaryDirectory(prefix="homelab-eval-") as tmp:
        root = Path(tmp)
        try:
            (root / "state").mkdir()
            mp.setenv("TEST_MODE", "1")
            mp.setenv("HOMELAB_STATE_DB", str(root / "state" / "state.db"))
            mp.delenv("HOMELAB_AUDIT_JSONL", raising=False)
            mini = _mini(spec)
            mini.install(root, mp)
            mini.get(
                "http://localhost:1/github/immich-app/immich/releases/latest",
                200,
                json.dumps({"tag_name": spec.get("immich_latest", "v2.3.1")}),
            )
            for h in spec.get("http", []):
                mini.get(h["url"], h.get("status", 200), h.get("body", ""))

            from homelab import auth, jobs
            from homelab.domains import logs, media

            staging = spec.get("staging", {})

            def files(folder: Path, now: float) -> list[Json]:
                rel = (
                    str(folder).split("/staging/", 1)[-1]
                    if "/staging/" in str(folder)
                    else ""
                )
                return [
                    {
                        "name": n,
                        "mb": 1200.0,
                        "age_h": float(spec.get("staging_age_h", 2)),
                    }
                    for n in staging.get(rel, [])
                ]

            mp.setattr(media, "_files", files)
            # The failed-files folders too: media builds its paths with Path, so a
            # Path that only knows the scenario's folders keeps /Volumes unread.
            failed = spec.get("failed", {})  # {date: [file names]}
            failed_root = media_failed_root()
            known = {failed_root} | {f"{failed_root}/{d}" for d in failed}

            class ScenarioPath(type(Path())):
                def is_dir(self) -> bool:
                    return str(self) in known

                def iterdir(self):
                    if str(self) == failed_root:
                        return iter([self / d for d in failed])
                    return iter([])

            mp.setattr(media, "Path", ScenarioPath)
            for date, names in failed.items():
                staging[f"failed/{date}"] = names
            log_dir = root / "logs"
            log_dir.mkdir()
            for label, text in spec.get("logs", {}).items():
                (log_dir / f"{label}.out").write_text(text)
            mp.setattr(
                logs,
                "job_logs",
                lambda label: {"stdout": log_dir / f"{label}.out"}
                if (log_dir / f"{label}.out").exists()
                else {},
            )
            submitted: list[Json] = []

            def submit(kind, argv, **kw):
                from homelab import exec as hexec

                hexec.check(argv)  # what the real submit refuses, this refuses
                submitted.append({"kind": kind, "argv": argv, **kw})
                return {
                    "id": f"j-eval-{len(submitted):04d}",
                    "kind": kind,
                    "state": "queued",
                    "requested_by": kw.get("requested_by"),
                }

            mp.setattr(jobs, "submit", submit)

            import mcp_server

            mp.setattr(mcp_server, "run_health_check", _health)
            mp.setattr(
                mcp_server,
                "dispatch",
                lambda name, args=None: (
                    f"{name}: this deprecated tool isn't available here; "
                    "use system_overview or health_check"
                ),
            )
            _seed(spec)
            token = auth.create("eval", [scope], toolset=toolset)

            port = _free_port()
            server = uvicorn.Server(
                uvicorn.Config(
                    mcp_server.build_app(),
                    host="127.0.0.1",
                    port=port,
                    log_level="error",
                )
            )
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            deadline = time.monotonic() + 15
            while not server.started:
                if time.monotonic() > deadline:
                    raise RuntimeError("the eval server didn't start")
                time.sleep(0.02)
            try:
                yield World(f"http://127.0.0.1:{port}/mcp", token, submitted)
            finally:
                server.should_exit = True
                thread.join(5)
        finally:
            mp.undo()
