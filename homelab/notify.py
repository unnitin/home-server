"""Texting you a plan to approve, over iMessage (docs/mcp-refactor/05).

When a T2 tool makes a plan, `text_plan(plan)` sends it to the recipient with
a 6-digit code for that plan and a link to the server's approval page:

    Home server: approve "Stop plex"?
    https :32400 on the tailnet stops answering
    It stays stopped until service_start(service='plex') or the mini restarts …
    Code 482913, until 10:30.
    https://<mini>.<tailnet>.ts.net:8765/approve/p-20261129-101500-ab12?c=482913

The code goes to your phone and nowhere else: not into the tool's result, not
into the audit log, and only its hash into the state database. So the model
that asked can't approve its own plan, and neither can any other client.

Both settings live in the login Keychain, set with `homelab notify setup`:
- `imessage_to`: the phone number or Apple ID email that gets the texts;
- `approval_url`: the server's tailnet address for the link
  (https://<mini>.<tailnet>.ts.net:8765). Without it, the text has the code only.
No tool reads or changes either. A failed text never fails the plan: it can
still be approved on the mini (`homelab plan approve`).

`note(body)` texts something that isn't a plan, written by the server's own code
(the daily update offer: a new major version, how an approved upgrade went;
homelab/alerts.py: a storage tier starting or stopping failing).
It never carries a code, and no tool calls it.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional
from urllib.parse import quote

from homelab import exec as hexec
from homelab import plans, secrets
from homelab.adapters import imessage

RECIPIENT = "imessage_to"
APPROVAL_URL = "approval_url"
# The link only ever points at this server on the tailnet.
URL = re.compile(r"^https://[a-z0-9-]+(\.[a-z0-9-]+)*\.ts\.net(:\d{1,5})?$")


def _setting(name: str) -> Optional[str]:
    try:
        return secrets.get(name, fresh=True)
    except (hexec.ExecError, ValueError):
        return None


def recipient() -> Optional[str]:
    to = _setting(RECIPIENT)
    return to if to and imessage.valid_recipient(to) else None


def approval_url() -> Optional[str]:
    url = (_setting(APPROVAL_URL) or "").rstrip("/")
    return url if URL.match(url) else None


def link(plan_id: str, code: str, base: Optional[str] = None) -> Optional[str]:
    base = base or approval_url()
    if not base:
        return None
    return f"{base}/approve/{quote(plan_id)}?c={code}"


def local_clock(ts: str) -> str:
    """'2026-11-29T10:30:00Z' as the mini's local time, '10:30'."""
    try:
        when = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts
    return when.astimezone().strftime("%H:%M")


def text(p: dict[str, Any], code: str, url: Optional[str]) -> str:
    lines = [f'Home server: approve "{p["summary"]}"?']
    lines += [str(e) for e in (p.get("effects") or [])[:2]]
    lines.append(f"Code {code}, until {local_clock(p['expires_at'])}.")
    lines.append(url or f"Type the code into the harness. Plan {p['id']}.")
    return "\n".join(lines)[: imessage.MAX_TEXT]


def text_plan(p: dict[str, Any]) -> dict[str, Any]:
    """Text a new plan with its code. Returns {"texted": bool, "why": str}."""
    to = recipient()
    if not to:
        plans.set_code(p["id"], None, "no recipient: homelab notify setup")
        return {"texted": False, "why": "no recipient is set"}
    code = plans.new_code()
    try:
        r = imessage.send(to, text(p, code, link(p["id"], code)))
        why = "" if r.ok else imessage.why_failed(r)
    except hexec.ExecError as err:
        why = str(err)[:200]
    # The code is kept even when the send failed: a text can arrive late.
    plans.set_code(p["id"], code, "imessage" if not why else f"failed: {why}")
    return {"texted": not why, "why": why}


def note(body: str) -> dict[str, Any]:
    """Text the recipient a line from the server itself. {"texted", "why"}."""
    to = recipient()
    if not to:
        return {"texted": False, "why": "no recipient is set"}
    try:
        r = imessage.send(to, f"Home server: {body}"[: imessage.MAX_TEXT])
    except hexec.ExecError as err:
        return {"texted": False, "why": str(err)[:200]}
    return {"texted": r.ok, "why": "" if r.ok else imessage.why_failed(r)}


def test_text() -> tuple[bool, str]:
    """For `homelab notify test`: one text, nothing to approve."""
    to = recipient()
    if not to:
        return False, "no recipient: run `python3 -m homelab notify setup` first"
    r = imessage.send(
        to,
        "Home server: a test. Approval texts for changes will come here, each "
        "with a code that works for that change only.",
    )
    return (True, "sent") if r.ok else (False, imessage.why_failed(r))
