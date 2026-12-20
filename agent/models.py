"""One chat call for every provider: Ollama's own API, or OpenAI-compatible.

OpenAI, Gemini, Anthropic, OpenRouter, LM Studio and vLLM all accept the OpenAI
chat-completions shape, so two small dialects cover them, with no SDK per
provider. Messages are kept in the OpenAI shape and converted for Ollama here.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from agent import schemas
from agent.profiles import Profile

Json = dict[str, Any]

RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
BACKOFF = (1.0, 4.0, 10.0)
MAX_RETRY_AFTER = 30.0


class ModelError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Json
    error: Optional[str] = None  # the arguments weren't a JSON object

    def message(self) -> Json:
        """The call as it goes back to the model in the assistant turn."""
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": json.dumps(self.arguments)},
        }


@dataclass
class Reply:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0


def parse_arguments(raw: Any) -> tuple[Json, Optional[str]]:
    if isinstance(raw, dict):
        return raw, None
    if raw in (None, ""):
        return {}, None
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError) as err:
        return {}, f"arguments aren't JSON: {err}"
    if not isinstance(value, dict):
        return {}, "arguments aren't a JSON object"
    return value, None


def api_key(profile: Profile) -> Optional[str]:
    if not profile.api_key:
        return None
    from homelab import secrets

    return secrets.get(profile.api_key)


class ChatModel:
    def __init__(
        self,
        profile: Profile,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        sleep=asyncio.sleep,
    ):
        self.profile = profile
        self.dialect = profile.dialect or "openai"
        self._transport = transport
        self._sleep = sleep
        self._key = api_key(profile)
        if profile.api_key and not self._key:
            raise ModelError(
                f"profile {profile.name}: no {profile.api_key} secret. Set it with "
                f"`python3 -m homelab secrets set {profile.api_key}` or "
                f"HOMELAB_SECRET_{profile.api_key.upper()}"
            )

    def tools(self, mcp_tools: list[Json]) -> list[Json]:
        return schemas.function_tools(mcp_tools, self.dialect)

    async def complete(self, messages: list[Json], tools: list[Json]) -> Reply:
        if self.dialect == "ollama":
            url, body = self._ollama_request(messages, tools)
        else:
            url, body = self._openai_request(messages, tools)
        data = await self._post(url, body)
        if self.dialect == "ollama":
            return self._ollama_reply(data)
        return self._openai_reply(data)

    # -- requests ---------------------------------------------------------------

    def _openai_request(self, messages: list[Json], tools: list[Json]):
        body: Json = {
            "model": self.profile.model,
            "messages": _openai_messages(messages),
        }
        if tools:
            body["tools"] = tools
        if self.profile.temperature is not None:
            body["temperature"] = self.profile.temperature
        return self.profile.api_base.rstrip("/") + "/chat/completions", body

    def _ollama_request(self, messages: list[Json], tools: list[Json]):
        body: Json = {
            "model": self.profile.model,
            "messages": _ollama_messages(messages),
            "stream": False,
            "think": self.profile.think,
            "options": {"num_ctx": self.profile.context_tokens},
        }
        if self.profile.temperature is not None:
            body["options"]["temperature"] = self.profile.temperature
        if tools:
            body["tools"] = tools
        return self.profile.api_base.rstrip("/") + "/api/chat", body

    async def _post(self, url: str, body: Json) -> Json:
        headers = {"content-type": "application/json"}
        if self._key:
            headers["authorization"] = f"Bearer {self._key}"
        last = ""
        async with httpx.AsyncClient(
            transport=self._transport, timeout=self.profile.timeout
        ) as client:
            for attempt in range(len(BACKOFF) + 1):
                try:
                    r = await client.post(url, json=body, headers=headers)
                except httpx.TransportError as err:
                    last = f"{type(err).__name__}: {err}"
                    wait = BACKOFF[attempt] if attempt < len(BACKOFF) else None
                else:
                    if r.status_code < 400:
                        try:
                            return r.json()
                        except json.JSONDecodeError:
                            raise ModelError(f"{url}: the reply isn't JSON") from None
                    last = f"HTTP {r.status_code}: {r.text[:300]}"
                    if r.status_code not in RETRY_STATUS:
                        raise ModelError(f"{self.profile.label}: {last}")
                    wait = BACKOFF[attempt] if attempt < len(BACKOFF) else None
                    after = r.headers.get("retry-after")
                    if wait is not None and after and after.isdigit():
                        wait = min(float(after), MAX_RETRY_AFTER)
                if wait is None:
                    break
                await self._sleep(wait)
        raise ModelError(f"{self.profile.label}: gave up after retries ({last})")

    # -- replies ----------------------------------------------------------------

    def _openai_reply(self, data: Json) -> Reply:
        choices = data.get("choices") or []
        if not choices:
            raise ModelError(f"{self.profile.label}: no choices in the reply")
        msg = choices[0].get("message") or {}
        calls = []
        for n, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args, error = parse_arguments(fn.get("arguments"))
            calls.append(
                ToolCall(tc.get("id") or f"call_{n}", fn.get("name", ""), args, error)
            )
        usage = data.get("usage") or {}
        return Reply(
            content=_text(msg.get("content")),
            tool_calls=calls,
            finish_reason=choices[0].get("finish_reason") or "",
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )

    def _ollama_reply(self, data: Json) -> Reply:
        msg = data.get("message") or {}
        calls = []
        for n, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            args, error = parse_arguments(fn.get("arguments"))
            calls.append(ToolCall(f"call_{n}", fn.get("name", ""), args, error))
        return Reply(
            content=_text(msg.get("content")),
            tool_calls=calls,
            finish_reason=data.get("done_reason") or "",
            prompt_tokens=int(data.get("prompt_eval_count") or 0),
            completion_tokens=int(data.get("eval_count") or 0),
        )


def _text(content: Any) -> str:
    """Content as text: some providers send a list of parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return str(content)


def _openai_messages(messages: list[Json]) -> list[Json]:
    out = []
    for m in messages:
        m = dict(m)
        if m.get("role") == "tool":
            m.pop("name", None)  # the call id carries it
        out.append(m)
    return out


def _ollama_messages(messages: list[Json]) -> list[Json]:
    """Ollama takes arguments as objects and names the tool in its result."""
    out = []
    for m in messages:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            calls = []
            for tc in m["tool_calls"]:
                args, _ = parse_arguments(tc["function"].get("arguments"))
                calls.append(
                    {"function": {"name": tc["function"]["name"], "arguments": args}}
                )
            out.append(
                {
                    "role": "assistant",
                    "content": m.get("content") or "",
                    "tool_calls": calls,
                }
            )
        elif m.get("role") == "tool":
            out.append(
                {
                    "role": "tool",
                    "tool_name": m.get("name", ""),
                    "content": m["content"],
                }
            )
        else:
            out.append({"role": m["role"], "content": m.get("content") or ""})
    return out
