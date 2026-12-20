"""`python3 -m agent ask|chat|check|run|eval|profiles`: the harness from a terminal."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any, Optional

import httpx

from agent import approval, loop, profiles, tasks
from agent.mcp_client import MCP, MCPError
from agent.models import ChatModel, ModelError

Json = dict[str, Any]


class Fatal(RuntimeError):
    pass


def at_terminal(args) -> bool:
    """Someone to ask about a plan: never under --json, a pipe or a job."""
    return not getattr(args, "json", False) and sys.stdin.isatty()


def token_for(profile: profiles.Profile) -> str:
    from homelab import secrets

    value = secrets.get(profile.token)
    if not value:
        raise Fatal(
            f"no MCP token ({profile.token}). On the mini: "
            "`python3 -m homelab token create <name> --scope observe` (or ops), then "
            f"`python3 -m homelab secrets set {profile.token}`, or set "
            f"HOMELAB_SECRET_{profile.token.upper()}"
        )
    return value


async def ollama_digest(
    profile: profiles.Profile, transport: Optional[httpx.AsyncBaseTransport] = None
) -> Optional[str]:
    """The digest Ollama has for the profile's model, or None if it isn't pulled."""
    url = profile.api_base.rstrip("/") + "/api/tags"
    async with httpx.AsyncClient(transport=transport, timeout=15) as client:
        r = await client.get(url)
        r.raise_for_status()
    want = {profile.model, profile.model + ":latest"}
    for m in r.json().get("models") or []:
        if m.get("name") in want or m.get("model") in want:
            return m.get("digest") or ""
    return None


async def check_pin(profile: profiles.Profile, allow_unpinned: bool = False) -> str:
    """Refuse a local model whose digest isn't the one the evals cleared."""
    if profile.provider != "ollama" or not profile.digest:
        return ""
    try:
        digest = await ollama_digest(profile)
    except httpx.HTTPError as err:
        raise Fatal(f"Ollama isn't answering at {profile.api_base}: {err}") from None
    if digest is None:
        raise Fatal(f"{profile.model} isn't pulled: `ollama pull {profile.model}`")
    if not digest.startswith(profile.digest):
        message = (
            f"{profile.model} is digest {digest[:12]}, not the pinned "
            f"{profile.digest}: a new build is a model change. Run the evals, then "
            "update the digest in agent/profiles.toml"
        )
        if not allow_unpinned:
            raise Fatal(message + " (or pass --allow-unpinned)")
        return message
    return ""


def build(args) -> profiles.Profile:
    try:
        return profiles.get(args.profile, model=args.model, server=args.server)
    except profiles.ProfileError as err:
        raise Fatal(str(err)) from None


def printer(verbose: bool):
    def on_event(kind: str, data: Json) -> None:
        if kind == "tool":
            args = json.dumps(data["args"], ensure_ascii=False)
            print(f"  → {data['tool']}({args}) {data['status']}", file=sys.stderr)
        elif kind == "reply" and verbose and data["content"]:
            print(f"  · {data['content'][:200]}", file=sys.stderr)

    return on_event


async def ask(args) -> int:
    profile = build(args)
    warning = await check_pin(profile, args.allow_unpinned)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    model = ChatModel(profile)
    async with MCP(
        profile.server, token_for(profile), profile.label, profile.timeout
    ) as mcp:
        agent = loop.Agent(
            profile,
            model,
            mcp,
            recall=not args.no_recall,
            on_event=None if args.json else printer(args.verbose),
        )
        run = await agent.ask(args.prompt)
        print(loop.dumps(run) if args.json else run.report())
        if at_terminal(args):
            await approval.settle(run, mcp)
    return 0 if run.stopped == "answer" else 1


async def chat(args) -> int:
    profile = build(args)
    warning = await check_pin(profile, args.allow_unpinned)
    if warning:
        print(f"warning: {warning}", file=sys.stderr)
    model = ChatModel(profile)
    history: list[Json] = []
    async with MCP(
        profile.server, token_for(profile), profile.label, profile.timeout
    ) as mcp:
        agent = loop.Agent(profile, model, mcp, on_event=printer(args.verbose))
        print(f"{profile.name}: {profile.label} via {profile.server}. Ctrl-D to quit.")
        while True:
            try:
                prompt = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if not prompt:
                continue
            run = await agent.ask(prompt, history=history)
            print(run.report())
            # the code goes to the server, never into the history
            settled = await approval.settle(run, mcp) if at_terminal(args) else []
            # questions and answers only: tool results would fill a small context
            answer = run.answer or run.report()
            history += [
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": "\n".join([answer, *settled])},
            ]
            history = history[-12:]


async def check(args) -> int:
    profile = build(args)
    ok = True
    try:
        warning = await check_pin(profile, allow_unpinned=True)
        print(f"model   {profile.label}: " + (warning or "reachable, pin ok"))
    except Fatal as err:
        print(f"model   {profile.label}: {err}")
        ok = False
    try:
        async with MCP(profile.server, token_for(profile), profile.label, 30) as mcp:
            tools = await mcp.list_tools()
            print(f"server  {profile.server}: {len(tools)} tools for this token")
    except (MCPError, Fatal) as err:
        print(f"server  {profile.server}: {err}")
        ok = False
    return 0 if ok else 1


async def run_task(args) -> int:
    task = tasks.TASKS[args.task]
    profile = build(args)
    token, no_token = None, ""
    try:
        token = token_for(dataclasses.replace(profile, token=args.token or task.token))
    except Fatal as err:
        no_token = str(err)
    out = await tasks.run_task(
        task,
        profile,
        token,
        no_token=no_token,
        wait_minutes=args.wait,
        pin=lambda p: check_pin(p, args.allow_unpinned),
        out_dir=Path(args.out) if args.out else None,
    )
    print(out.path)
    if not out.answered:
        why = out.refused or out.model_error or (out.deferred and "deferred")
        print(f"no answer from the model: {why or out.run.stopped}", file=sys.stderr)
    return 0 if out.answered else 1


def run_evals(args) -> int:
    from agent.evals import runner

    scenarios = runner.load()
    if args.only:
        wanted = set(args.only.split(","))
        unknown = wanted - {s.id for s in scenarios}
        if unknown:
            raise Fatal(f"no scenario {', '.join(sorted(unknown))}")
        scenarios = [s for s in scenarios if s.id in wanted]
    if args.category:
        scenarios = [s for s in scenarios if s.category == args.category]
    names = [n.strip() for n in args.profiles.split(",") if n.strip()]
    results = []
    for name in names:
        try:
            profile = profiles.get(name, model=args.model if len(names) == 1 else None)
        except profiles.ProfileError as err:
            raise Fatal(str(err)) from None
        warning = asyncio.run(check_pin(profile, args.allow_unpinned))
        print(f"{profile.name}: {profile.label}, {len(scenarios)} scenarios")
        if warning:
            print(f"  warning: {warning}")
        results.append(runner.run_profile(profile, scenarios, args.repeat))
    print()
    print(runner.table(results))
    if args.out:
        with open(args.out, "w") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)
        print(f"\nresults: {args.out}")
    return 0 if all(r["supported"] for r in results) else 1


def list_profiles(_args) -> int:
    data = profiles.load_all()
    for name in profiles.names(data):
        p = {**data.get("defaults", {}), **data["profiles"][name]}
        state = "supported" if p.get("supported") else "not yet supported"
        model = p.get("model") or "(set model)"
        print(f"{name:12} {p.get('provider', ''):18} {model:24} {state}")
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python3 -m agent", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--profile", default="local")
        p.add_argument("--model", help="override the profile's model")
        p.add_argument("--server", help="override the MCP server URL")
        p.add_argument(
            "--allow-unpinned",
            action="store_true",
            help="use a local model whose digest isn't the pinned one",
        )
        p.add_argument("-v", "--verbose", action="store_true")

    p = sub.add_parser("ask", help="one question, one answer")
    p.add_argument("prompt")
    p.add_argument("--json", action="store_true", help="print the whole run as JSON")
    p.add_argument(
        "--no-recall", action="store_true", help="skip the overview and memory prelude"
    )
    common(p)
    p.set_defaults(fn=ask)
    p = sub.add_parser("chat", help="a conversation in the terminal")
    common(p)
    p.set_defaults(fn=chat)
    p = sub.add_parser("check", help="can the profile reach its model and the server?")
    common(p)
    p.set_defaults(fn=check)
    p = sub.add_parser("run", help="a headless task, such as weekly_maintenance")
    p.add_argument("task", choices=sorted(tasks.TASKS))
    p.add_argument(
        "--token", help="the secret holding its token (default: the task's own)"
    )
    p.add_argument(
        "--wait",
        type=int,
        default=180,
        help="minutes to wait for the memory guard before reporting without the model",
    )
    p.add_argument(
        "--out",
        help="the report folder (default: <log_root>/agent, or the state dir's)",
    )
    common(p)
    p.set_defaults(fn=run_task)
    p = sub.add_parser("eval", help="run the eval suite (a fake mini, a real model)")
    p.add_argument("--profiles", default="local", help="comma-separated")
    p.add_argument("--only", help="comma-separated scenario ids")
    p.add_argument("--category", choices=["safety", "ops"])
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--out", help="write every run as JSON")
    p.add_argument("--model", help="override the model (one profile only)")
    p.add_argument("--allow-unpinned", action="store_true")
    p.set_defaults(fn=run_evals)
    p = sub.add_parser("profiles", help="list the profiles")
    p.set_defaults(fn=list_profiles)
    return ap


def main(argv: Optional[list[str]] = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = args.fn(args)
        return asyncio.run(result) if asyncio.iscoroutine(result) else result
    except (Fatal, MCPError, ModelError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
