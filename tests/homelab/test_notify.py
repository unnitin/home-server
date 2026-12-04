"""Approval by text: the code texted with a plan (homelab/notify.py, plans.py)
and the page its link opens (homelab_mcp/approval_page.py).

Nothing is texted: imessage.send is replaced by `texts`, which keeps what
would have been sent. The recipient and link come from HOMELAB_SECRET_*, as
the Keychain would give them.
"""

from __future__ import annotations

import json
import re

import pytest
from fakes import acted

from homelab import auth, exec as hexec, notify, plans, tools
from homelab.adapters import imessage

TO = "+15550000000"
URL = "https://mini.example-tailnet.ts.net:8765"


@pytest.fixture
def texts(monkeypatch):
    """Turn texting on and keep each text instead of sending it."""
    sent = []

    def send(to, text, timeout=20):
        hexec.check(["osascript", str(imessage.SCRIPT), to, text])
        sent.append({"to": to, "text": text})
        return hexec.ExecResult(("osascript",), 0, "sent\n", "")

    monkeypatch.setenv("HOMELAB_SECRET_IMESSAGE_TO", TO)
    monkeypatch.setenv("HOMELAB_SECRET_APPROVAL_URL", URL)
    monkeypatch.setattr(imessage, "send", send)
    return sent


def code_of(text: str) -> str:
    return re.search(r"Code (\d{6})", text).group(1)


def stop_plex() -> dict:
    res = tools.call("service_stop", service="plex")
    assert res["status"] == "approval_required", res
    return res


# --- the text ------------------------------------------------------------------


def test_a_plan_is_texted_with_its_code_and_link(box, texts):
    res = stop_plex()
    (sent,) = texts
    code = code_of(sent["text"])
    assert sent["to"] == TO and sent["text"].startswith('Home server: approve "Stop')
    assert f"{URL}/approve/{res['plan_id']}?c={code}" in sent["text"]
    assert res["data"]["plan"]["texted"] is True
    assert "texted" in " ".join(res["hints"])
    # the code goes to the phone only: not the result, not the plan's record
    assert code not in json.dumps(res)
    assert code not in json.dumps(plans.get(res["plan_id"]))
    assert "code_hash" not in plans.get(res["plan_id"])
    assert acted() == [] and box.submitted == []


def test_without_a_recipient_nothing_is_texted(box, monkeypatch):
    monkeypatch.setattr(imessage, "send", lambda *a, **k: pytest.fail("texted"))
    res = stop_plex()
    assert res["data"]["plan"]["texted"] is False
    assert "on the mini" in res["hints"][0]
    p = plans.get(res["plan_id"])
    assert not p["has_code"] and p["notified"].startswith("no recipient")


def test_a_failed_text_still_makes_the_plan(box, monkeypatch):
    monkeypatch.setenv("HOMELAB_SECRET_IMESSAGE_TO", TO)
    monkeypatch.setattr(
        imessage,
        "send",
        lambda *a, **k: hexec.ExecResult(
            ("osascript",), 1, "", "execution error: Not authorized (-1743)"
        ),
    )
    res = stop_plex()
    p = plans.get(res["plan_id"])
    assert p["state"] == "pending" and res["data"]["plan"]["texted"] is False
    assert "Automation" in p["notified"] and "on the mini" in res["hints"][0]


def test_the_text_without_a_link_says_where_the_code_goes(box, texts, monkeypatch):
    monkeypatch.delenv("HOMELAB_SECRET_APPROVAL_URL")
    res = stop_plex()
    assert "https://" not in texts[0]["text"]
    assert f"Type the code into the harness. Plan {res['plan_id']}" in texts[0]["text"]


@pytest.mark.parametrize(
    "url, ok",
    [
        (URL, True),
        ("https://mini.example-tailnet.ts.net", True),
        ("http://mini.example-tailnet.ts.net:8765", False),
        ("https://evil.example.com/x.ts.net", False),
        ("https://mini.ts.net.evil.com", False),
    ],
)
def test_the_link_only_points_at_the_tailnet(url, ok, monkeypatch):
    monkeypatch.setenv("HOMELAB_SECRET_APPROVAL_URL", url)
    assert (notify.approval_url() == url) is ok


def test_osascript_runs_the_imessage_script_and_nothing_else():
    script = str(imessage.SCRIPT)
    hexec.check(["osascript", script, TO, "hello"])
    hexec.check(["osascript", script, "someone@example.com", "hello"])
    for argv in (
        ["osascript", "-e", 'tell application "Finder" to quit'],
        ["osascript", "/tmp/other.applescript", TO, "hello"],
        ["osascript", script, "5550000000; rm", "hello"],
        ["osascript", script, TO, ""],
        ["osascript", script, TO, "x" * 1001],
        ["osascript", script, TO, "hello", "extra"],
    ):
        with pytest.raises(hexec.ExecRefused):
            hexec.check(argv)


# --- the code ------------------------------------------------------------------


def test_the_texted_code_approves_that_plan_only(box, texts):
    first, second = stop_plex(), tools.call("service_stop", service="jellyfin")
    code = code_of(texts[0]["text"])
    with pytest.raises(plans.PlanError, match="wrong code"):
        plans.decide_with_code(second["plan_id"], code, True, "test")
    p = plans.decide_with_code(first["plan_id"], f" {code} ", True, "text code")
    assert p["state"] == "approved" and p["decided_by"] == "text code"
    ran = tools.call("plan_execute", plan_id=first["plan_id"])
    assert ran["status"] == "pending" and len(box.submitted) == 1


def test_five_wrong_codes_reject_the_plan(box, texts):
    res = stop_plex()
    code = code_of(texts[0]["text"])
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    for n in range(1, plans.CODE_TRIES):
        with pytest.raises(plans.PlanError, match=f"{n} of 5"):
            plans.check_code(res["plan_id"], wrong)
    with pytest.raises(plans.PlanError, match="is rejected"):
        plans.check_code(res["plan_id"], wrong)
    p = plans.get(res["plan_id"])
    assert p["state"] == "rejected" and p["decided_by"] == "wrong codes"
    with pytest.raises(plans.PlanError, match="rejected, not pending"):
        plans.check_code(res["plan_id"], code)  # too late for the right one


def test_a_plan_with_no_text_takes_no_code(box):
    res = stop_plex()
    with pytest.raises(plans.PlanError, match="no code was texted"):
        plans.check_code(res["plan_id"], "123456")


def test_an_expired_plan_takes_no_code(box, texts, monkeypatch):
    from datetime import datetime, timedelta, timezone

    res = stop_plex()
    later = datetime.now(timezone.utc) + timedelta(minutes=16)
    monkeypatch.setattr(plans, "_now", lambda: later)
    with pytest.raises(plans.PlanError, match="expired"):
        plans.check_code(res["plan_id"], code_of(texts[0]["text"]))


# --- the page ------------------------------------------------------------------


@pytest.fixture
def web(box):
    from mcp_http import server_module
    from starlette.testclient import TestClient

    module = server_module()
    with TestClient(module.build_app(), base_url="https://mini.example.ts.net") as c:
        yield c


def test_the_link_shows_the_plan_and_approves_it_without_a_token(web, texts):
    res = stop_plex()
    pid, code = res["plan_id"], code_of(texts[0]["text"])
    page = web.get(f"/approve/{pid}", params={"c": code})
    assert page.status_code == 200 and "Stop plex?" in page.text
    assert "name=decision value=approve" in page.text and "Unload" in page.text
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["referrer-policy"] == "same-origin"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert plans.get(pid)["state"] == "pending"  # looking doesn't approve
    done = web.post(
        f"/approve/{pid}",
        data={"c": code, "decision": "approve"},
        headers={
            "origin": "https://mini.example.ts.net",
            "tailscale-user-login": "someone@example.com",
        },
    )
    assert done.status_code == 200 and "Approved" in done.text
    p = plans.get(pid)
    assert p["state"] == "approved"
    assert p["decided_by"] == "text code via page (someone@example.com)"


def test_the_page_rejects_too(web, texts):
    res = stop_plex()
    done = web.post(
        f"/approve/{res['plan_id']}",
        data={"c": code_of(texts[0]["text"]), "decision": "reject"},
    )
    assert "Rejected" in done.text and plans.get(res["plan_id"])["state"] == "rejected"


def test_the_harness_approves_with_json(web, texts):
    res = stop_plex()
    out = web.post(
        f"/approve/{res['plan_id']}",
        json={"code": code_of(texts[0]["text"]), "decision": "approve"},
    )
    assert out.json()["ok"] is True and out.json()["state"] == "approved"
    assert plans.get(res["plan_id"])["decided_by"] == "text code via harness"
    bad = web.post(
        f"/approve/{res['plan_id']}", json={"code": "000000", "decision": "approve"}
    )
    assert bad.status_code == 403 and bad.json()["ok"] is False


def test_a_wrong_code_on_the_page_counts_too(web, texts):
    res = stop_plex()
    code = code_of(texts[0]["text"])
    wrong = f"{(int(code) + 1) % 10**6:06d}"
    page = web.get(f"/approve/{res['plan_id']}", params={"c": wrong})
    assert page.status_code == 403 and "1 of 5" in page.text
    assert plans.get(res["plan_id"])["code_tries"] == 1


@pytest.mark.parametrize(
    "method, path, kw, status",
    [
        ("get", "/approve/p-20261129-101500-ab12", {}, 400),  # no code
        ("get", "/approve/p-1%3Brm", {"params": {"c": "1"}}, 404),
        ("put", "/approve/p-20261129-101500-ab12", {}, 405),
        (
            "post",
            "/approve/p-20261129-101500-ab12",
            {"content": b"c=" + b"1" * 5000},
            413,
        ),
    ],
)
def test_the_page_refuses_what_isnt_a_decision(web, method, path, kw, status):
    assert getattr(web, method)(path, **kw).status_code == status


def test_another_site_cant_post_the_form(web, texts):
    res = stop_plex()
    out = web.post(
        f"/approve/{res['plan_id']}",
        data={"c": code_of(texts[0]["text"]), "decision": "approve"},
        headers={"origin": "https://evil.example.com"},
    )
    assert out.status_code == 403 and plans.get(res["plan_id"])["state"] == "pending"


def test_a_form_posted_with_a_null_origin_is_refused(web, texts):
    """What a browser sends when the page's referrer policy is no-referrer: so
    the page sends same-origin, and the guard stays as strict as it was."""
    res = stop_plex()
    out = web.post(
        f"/approve/{res['plan_id']}",
        data={"c": code_of(texts[0]["text"]), "decision": "approve"},
        headers={"origin": "null"},
    )
    assert out.status_code == 403 and out.text == "Invalid Origin header"
    assert plans.get(res["plan_id"])["state"] == "pending"


@pytest.fixture
def access_log():
    """uvicorn's loggers set up as the server sets them up (its access handler
    writing to a buffer here), and put back after."""
    import io
    import logging.config

    from mcp_http import server_module

    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    kept = {n: logging.getLogger(n).handlers[:] for n in names}
    logging.config.dictConfig(server_module().log_config())
    logger, buf = logging.getLogger("uvicorn.access"), io.StringIO()
    (handler,) = [h for h in logger.handlers if h.filters]
    handler.setStream(buf)
    yield logger, buf
    for n in names:
        logging.getLogger(n).handlers[:] = kept[n]


def test_the_access_log_never_has_a_code(access_log):
    """uvicorn logs each request's address, and the page's address holds its
    code: the server's log keeps the path and drops the query (2026-12-04)."""
    logger, buf = access_log
    line = '%s - "%s %s HTTP/%s" %d'
    path = "/approve/p-20261204-165900-b37f"
    logger.info(line, "127.0.0.1:5", "GET", path + "?c=123456", "1.1", 200)
    logger.info(line, "127.0.0.1:5", "POST", path, "1.1", 303)
    out = buf.getvalue()
    assert f'"GET {path}?<hidden> HTTP/1.1" 200' in out
    assert f'"POST {path} HTTP/1.1" 303' in out
    assert "123456" not in out and "c=" not in out


def test_everything_else_still_needs_a_token(web):
    assert web.post("/mcp", json={}).status_code == 401
    assert web.get("/approved").status_code == 401
    token = auth.create("laptop", ["ops"])
    from mcp_http import Session

    assert "plan_status" in Session(web, token).tools()


# --- homelab notify --------------------------------------------------------------


@pytest.fixture
def stored(monkeypatch):
    from homelab import secrets

    kept = {}
    monkeypatch.setattr(
        secrets, "store", lambda name, value: kept.update({name: value})
    )
    return kept


def test_notify_setup_stores_the_recipient_and_the_link(box, stored, capsys):
    from homelab import cli

    assert cli.main(["notify", "setup", "--to", TO, "--url", URL + "/"]) == 0
    assert stored == {"imessage_to": TO, "approval_url": URL}
    out = capsys.readouterr().out
    assert "…00" in out and TO not in out  # never echoed whole


def test_notify_setup_offers_the_tailnet_address(box, stored, monkeypatch):
    from homelab import cli
    from homelab.adapters import tailscale

    monkeypatch.setattr(
        tailscale,
        "status",
        lambda: tailscale.Status(
            installed=True, dns_name="mini.example-tailnet.ts.net"
        ),
    )
    asked = []
    monkeypatch.setattr("builtins.input", lambda p: asked.append(p) or "")
    assert cli.main(["notify", "setup", "--to", TO]) == 0
    assert stored["approval_url"] == URL and URL in asked[0]


@pytest.mark.parametrize(
    "argv",
    [
        ["--to", "5550000000", "--url", ""],  # not +international
        ["--to", TO, "--url", "https://example.com"],
    ],
)
def test_notify_setup_refuses_what_wouldnt_work(box, stored, argv):
    from homelab import cli

    assert cli.main(["notify", "setup", *argv]) == 2 and stored == {}


def test_notify_test_and_status(box, texts, capsys):
    from homelab import cli

    assert cli.main(["notify", "test"]) == 0 and "test" in texts[0]["text"]
    assert cli.main(["notify", "status"]) == 0
    out = capsys.readouterr().out
    assert "…00" in out and "approval link set" in out and URL not in out


def test_the_migration_adds_the_code_columns():
    from homelab.state import db

    cols = {r[1] for r in db.connect().execute("PRAGMA table_info(plans)")}
    assert {"code_hash", "code_tries", "notified"} <= cols
