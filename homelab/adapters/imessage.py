"""iMessage from the mini's Messages app: how the server texts you a plan.

`send(to, text)` runs send_imessage.applescript through exec.py, with the
recipient and the text as arguments. exec.py allows that one script and
nothing else for osascript. No tool takes a recipient or a text: the
recipient is the Keychain's `imessage_to` (homelab/notify.py), and the text
is written by the server.

Messages must be signed in to iMessage on the mini. The first text from a
program (Terminal for `homelab notify test`, python3.11 for the MCP server
under LaunchD) asks on the mini's screen to let it control Messages: until
that's allowed, osascript fails with -1743.
"""

from __future__ import annotations

import re
from pathlib import Path

from homelab import exec as hexec

SCRIPT = Path(__file__).resolve().with_name("send_imessage.applescript")
# A phone number in international form, or an email address (an Apple ID)
RECIPIENT = re.compile(r"^(\+[1-9][0-9]{6,14}|[^@\s\"\\]+@[^@\s\"\\]+\.[A-Za-z]{2,})$")
MAX_TEXT = 1000


def valid_recipient(to: str) -> bool:
    return bool(RECIPIENT.match(to or ""))


def why_failed(r: hexec.ExecResult) -> str:
    text = (r.stderr or r.stdout or "").strip()
    if r.timed_out:
        return (
            "Messages didn't answer in time: it may be waiting for you to allow "
            "control of Messages on the mini's screen"
        )
    if "-1743" in text or "not authorized" in text.lower():
        return (
            "not allowed to control Messages: allow it in System Settings > "
            "Privacy & Security > Automation on the mini"
        )
    if r.rc == 127:
        return "osascript isn't installed"
    return (text.splitlines() or [f"osascript exited {r.rc}"])[-1][:200]


def send(to: str, text: str, timeout: float = 20) -> hexec.ExecResult:
    """Text `to` over iMessage. Never raises for a failed send: check `.ok`."""
    return hexec.run(["osascript", str(SCRIPT), to, text[:MAX_TEXT]], timeout=timeout)
