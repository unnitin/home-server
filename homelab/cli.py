"""`python3 -m homelab ...`: the control plane's command line.

python3 -m homelab config validate        check config/homelab.yaml (+ local overrides)
python3 -m homelab config render [--check] write (or check) generated files
python3 -m homelab config get [SECTION]   print the manifest, or a section, as JSON
python3 -m homelab secrets list           which API secrets are set (never their values)
python3 -m homelab secrets set NAME       store one in the Keychain (not echoed)
python3 -m homelab secrets import-plex    copy Plex's own token into the Keychain
python3 -m homelab status [--json]         the system overview
python3 -m homelab tool NAME [KEY=VALUE…]  run any tool; `tool --list`
python3 -m homelab snapshot               record one snapshot (io.homelab.snapshot)
python3 -m homelab history METRIC [--since 7d] [--above N]
python3 -m homelab incidents [--all]
python3 -m homelab token create NAME --scope ops [--toolset core] [--expires-days N]
python3 -m homelab token list|revoke NAME  MCP client tokens (shown once, kept hashed)
python3 -m homelab audit [--limit N]       the MCP server's recent tool calls
python3 -m homelab jobs [--state S]        long-running jobs; `jobs --cancel ID`
python3 -m homelab sudoers render|check    the scoped sudo rule (install_sudoers.sh)
python3 -m homelab bundle [--since 24h]    a redacted log bundle (the logs_collect job)
python3 -m homelab plan list|show|approve|reject   changes waiting for you (T2)
python3 -m homelab notify setup|test|status  who gets approval texts (iMessage)
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path
from typing import Optional

from pydantic import ValidationError

from homelab import config, secrets

SECTIONS = [
    "host",
    "storage",
    "services",
    "boot_order",
    "remote_access",
    "media",
    "photos",
]


def _rel(path: Path) -> str:
    try:
        return str(path.relative_to(config.REPO))
    except ValueError:
        return str(path)


def cmd_validate(args: argparse.Namespace) -> int:
    manifest = config.load(args.config_dir)
    print(
        f"OK: {len(manifest.services)} services, {len(manifest.storage.tiers)} tiers, "
        f"{len(manifest.remote_access.tailscale_serve)} tailnet mappings"
    )
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    if args.check:
        stale = config.stale(args.config_dir)
        for path in stale:
            print(f"stale: {_rel(path)} (run: python3 -m homelab config render)")
        return 1 if stale else 0
    for path in config.write(args.config_dir):
        print(f"wrote {_rel(path)}")
    return 0


def cmd_get(args: argparse.Namespace) -> int:
    data = config.load(args.config_dir).model_dump(mode="json", exclude_none=True)
    print(json.dumps(data[args.section] if args.section else data, indent=2))
    return 0


def secret_names(config_dir: Path) -> dict[str, str]:
    """Secret name -> the service that uses it, from the manifest."""
    services = config.load(config_dir).services
    return {s.api.secret: name for name, s in services.items() if s.api}


def cmd_secrets_list(args: argparse.Namespace) -> int:
    for secret, service in sorted(secret_names(args.config_dir).items()):
        state = "set" if secrets.get(secret) else "not set"
        print(f"{secret:<20} {service:<10} {state}")
    return 0


CLIENT_SECRET = ("_token", "_api_key")  # the harness's: mcp_token, gemini_api_key…


def cmd_secrets_set(args: argparse.Namespace) -> int:
    known = secret_names(args.config_dir)
    name = args.name
    client = (
        name not in known and secrets.NAME.match(name) and name.endswith(CLIENT_SECRET)
    )
    if name not in known and not client:
        print(
            f"unknown secret {name!r}: a service's (the manifest's: "
            f"{', '.join(known)}), or a client's, ending in _token or _api_key "
            "(mcp_token, agent_weekly_token, gemini_api_key)"
        )
        return 2
    used_by = known.get(name, "a client, such as the harness")
    value = getpass.getpass(f"{name} for {used_by} (not echoed): ")
    if not value.strip():
        print("nothing stored: the value was empty")
        return 2
    secrets.store(name, value.strip())
    print(f"stored {name} in the login Keychain (service: {secrets.SERVICE})")
    return 0


def cmd_secrets_import_plex(args: argparse.Namespace) -> int:
    token = secrets.plex_token_from_preferences()
    if token is None:
        print("no PlexOnlineToken in Plex's preferences: sign the server in first")
        return 1
    secrets.store("plex_token", token)
    print("stored plex_token in the login Keychain")
    return 0


def _masked(to: str) -> str:
    if "@" in to:
        return to[0] + "…@" + to.split("@", 1)[1]
    return "…" + to[-2:]


def cmd_notify_setup(args: argparse.Namespace) -> int:
    """Who gets the approval texts, and the address their links use."""
    from homelab import notify
    from homelab.adapters import imessage, tailscale

    current = notify.recipient()
    to = args.to
    if not to:
        keep = f" [Enter keeps {_masked(current)}]" if current else ""
        to = input(
            f"Phone number (+15551234567) or Apple ID email for approval texts{keep}: "
        ).strip()
        to = to or current or ""
    if not imessage.valid_recipient(to):
        print(f"not a phone number in +international form or an email: {to!r}")
        return 2
    url = args.url
    if url is None:
        port = next(
            (
                m.https
                for m in config.load(args.config_dir).remote_access.tailscale_serve
                if m.service == "mcp"
            ),
            None,
        )
        name = tailscale.status().dns_name
        guess = notify.approval_url() or (
            f"https://{name}:{port}" if name and port else ""
        )
        answer = input(
            "The approval link's address, this mini on the tailnet "
            f"[{guess or 'none: texts carry the code only'}]: "
        ).strip()
        url = answer or guess
    url = url.rstrip("/")
    if url and not notify.URL.match(url):
        print(f"the link must be https://<mini>.<tailnet>.ts.net[:port], not {url!r}")
        return 2
    secrets.store(notify.RECIPIENT, to)
    if url:
        secrets.store(notify.APPROVAL_URL, url)
    print(
        f"stored: approval texts go to {_masked(to)}"
        + (", with a link to this mini's approval page" if url else ", code only")
    )
    print("Send one to check: python3 -m homelab notify test")
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    from homelab import notify

    ok, why = notify.test_text()
    print("sent: check your phone" if ok else f"not sent: {why}")
    return 0 if ok else 1


def cmd_notify_status(args: argparse.Namespace) -> int:
    from homelab import notify

    to, url = notify.recipient(), notify.approval_url()
    print(f"recipient     {_masked(to) if to else 'not set (homelab notify setup)'}")
    print(f"approval link {'set' if url else 'not set: texts carry the code only'}")
    return 0


def _value(text: str):
    """KEY=VALUE values: true/false, integers, a,b lists, else text."""
    if text.lower() in ("true", "false"):
        return text.lower() == "true"
    if text.lstrip("-").isdigit():
        return int(text)
    if "," in text:
        return [part for part in text.split(",") if part]
    return text


def render_text(res: dict) -> str:
    lines = [f"{res['status'].upper()}: {res['summary']}"]
    lines += [f"  [{c['status']}] {c['message']}" for c in res["checks"]]
    lines += [f"  next: {h}" for h in res["hints"]]
    return "\n".join(lines)


def cmd_status(args: argparse.Namespace) -> int:
    from homelab import tools

    res = tools.call("system_overview", verbose=args.verbose)
    print(json.dumps(res, indent=2) if args.json else render_text(res))
    return 0 if res["status"] == "ok" else 1


def cmd_tool(args: argparse.Namespace) -> int:
    import inspect

    from homelab import tools

    if args.list or not args.name:
        for name, fn in tools.ALL.items():
            doc = (fn.__doc__ or "").strip().splitlines()
            print(f"{name:<24} {doc[0] if doc else ''}")
        return 0
    kwargs = {}
    for pair in args.params:
        key, sep, value = pair.partition("=")
        if not sep:
            print(f"parameters are KEY=VALUE: {pair!r}", file=sys.stderr)
            return 2
        kwargs[key] = _value(value)
    fn = tools.ALL.get(args.name)
    if fn is not None and "actor" in inspect.signature(fn).parameters:
        kwargs.setdefault("actor", "cli")
    res = tools.call(args.name, **kwargs)
    print(json.dumps(res, indent=2))
    return 0 if res["status"] in ("ok", "warn") else 1


def cmd_snapshot(args: argparse.Namespace) -> int:
    from homelab.state import snapshot

    out = snapshot.take()
    print(json.dumps(out))
    return 0


def cmd_updates_offer(args: argparse.Namespace) -> int:
    """The daily update offer (io.homelab.updatecheck): a plan, never an approval."""
    from homelab import update_offers

    out = update_offers.offer(wait=not args.no_wait)
    print(json.dumps(out))
    return 0


def cmd_curate_run(args: argparse.Namespace) -> int:
    """The nightly photo rules (io.homelab.curate): no model, saved rules only."""
    from homelab.domains import photo_rules

    print(json.dumps(photo_rules.run_nightly()))
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    from homelab import tools

    res = tools.call(
        "history_query", metric=args.metric, since=args.since, above=args.above
    )
    print(json.dumps(res, indent=2) if args.json else render_text(res))
    return 0 if res["status"] != "error" else 1


def cmd_incidents(args: argparse.Namespace) -> int:
    from homelab import tools

    res = tools.call("incident_list", status="all" if args.all else "open")
    if res["status"] == "error":
        print(render_text(res))
        return 1
    for row in res["data"]["incidents"]["content"]:
        closed = f" -> {row['closed']}" if row["closed"] else ""
        print(f"#{row['id']} [{row['status']}] {row['component']}: {row['title']}")
        print(f"    {row['opened']}{closed}")
    return 0


def cmd_token_create(args: argparse.Namespace) -> int:
    from homelab import auth

    scopes = [s.strip() for s in ",".join(args.scope).split(",") if s.strip()]
    try:
        token = auth.create(args.name, scopes, args.toolset, args.expires_days)
    except auth.TokenError as err:
        print(f"homelab: {err}", file=sys.stderr)
        return 2
    print(
        f"Token for {args.name} (scopes: {', '.join(scopes)}). It isn't shown "
        "again, and only its hash is kept:\n"
    )
    print(f"  {token}\n")
    print("Clients send it as the header  Authorization: Bearer <token>")
    return 0


def cmd_token_list(args: argparse.Namespace) -> int:
    from homelab import auth

    rows = auth.tokens()
    if not rows:
        print("No tokens: homelab token create NAME --scope ops")
    for r in rows:
        state = f"revoked {r['revoked_at']}" if r["revoked_at"] else "active"
        if not r["revoked_at"] and r["expires_at"]:
            state += f", expires {r['expires_at']}"
        extra = f", toolset {r['toolset']}" if r["toolset"] else ""
        print(
            f"{r['name']}: {r['scopes']}{extra} ({state}; last used "
            f"{r['last_used_at'] or 'never'})"
        )
    return 0


def cmd_token_revoke(args: argparse.Namespace) -> int:
    from homelab import auth

    if auth.revoke(args.name):
        print(f"Revoked {args.name}: its next request is refused")
        return 0
    print(f"homelab: no active token named {args.name!r}", file=sys.stderr)
    return 1


def cmd_audit(args: argparse.Namespace) -> int:
    from homelab import audit

    for r in reversed(audit.recent(args.limit)):
        who = r["client"] + (f" ({r['tailscale_user']})" if r["tailscale_user"] else "")
        print(
            f"{r['ts']} {who} {r['tool']} [{r['tier']}] -> {r['outcome']}: "
            f"{r['summary'] or ''}"
        )
    return 0


def cmd_job_run(args: argparse.Namespace) -> int:
    from homelab import jobs

    return jobs.supervise(args.job_id)


def cmd_jobs(args: argparse.Namespace) -> int:
    from homelab import jobs

    jobs.reconcile()
    if args.cancel:
        job = jobs.cancel(args.cancel)
        print(f"{job['id']}: {job['state']}")
        return 0
    for j in jobs.jobs(args.state, args.limit):
        pct = f" {j['progress']:g}%" if j["progress"] is not None else ""
        print(
            f"{j['id']} {j['kind']} [{j['state']}{pct}] by "
            f"{j['requested_by'] or '?'} at {j['created_at']}"
            + (f": {j['error']}" if j["error"] else "")
        )
    return 0


def _plan_text(p: dict) -> str:
    lines = [f"{p['id']} [{p['state']}] {p['tool']}: {p['summary']}"]
    who = p["requested_by"] + (f", model {p['model']}" if p.get("model") else "")
    lines.append(f"  asked by {who} at {p['created_at']}; expires {p['expires_at']}")
    for title, key in (("will", "steps"), ("effects", "effects"), ("undo", "rollback")):
        for item in p.get(key) or []:
            lines.append(f"  {title}: {item}")
    if p.get("decided_by"):
        note = f" ({p['decision_note']})" if p.get("decision_note") else ""
        lines.append(f"  decided by {p['decided_by']} at {p['decided_at']}{note}")
    if p.get("job_id"):
        lines.append(f"  job: {p['job_id']}")
    if p.get("outcome") or p.get("error"):
        lines.append(f"  outcome: {p.get('error') or p.get('outcome')}")
    return "\n".join(lines)


def cmd_plan_list(args: argparse.Namespace) -> int:
    from homelab import plans

    rows = plans.plans(args.state, args.limit)
    if not args.state and not args.all:
        rows = [p for p in rows if p["state"] in plans.OPEN]
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No open plans" if not (args.state or args.all) else "No plans")
    for p in rows:
        print(
            f"{p['id']} [{p['state']}] {p['summary']} (by {p['requested_by']}, "
            f"expires {p['expires_at']})"
        )
    return 0


def cmd_plan_show(args: argparse.Namespace) -> int:
    from homelab import plans

    p = plans.get(args.plan_id)
    print(json.dumps(p, indent=2) if args.json else _plan_text(p))
    return 0


def cmd_plan_decide(args: argparse.Namespace) -> int:
    """Approve or reject a plan: a person on the mini, never a tool."""
    from homelab import plans

    approve = args.command == "approve"
    p = plans.get(args.plan_id)
    print(_plan_text(p))
    if p["state"] != "pending":
        print(f"homelab: {plans._why_not(p, 'pending')}", file=sys.stderr)
        return 1
    if approve and not args.yes:
        if not sys.stdin.isatty():
            print(
                "homelab: approving needs a person: run this in a terminal, or pass "
                "--yes",
                file=sys.stderr,
            )
            return 2
        answer = input("Approve this plan? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Not approved: it stays pending until it expires")
            return 1
    try:
        p = plans.decide(args.plan_id, approve, "cli", args.note)
    except plans.PlanError as err:
        print(f"homelab: {err}", file=sys.stderr)
        return 1
    if approve:
        print(
            f"Approved {p['id']}: the client may now run it with "
            f"plan_execute(plan_id='{p['id']}'), until {p['expires_at']}"
        )
    else:
        print(f"Rejected {p['id']}: it won't run")
    return 0


def cmd_bundle(args: argparse.Namespace) -> int:
    from homelab import bundle

    res = bundle.build(args.since)
    print(f"Bundle: {res['path']} ({res['bytes']:,} bytes, {res['files']} files)")
    return 0


def cmd_media_enrich(args: argparse.Namespace) -> int:
    """media_enrich's job: every movie in scope checked, one at a time."""
    from homelab.domains import movie_enrich
    from homelab.state.history import seconds

    since_s = seconds(args.since) if args.scope == "new_since" else None
    out = movie_enrich.run(args.scope, since_s, args.item)
    print(
        f"{out['checked']} checked: {out['ok']} ok, {len(out['fixed'])} fixed, "
        f"{out['review_count']} to review, {len(out['errors'])} errors"
    )
    print("::result " + json.dumps(out))
    return 1 if out["errors"] and not (out["ok"] or out["fixed"]) else 0


def cmd_guard(args: argparse.Namespace) -> int:
    """Exit 0 when a scheduled local-model run may go ahead, 1 to defer it."""
    from homelab import guard

    env = guard.check()
    if args.json:
        print(json.dumps(env, indent=2))
    else:
        print(env["summary"])
        for c in env.get("checks", []):
            print(f"  {c['status']:5} {c['message']}")
    return 1 if env["data"].get("defer") else 0


def cmd_sudoers_render(args: argparse.Namespace) -> int:
    from homelab import sudoers

    print(sudoers.render(args.user), end="")
    return 0


def cmd_sudoers_check(args: argparse.Namespace) -> int:
    """Whether each command runs without a password: the NOPASSWD entries that
    `sudo -n -l` lists. (Without any, sudo can't list without a password.)"""
    from homelab import exec as hexec
    from homelab import sudoers

    listed = hexec.run(["sudo", "-n", "-l"], timeout=10)
    missing = sudoers.missing(listed.stdout if listed.ok else "")
    if missing:
        print("Not allowed without a password:")
        for line in missing:
            print(f"  {line}")
        print("Install the rule: sudo scripts/core/install_sudoers.sh")
        return 1
    print(f"The scoped sudo rule allows all {len(sudoers.rules())} commands")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="homelab")
    parser.add_argument(
        "--config-dir", type=Path, default=config.CONFIG_DIR, help=argparse.SUPPRESS
    )
    top = parser.add_subparsers(dest="area", required=True)
    cfg = top.add_parser("config", help="the manifest, config/homelab.yaml")
    sub = cfg.add_subparsers(dest="command", required=True)
    sub.add_parser("validate", help="check the manifest").set_defaults(fn=cmd_validate)
    render = sub.add_parser("render", help="write the files bash reads")
    render.add_argument("--check", action="store_true", help="exit 1 if any is stale")
    render.set_defaults(fn=cmd_render)
    get = sub.add_parser("get", help="print the manifest as JSON")
    get.add_argument("section", nargs="?", choices=SECTIONS)
    get.set_defaults(fn=cmd_get)

    sec = top.add_parser("secrets", help="service and client secrets in the Keychain")
    sub = sec.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="which are set").set_defaults(fn=cmd_secrets_list)
    put = sub.add_parser("set", help="store one (you're asked for the value)")
    put.add_argument("name")
    put.set_defaults(fn=cmd_secrets_set)
    sub.add_parser(
        "import-plex", help="copy Plex Media Server's own token into the Keychain"
    ).set_defaults(fn=cmd_secrets_import_plex)

    nt = top.add_parser("notify", help="approval texts over iMessage")
    sub = nt.add_subparsers(dest="command", required=True)
    su = sub.add_parser("setup", help="who gets them, and the link's address")
    su.add_argument("--to", help="a phone number (+15551234567) or Apple ID email")
    su.add_argument("--url", help="https://<mini>.<tailnet>.ts.net:8765, or ''")
    su.set_defaults(fn=cmd_notify_setup)
    sub.add_parser("test", help="send one test text").set_defaults(fn=cmd_notify_test)
    sub.add_parser("status", help="what's set (never the values)").set_defaults(
        fn=cmd_notify_status
    )

    st = top.add_parser("status", help="the system overview")
    st.add_argument("--json", action="store_true")
    st.add_argument(
        "--verbose", action="store_true", help="every check, not just problems"
    )
    st.set_defaults(fn=cmd_status)
    tl = top.add_parser(
        "tool",
        help="run a tool as the MCP server does (an action is a dry run unless "
        "dry_run=false)",
    )
    tl.add_argument("name", nargs="?")
    tl.add_argument("params", nargs="*", metavar="KEY=VALUE")
    tl.add_argument("--list", action="store_true")
    tl.set_defaults(fn=cmd_tool)
    top.add_parser("snapshot", help="record one snapshot").set_defaults(fn=cmd_snapshot)
    gd = top.add_parser(
        "guard", help="may a scheduled local-model run start? (exit 1: defer)"
    )
    gd.add_argument("--json", action="store_true")
    gd.set_defaults(fn=cmd_guard)
    hi = top.add_parser("history", help="a metric's history")
    hi.add_argument("metric")
    hi.add_argument("--since", default="7d")
    hi.add_argument("--above", type=float)
    hi.add_argument("--json", action="store_true")
    hi.set_defaults(fn=cmd_history)
    inc = top.add_parser("incidents", help="open incidents (--all for every one)")
    inc.add_argument("--all", action="store_true")
    inc.set_defaults(fn=cmd_incidents)

    tok = top.add_parser("token", help="bearer tokens for MCP clients")
    sub = tok.add_subparsers(dest="command", required=True)
    mk = sub.add_parser("create", help="make one (printed once)")
    mk.add_argument("name", help="the client, e.g. macbook-claude")
    mk.add_argument(
        "--scope",
        action="append",
        required=True,
        help="observe, ops, admin or curator (repeat, or comma-separate)",
    )
    mk.add_argument("--toolset", help="narrow it to a toolset, e.g. core")
    mk.add_argument("--expires-days", type=int)
    mk.set_defaults(fn=cmd_token_create)
    sub.add_parser("list", help="every token, never its value").set_defaults(
        fn=cmd_token_list
    )
    rv = sub.add_parser("revoke", help="refuse a token from now on")
    rv.add_argument("name")
    rv.set_defaults(fn=cmd_token_revoke)
    au = top.add_parser("audit", help="the MCP server's recent tool calls")
    au.add_argument("--limit", type=int, default=30)
    au.set_defaults(fn=cmd_audit)
    jr = top.add_parser("job-run", help=argparse.SUPPRESS)  # a job's supervisor
    jr.add_argument("job_id")
    jr.set_defaults(fn=cmd_job_run)
    jb = top.add_parser("jobs", help="long-running jobs")
    jb.add_argument(
        "--state", choices=["queued", "running", "done", "failed", "cancelled", "lost"]
    )
    jb.add_argument("--limit", type=int, default=20)
    jb.add_argument("--cancel", metavar="JOB_ID")
    jb.set_defaults(fn=cmd_jobs)
    pl = top.add_parser("plan", help="changes waiting for your approval (T2)")
    sub = pl.add_subparsers(dest="command", required=True)
    ls = sub.add_parser("list", help="open plans (pending or approved)")
    ls.add_argument(
        "--state",
        choices=[
            "pending",
            "approved",
            "rejected",
            "expired",
            "executing",
            "executed",
            "failed",
        ],
    )
    ls.add_argument("--all", action="store_true", help="every state")
    ls.add_argument("--limit", type=int, default=20)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(fn=cmd_plan_list)
    sh = sub.add_parser("show", help="one plan: its steps, effects and undo")
    sh.add_argument("plan_id")
    sh.add_argument("--json", action="store_true")
    sh.set_defaults(fn=cmd_plan_show)
    ap = sub.add_parser("approve", help="let a pending plan run (you're asked first)")
    ap.add_argument("plan_id")
    ap.add_argument("--yes", action="store_true", help="don't ask")
    ap.add_argument("--note", help="recorded with the decision")
    ap.set_defaults(fn=cmd_plan_decide)
    rj = sub.add_parser("reject", help="refuse a pending plan")
    rj.add_argument("plan_id")
    rj.add_argument("--note", help="recorded with the decision")
    rj.set_defaults(fn=cmd_plan_decide)
    cu = top.add_parser("curate", help="photo curation's saved rules")
    sub = cu.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "run", help="run every saved photo rule on the photos added lately"
    ).set_defaults(fn=cmd_curate_run)
    up = top.add_parser("updates", help="the daily update offer")
    sub = up.add_subparsers(dest="command", required=True)
    of = sub.add_parser(
        "offer",
        help="offer the newest Immich in its major version as a plan, texted; "
        "run it once a person approves it",
    )
    of.add_argument(
        "--no-wait", action="store_true", help="make the plan and stop (nothing runs)"
    )
    of.set_defaults(fn=cmd_updates_offer)
    bd = top.add_parser("bundle", help="a redacted log bundle (logs_collect)")
    bd.add_argument("--since", default="24h")
    bd.set_defaults(fn=cmd_bundle)
    me = top.add_parser("media-enrich", help="media_enrich's job: check movie matches")
    me.add_argument("--scope", choices=["item", "new_since", "backfill"], required=True)
    me.add_argument("--since", default="7d")
    me.add_argument("--item")
    me.set_defaults(fn=cmd_media_enrich)
    sd = top.add_parser("sudoers", help="the scoped sudo rule for pmset")
    sub = sd.add_subparsers(dest="command", required=True)
    rd = sub.add_parser("render", help="print /etc/sudoers.d/homelab")
    rd.add_argument("--user", help="default: $SUDO_USER, else you")
    rd.set_defaults(fn=cmd_sudoers_render)
    sub.add_parser("check", help="is it installed and current?").set_defaults(
        fn=cmd_sudoers_check
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (ValidationError, ValueError, OSError, RuntimeError) as err:
        print(f"homelab: {err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
