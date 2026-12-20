"""Releases of a project on GitHub: the one outside call the control plane
makes. Fixed URLs only, nothing about the mini is sent, and a failure is
simply "unknown". Under TEST_MODE the answer comes from the HTTP fixtures.

- `latest(project)`: the latest release's tag (updates_check);
- `tags(project)`: the recent releases' tags, newest first, without drafts or
  prereleases (the daily update offer picks the newest in the running major);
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
PER_PAGE = 50


def _fetch(path: str, timeout: float) -> Any:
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
    return value


def _get(path: str, timeout: float) -> Optional[dict[str, Any]]:
    value = _fetch(path, timeout)
    return value if isinstance(value, dict) else None


def latest(project: str, timeout: float = 8) -> Optional[str]:
    """The latest release tag, e.g. v2.3.1, or None if GitHub can't say."""
    found = _get(f"{REPOS[project]}/releases/latest", timeout)
    return found.get("tag_name") if found else None


def tags(project: str, timeout: float = 8) -> Optional[list[str]]:
    """The recent releases' tags (vX.Y.Z), newest first, without drafts or
    prereleases; None if GitHub can't say."""
    found = _fetch(f"{REPOS[project]}/releases?per_page={PER_PAGE}", timeout)
    if not isinstance(found, list):
        return None
    return [
        str(r["tag_name"])
        for r in found
        if isinstance(r, dict)
        and not r.get("draft")
        and not r.get("prerelease")
        and TAG.match(str(r.get("tag_name") or ""))
    ]


def notes(project: str, tag: str, timeout: float = 8) -> Optional[str]:
    """One release's notes, or None if GitHub can't say (or the tag isn't vX.Y.Z)."""
    if not TAG.match(tag):
        return None
    found = _get(f"{REPOS[project]}/releases/tags/{tag}", timeout)
    return str(found.get("body") or "") if found else None


def page(project: str, tag: str) -> str:
    return RELEASE_PAGE.format(repo=REPOS[project], tag=tag)
