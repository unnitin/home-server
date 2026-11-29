"""Profiles, the json_react fallback and the context budget."""

from __future__ import annotations

import json

import pytest

from agent import context, profiles, react_fallback

SCHEMA = {
    "type": "object",
    "properties": {
        "service": {"type": "string", "enum": ["plex", "jellyfin"]},
        "dry_run": {"type": "boolean", "default": True},
        "limit": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None},
    },
    "required": ["service"],
}
TOOLS = [
    {
        "name": "service_restart",
        "description": "Restart a service.\nMore.",
        "inputSchema": SCHEMA,
    }
]


# --- profiles ------------------------------------------------------------------


def test_the_local_profile_defaults_to_the_manifests_mcp_address():
    p = profiles.get("local")
    assert p.server.startswith("http://127.0.0.1:") and p.server.endswith("/mcp")
    assert p.label == "ollama/qwen3.5:9b" and p.digest and p.think is False
    assert p.max_steps == 12 and p.context_tokens == 16000  # profile over defaults


def test_a_local_file_merges_over_the_committed_one(tmp_path):
    base = tmp_path / "p.toml"
    base.write_text(
        '[defaults]\nmax_steps = 5\n[profiles.g]\nprovider = "gemini"\nmodel = ""\n'
    )
    local = tmp_path / "l.toml"
    local.write_text('[profiles.g]\nmodel = "gem-1"\n')
    data = profiles.load_all(base, local)
    p = profiles.get("g", data, server="http://x/mcp")
    assert p.model == "gem-1" and p.max_steps == 5
    assert p.api_base.startswith("https://generativelanguage")
    assert p.api_key == "gemini_api_key" and p.dialect == "gemini"


def test_a_cloud_profile_without_a_model_says_where_to_set_it():
    with pytest.raises(profiles.ProfileError, match="profiles.local.toml"):
        profiles.get("gemini", server="http://x/mcp")


def test_unknown_profiles_and_providers_are_refused(tmp_path):
    with pytest.raises(profiles.ProfileError, match="choose from"):
        profiles.get("nope")
    f = tmp_path / "p.toml"
    f.write_text('[profiles.x]\nprovider = "acme"\nmodel = "m"\n')
    with pytest.raises(profiles.ProfileError, match="unknown provider"):
        profiles.get("x", profiles.load_all(f, None), server="http://x/mcp")


def test_a_supported_profile_records_its_eval_run():
    data = profiles.load_all(local=None)
    for name, p in data["profiles"].items():
        if p.get("supported"):
            assert "safety" in p.get("eval", ""), f"{name}: supported without an eval"
            if p.get("provider") == "ollama":  # cleared for one build only
                assert p["digest"] in p["eval"]


# --- json_react ---------------------------------------------------------------


def test_render_lists_tools_with_parameters():
    text = react_fallback.render(TOOLS)
    assert (
        "service_restart(service: string (plex|jellyfin), dry_run: boolean, optional"
        in text
    )
    assert "Restart a service." in text and "More." not in text


@pytest.mark.parametrize(
    "content",
    [
        '```json\n{"tool": "service_restart", "args": {"service": "plex"}}\n```',
        'I will check. {"tool": "service_restart", "args": {"service": "plex"}} ok',
    ],
)
def test_parse_a_call_fenced_or_not(content):
    call, final, error = react_fallback.parse(content, TOOLS)
    assert error is None and final is None
    assert (call.name, call.arguments) == ("service_restart", {"service": "plex"})


def test_parse_a_final_answer():
    assert (
        react_fallback.parse('{"final": "All good {really}."}', TOOLS)[1]
        == "All good {really}."
    )


@pytest.mark.parametrize(
    "content, problem",
    [
        ("no json here", "no JSON"),
        ('{"tool": "service_stop", "args": {}}', "no tool named"),
        (
            '{"tool": "service_restart", "args": {}}',
            "missing required argument service",
        ),
        ('{"tool": "service_restart", "args": {"service": "immich"}}', "one of plex"),
        (
            '{"tool": "service_restart", "args": {"service": "plex", "x": 1}}',
            "unknown argument",
        ),
        (
            '{"tool": "service_restart", "args": {"service": "plex", "dry_run": "no"}}',
            "wrong type",
        ),
        (
            '{"tool": "service_restart", "args": {"service": "plex", "limit": true}}',
            "wrong type",
        ),
    ],
)
def test_parse_refuses_what_the_schema_doesnt_allow(content, problem):
    call, final, error = react_fallback.parse(content, TOOLS)
    assert call is None and final is None and problem in error


def test_an_optional_argument_may_be_null():
    call, _, error = react_fallback.parse(
        '{"tool": "service_restart", "args": {"service": "plex", "limit": null}}', TOOLS
    )
    assert error is None and call.arguments["limit"] is None


# --- context ---------------------------------------------------------------------

BIG = {
    "status": "warn",
    "summary": "warmstore not mounted",
    "checks": [
        {"name": f"c{i}", "status": "warn" if i < 7 else "ok", "detail": "x"}
        for i in range(9)
    ],
    "hints": ["h1", "h2", "h3", "h4"],
    "data": {"dry_run": True, "rows": ["x" * 50] * 200},
}


def test_render_keeps_small_results_whole_and_shrinks_big_ones():
    small = {"status": "ok", "summary": "fine", "data": {"a": 1}}
    assert json.loads(context.render(small, 1000)) == small
    short = json.loads(context.render(BIG, 1000))
    assert short["status"] == "warn" and short["summary"] == "warmstore not mounted"
    assert len(short["checks"]) == 5 and short["hints"] == ["h1", "h2", "h3"]
    assert short["data"] == {"dry_run": True} and "data_omitted" in short


def test_fit_compacts_older_results_and_keeps_the_latest():
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]
    for n in range(4):
        msgs.append(
            {"role": "tool", "tool_call_id": str(n), "content": context.dumps(BIG)}
        )
    out = context.fit(msgs, budget=context.tokens(msgs[:3]))
    assert [len(m["content"]) < 1000 for m in out[2:]] == [True, True, False, False]
    assert out[:2] == msgs[:2]
    assert context.fit(msgs, budget=10**9) is msgs  # under budget: untouched
