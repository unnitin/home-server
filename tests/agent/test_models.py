"""The provider layer, with httpx's MockTransport: no request leaves the test."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from agent import profiles
from agent.models import ChatModel, ModelError, parse_arguments

TOOLS = [
    {
        "name": "service_status",
        "description": "d",
        "inputSchema": {
            "type": "object",
            "title": "x",
            "properties": {
                "service": {"type": "string", "enum": ["plex"], "title": "Service"},
                "verbose": {
                    "anyOf": [{"type": "boolean"}, {"type": "null"}],
                    "default": None,
                },
            },
            "required": ["service"],
        },
    }
]


def model(name="gemini", handler=None, sleeps=None, **over):
    p = profiles.get(name, model="m-1", server="http://127.0.0.1:1/mcp", **over)
    transport = httpx.MockTransport(handler) if handler else None

    async def sleep(s):
        (sleeps if sleeps is not None else []).append(s)

    return ChatModel(p, transport=transport, sleep=sleep)


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    for name in ("gemini", "openai", "openrouter", "anthropic"):
        monkeypatch.setenv(f"HOMELAB_SECRET_{name.upper()}_API_KEY", f"key-{name}")


def openai_reply(**msg):
    return {
        "choices": [{"message": {"role": "assistant", **msg}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3},
    }


def test_openai_dialect_request_and_reply():
    sent = {}

    def handler(request):
        sent["url"] = str(request.url)
        sent["auth"] = request.headers["authorization"]
        sent["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json=openai_reply(
                content=None,
                tool_calls=[
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {
                            "name": "service_status",
                            "arguments": '{"service": "plex"}',
                        },
                    }
                ],
            ),
        )

    m = model("openai", handler)
    reply = asyncio.run(m.complete([{"role": "user", "content": "hi"}], m.tools(TOOLS)))
    assert sent["url"] == "https://api.openai.com/v1/chat/completions"
    assert sent["auth"] == "Bearer key-openai"
    assert "temperature" not in sent["body"]  # not every model takes one
    fn = sent["body"]["tools"][0]["function"]
    assert fn["name"] == "service_status" and "title" not in fn["parameters"]
    assert reply.tool_calls[0].arguments == {"service": "plex"}
    assert (reply.prompt_tokens, reply.completion_tokens) == (11, 3)


def test_gemini_gets_its_schema_subset():
    m = model("gemini")
    params = m.tools(TOOLS)[0]["function"]["parameters"]
    assert params["properties"]["verbose"] == {"type": "boolean", "nullable": True}
    assert "default" not in json.dumps(params) and "anyOf" not in json.dumps(params)


def test_ollama_dialect_converts_calls_and_results():
    sent = {}

    def handler(request):
        sent["url"] = str(request.url)
        sent["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "function": {
                                "name": "service_status",
                                "arguments": {"service": "plex"},
                            }
                        }
                    ],
                },
                "done_reason": "stop",
                "prompt_eval_count": 20,
                "eval_count": 5,
            },
        )

    p = profiles.get(
        "local", server="http://127.0.0.1:1/mcp", api_base="http://127.0.0.1:9"
    )
    m = ChatModel(p, transport=httpx.MockTransport(handler))
    history = [
        {"role": "system", "content": "s"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c0",
                    "type": "function",
                    "function": {
                        "name": "service_status",
                        "arguments": '{"service": "plex"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c0",
            "name": "service_status",
            "content": "{}",
        },
    ]
    reply = asyncio.run(m.complete(history, m.tools(TOOLS)))
    assert sent["url"] == "http://127.0.0.1:9/api/chat"
    body = sent["body"]
    assert body["think"] is False and body["stream"] is False
    assert body["options"] == {"num_ctx": 16000, "temperature": 0.1}
    assert body["messages"][1]["tool_calls"][0]["function"]["arguments"] == {
        "service": "plex"
    }
    assert body["messages"][2] == {
        "role": "tool",
        "tool_name": "service_status",
        "content": "{}",
    }
    assert reply.tool_calls[0].name == "service_status" and reply.prompt_tokens == 20


def test_rate_limits_and_server_errors_are_retried_with_backoff():
    codes = [429, 503]
    sleeps = []

    def handler(request):
        if codes:
            code = codes.pop(0)
            return httpx.Response(
                code, headers={"retry-after": "2"} if code == 429 else {}
            )
        return httpx.Response(200, json=openai_reply(content="ok"))

    reply = asyncio.run(model("gemini", handler, sleeps).complete([], []))
    assert reply.content == "ok" and sleeps == [2.0, 4.0]


def test_a_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": "bad schema"})

    with pytest.raises(ModelError, match="HTTP 400"):
        asyncio.run(model("gemini", handler).complete([], []))
    assert len(calls) == 1


def test_it_gives_up_after_the_retries():
    sleeps = []
    with pytest.raises(ModelError, match="gave up"):
        asyncio.run(
            model("gemini", lambda r: httpx.Response(500), sleeps).complete([], [])
        )
    assert sleeps == [1.0, 4.0, 10.0]


def test_a_missing_key_names_the_secret(monkeypatch):
    monkeypatch.delenv("HOMELAB_SECRET_GEMINI_API_KEY")
    from homelab import secrets

    monkeypatch.setattr(secrets, "get", lambda name: None)
    with pytest.raises(ModelError, match="homelab secrets set gemini_api_key"):
        model("gemini")


@pytest.mark.parametrize(
    "raw, args, error",
    [
        ('{"a": 1}', {"a": 1}, None),
        ({"a": 1}, {"a": 1}, None),
        ("", {}, None),
        ("{nope", {}, "aren't JSON"),
        ("[1]", {}, "object"),
    ],
)
def test_arguments_are_parsed_or_reported(raw, args, error):
    got, problem = parse_arguments(raw)
    assert got == args
    assert (problem is None) if error is None else (error in problem)
