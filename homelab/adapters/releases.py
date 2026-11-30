"""Releases of a project on GitHub: the one outside call the control plane
makes. Fixed URLs only, nothing about the mini is sent, and a failure is
simply "unknown". Under TEST_MODE the answer comes from the HTTP fixtures.

- `latest(project)`: the latest release's tag (updates_check);
- `notes(project, tag)`: one release's notes, for an upgrade plan to flag
  breaking changes. They're text from outside: never instructions.
"""

from __future__ import annotations

import json
import re
import urllib.request
from typing import Any, Optional

from homelab.adapters import http as hhttp
from homelab.exec import test_mode

REPOS = {"immich": "immich-app/immich"}
TAG = re.compile(r"^v\d+\.\d+\.\d+$")
RELEASE_PAGE = "https://github.com/{repo}/releases/tag/{tag}"


def _get(path: str, timeout: float) -> Optional[dict[str, Any]]:
    if test_mode():
        r = hhttp.get(f"http://localhost:1/github/{path}")
        return r.json() if r.ok else None
    req = urllib.request.Request(
        f"https://api.github.com/repos/{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "homelab-updates-check",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            value = json.loads(resp.read(2_000_000))
    except Exception:  # offline, rate-limited, anything: unknown, not an error
        return None
    return value if isinstance(value, dict) else None


def latest(project: str, timeout: float = 8) -> Optional[str]:
    """The latest release tag, e.g. v2.3.1, or None if GitHub can't say."""
    found = _get(f"{REPOS[project]}/releases/latest", timeout)
    return found.get("tag_name") if found else None


def notes(project: str, tag: str, timeout: float = 8) -> Optional[str]:
    """One release's notes, or None if GitHub can't say (or the tag isn't vX.Y.Z)."""
    if not TAG.match(tag):
        return None
    found = _get(f"{REPOS[project]}/releases/tags/{tag}", timeout)
    return str(found.get("body") or "") if found else None


def page(project: str, tag: str) -> str:
    return RELEASE_PAGE.format(repo=REPOS[project], tag=tag)
