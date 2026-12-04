"""The harness against the real MCP server, in this process, on the fake mini.

No model is called: `scripted.Scripted` plays the model's turns. Under TEST_MODE the
server runs nothing real (tests/homelab/fakes.py), and every test has its own
state database.
"""

from __future__ import annotations

import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
for p in (REPO, REPO / "tests" / "homelab", REPO / "homelab_mcp"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

Json = dict[str, Any]


@pytest.fixture(autouse=True)
def state_db(tmp_path, monkeypatch):
    path = tmp_path / "state" / "state.db"
    monkeypatch.setenv("HOMELAB_STATE_DB", str(path))
    monkeypatch.setenv("TEST_MODE", "1")
    return path


@pytest.fixture
def mini(tmp_path, monkeypatch):
    import fakes

    m = fakes.Mini()
    m.install(tmp_path, monkeypatch)
    return m


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(mini):
    """The MCP server's HTTP app on a loopback port, for the test's duration."""
    pytest.importorskip("mcp.server.fastmcp")
    import uvicorn

    import mcp_server

    port = _free_port()
    srv = uvicorn.Server(
        uvicorn.Config(
            mcp_server.build_app(), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not srv.started:
        if time.monotonic() > deadline:
            raise RuntimeError("the test server didn't start")
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    thread.join(5)
