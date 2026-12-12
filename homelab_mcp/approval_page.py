"""The approval page: /approve/<plan_id>, for the code texted with a plan.

When a T2 tool makes a plan, the server texts the person who approves a code
for it and a link here (homelab/notify.py). The code is what approves, not a
bearer token: a phone with nothing but Tailscale can use it, and no model
can, since no model ever sees the code. It isn't an MCP tool either, so it's
in no client's tool list.

    GET  /approve/<id>?c=<code>   the plan, with Approve and Reject buttons
    POST /approve/<id>            the page's form: c=<code>&decision=approve|reject,
                                  or JSON {"code", "decision", "via"} (the harness),
                                  which gets JSON back

A wrong code counts against the plan, and the fifth rejects it
(plans.check_code). Approving doesn't run anything: whoever asked runs the
plan with plan_execute, before it expires. The page sits behind HostGuard,
so a form posted from any other site is refused (403 for its Origin).

The server's access log keeps each request's path but never its query
(HideQuery, log_config): the page's address carries its code.
"""

from __future__ import annotations

import copy
import html
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import parse_qs

import anyio

from homelab import notify, plans

PREFIX = "/approve/"
PLAN_ID = re.compile(r"^p-\d{8}-\d{6}-[0-9a-f]{4}$")
MAX_BODY = 4096
VIA = {"harness", "page"}

HEADERS = [
    (b"cache-control", b"no-store"),
    # The code is in the link: no other site gets the page's address. Not
    # no-referrer: under it a browser posts the form with `Origin: null`, which
    # HostGuard refuses ("Invalid Origin header" on a phone, 2026-12-03).
    (b"referrer-policy", b"same-origin"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (
        b"content-security-policy",
        b"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        b"base-uri 'none'; frame-ancestors 'none'",
    ),
]

STYLE = """
:root { --bg:#f7f7f5; --fg:#1d1d1b; --muted:#5f5f5a; --card:#fff; --line:#deded9;
  --ok:#1f6f3f; --no:#9b2c2c; }
@media (prefers-color-scheme: dark) { :root { --bg:#161615; --fg:#ececea;
  --muted:#a3a39d; --card:#20201f; --line:#383836; --ok:#4fb27a; --no:#e07a7a; } }
body { margin:0; background:var(--bg); color:var(--fg);
  font:16px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
main { max-width:34rem; margin:0 auto; padding:24px 16px 40px; }
h1 { font-size:1.35rem; margin:0 0 4px; } .muted { color:var(--muted); }
section { background:var(--card); border:1px solid var(--line); border-radius:10px;
  padding:12px 16px; margin:14px 0; } h2 { font-size:.95rem; margin:0 0 6px; }
ul { margin:0; padding-left:1.2rem; } form { display:flex; gap:12px; margin-top:20px; }
button { flex:1; font:inherit; font-weight:600; padding:14px; border-radius:10px;
  border:1px solid var(--line); background:var(--card); color:var(--fg); }
button.ok { background:var(--ok); border-color:var(--ok); color:#fff; }
.done { font-size:1.1rem; font-weight:600; }
"""


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _page(title: str, body: str) -> bytes:
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        '<meta name=viewport content="width=device-width, initial-scale=1">'
        f"<title>{_e(title)}</title><style>{STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>"
    ).encode("utf-8")


def _items(title: str, items: list) -> str:
    if not items:
        return ""
    rows = "".join(f"<li>{_e(i)}</li>" for i in items)
    return f"<section><h2>{_e(title)}</h2><ul>{rows}</ul></section>"


def plan_page(p: dict[str, Any], code: str) -> bytes:
    until = notify.local_clock(p["expires_at"])
    body = (
        f"<h1>{_e(p['summary'])}?</h1>"
        f"<p class=muted>Plan {_e(p['id'])}, asked by {_e(p['requested_by'])}. "
        f"Approve before {_e(until)}. Nothing changes unless you approve.</p>"
        + _items("What it will do", p.get("steps") or [])
        + _items("What changes", p.get("effects") or [])
        + _items("To undo it", p.get("rollback") or [])
        + f'<form method=post action="{_e(PREFIX + p["id"])}">'
        f'<input type=hidden name=c value="{_e(code)}">'
        "<button name=decision value=reject>Reject</button>"
        "<button class=ok name=decision value=approve>Approve</button></form>"
    )
    return _page(f"Approve: {p['summary']}", body)


def decided_page(p: dict[str, Any]) -> bytes:
    if p["state"] == "approved":
        until = notify.local_clock(p["expires_at"])
        line = (
            "Approved. Nothing has run yet: whoever asked runs it before "
            f"{_e(until)}."
        )
    else:
        line = "Rejected. Nothing will change."
    body = (
        f"<h1>{_e(p['summary'])}</h1><p class=done>{line}</p>"
        f"<p class=muted>Plan {_e(p['id'])}.</p>"
    )
    return _page(p["summary"], body)


def error_page(message: str) -> bytes:
    return _page("Can't approve", f"<h1>Can't approve</h1><p>{_e(message)}</p>")


class Approvals:
    """ASGI middleware: /approve/... here, everything else to the MCP app."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith(PREFIX):
            return await self.app(scope, receive, send)
        status, ctype, body = await self.handle(scope, receive)
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", ctype), *HEADERS],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def handle(self, scope, receive) -> tuple[int, bytes, bytes]:
        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        method = scope.get("method", "GET")
        wants_json = "application/json" in headers.get("content-type", "") or (
            "application/json" in headers.get("accept", "")
        )

        def reply(status: int, page: bytes, data: dict) -> tuple[int, bytes, bytes]:
            if wants_json:
                return status, b"application/json", json.dumps(data).encode()
            return status, b"text/html; charset=utf-8", page

        def refuse(status: int, message: str) -> tuple[int, bytes, bytes]:
            return reply(status, error_page(message), {"ok": False, "error": message})

        plan_id = scope["path"][len(PREFIX) :]
        if not PLAN_ID.match(plan_id):
            return refuse(404, "There's no such plan.")
        if method == "GET":
            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            code = (query.get("c") or [""])[0]
            if not code:
                return refuse(400, "Open the link from the text: it has the code.")
            try:
                p = await anyio.to_thread.run_sync(plans.check_code, plan_id, code)
            except plans.PlanError as err:
                return refuse(403, str(err))
            return reply(200, plan_page(p, code), {"ok": True, "plan_id": p["id"]})
        if method != "POST":
            return refuse(405, "GET or POST only.")
        raw = await _body(receive)
        if raw is None:
            return refuse(413, "That request is too large.")
        fields = _fields(raw, wants_json)
        code, decision = str(fields.get("code") or ""), fields.get("decision")
        if decision not in ("approve", "reject"):
            return refuse(400, "decision is approve or reject.")
        via = fields.get("via") if fields.get("via") in VIA else "page"
        if wants_json and via == "page":
            via = "harness"
        login = headers.get("tailscale-user-login")
        by = f"text code via {via}" + (f" ({login[:80]})" if login else "")
        try:
            p = await anyio.to_thread.run_sync(
                lambda: plans.decide_with_code(plan_id, code, decision == "approve", by)
            )
        except plans.PlanError as err:
            return refuse(403, str(err))
        return reply(
            200,
            decided_page(p),
            {
                "ok": True,
                "plan_id": p["id"],
                "state": p["state"],
                "summary": p["summary"],
                "expires": p["expires_at"],
            },
        )


async def _body(receive) -> Optional[bytes]:
    chunks, size = [], 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunk = message.get("body", b"")
        size += len(chunk)
        if size > MAX_BODY:
            return None
        chunks.append(chunk)
        if not message.get("more_body"):
            break
    return b"".join(chunks)


def _fields(raw: bytes, as_json: bool) -> dict[str, Any]:
    if as_json:
        try:
            value = json.loads(raw or b"{}")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    form = parse_qs(raw.decode("utf-8", "replace"))
    return {
        "code": (form.get("c") or form.get("code") or [""])[0],
        "decision": (form.get("decision") or [""])[0],
        "via": "page",
    }


class HideQuery(logging.Filter):
    """Drops the query from uvicorn's access log: a page's address carries its
    code (`?c=...`), and no log ever gets a code. The path stays, so the log
    still says which plan's page was asked for and what it answered."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args  # (client, method, path with query, http version, status)
        if isinstance(args, tuple) and len(args) > 2 and isinstance(args[2], str):
            path, query, _ = args[2].partition("?")
            if query:
                record.args = args[:2] + (path + "?<hidden>",) + args[3:]
        return True


def log_config() -> dict[str, Any]:
    """uvicorn's own logging, with HideQuery on its access log's handler."""
    from uvicorn.config import LOGGING_CONFIG

    cfg = copy.deepcopy(LOGGING_CONFIG)
    cfg.setdefault("filters", {})["hide_query"] = {"()": HideQuery}
    cfg["handlers"]["access"].setdefault("filters", []).append("hide_query")
    return cfg
