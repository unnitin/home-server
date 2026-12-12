"""MCP tool schemas in each provider's dialect.

The server's schemas are flat (03): primitives, enums, arrays of them and
`T | None`, so conversion stays small. `tests/unit/test_schema_portability.py`
runs these same functions over every registered tool.
"""

from __future__ import annotations

from typing import Any

Json = dict[str, Any]

DIALECTS = ("openai", "openai_strict", "gemini", "ollama")


def _flatten_optional(prop: Json) -> tuple[Json, bool]:
    """`anyOf: [T, null]` becomes T; returns (property, was_nullable)."""
    p = {k: v for k, v in prop.items() if k not in ("default", "title")}
    if "anyOf" not in p:
        return p, False
    inner = next(o for o in p.pop("anyOf") if o.get("type") != "null")
    p.update({k: v for k, v in inner.items() if k != "title"})
    return p, True


def clean(schema: Json) -> Json:
    """What any provider accepts: no titles or $schema, anyOf kept."""
    props = {}
    for name, prop in schema.get("properties", {}).items():
        props[name] = {k: v for k, v in prop.items() if k != "title"}
    out: Json = {"type": "object", "properties": props}
    if schema.get("required"):
        out["required"] = list(schema["required"])
    return out


def to_openai_strict(schema: Json) -> Json:
    """What a harness sends with strict: true: all required, nullable as a type list."""
    props = {}
    for name, prop in schema.get("properties", {}).items():
        p, nullable = _flatten_optional(prop)
        if nullable:
            p["type"] = [p.get("type", "string"), "null"]
        props[name] = p
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


def to_gemini(schema: Json) -> Json:
    """Gemini's OpenAPI subset: nullable instead of anyOf, no defaults or titles."""
    props = {}
    for name, prop in schema.get("properties", {}).items():
        p, nullable = _flatten_optional(prop)
        if nullable:
            p["nullable"] = True
        props[name] = p
    return {
        "type": "object",
        "properties": props,
        "required": list(schema.get("required", [])),
    }


def for_dialect(schema: Json, dialect: str) -> Json:
    if dialect == "openai_strict":
        return to_openai_strict(schema)
    if dialect == "gemini":
        return to_gemini(schema)
    if dialect in ("openai", "ollama"):
        return clean(schema)
    raise ValueError(f"unknown dialect {dialect!r}: choose from {', '.join(DIALECTS)}")


def function_tools(tools: list[Json], dialect: str) -> list[Json]:
    """MCP tools ({name, description, inputSchema}) as chat-completion functions."""
    out = []
    for t in tools:
        fn: Json = {
            "name": t["name"],
            "description": t.get("description") or "",
            "parameters": for_dialect(t.get("inputSchema") or {}, dialect),
        }
        if dialect == "openai_strict":
            fn["strict"] = True
        out.append({"type": "function", "function": fn})
    return out
