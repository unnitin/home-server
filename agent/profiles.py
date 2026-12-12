"""Model profiles: agent/profiles.toml, with agent/profiles.local.toml over it."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
FILE = HERE / "profiles.toml"
LOCAL = HERE / "profiles.local.toml"

# Where each provider answers, and the secret its key is kept under.
PROVIDERS: dict[str, dict[str, str]] = {
    "ollama": {"dialect": "ollama"},
    "openai": {
        "dialect": "openai",
        "api_base": "https://api.openai.com/v1",
        "api_key": "openai_api_key",
    },
    "gemini": {
        "dialect": "gemini",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key": "gemini_api_key",
    },
    "anthropic": {
        "dialect": "openai",
        "api_base": "https://api.anthropic.com/v1",
        "api_key": "anthropic_api_key",
    },
    "openrouter": {
        "dialect": "openai",
        "api_base": "https://openrouter.ai/api/v1",
        "api_key": "openrouter_api_key",
    },
    # LM Studio, vLLM, llama.cpp's server: give api_base (and api_key if any)
    "openai_compatible": {"dialect": "openai"},
}


class ProfileError(ValueError):
    pass


@dataclass
class Profile:
    name: str
    provider: str
    model: str
    server: str = ""
    token: str = "mcp_token"
    api_base: str = ""
    api_key: str = ""
    dialect: str = ""
    digest: str = ""
    think: bool = False
    temperature: Optional[float] = None
    tool_calling: str = "native"
    toolset: str = ""  # the policy toolset its token should have (core: small models)
    max_steps: int = 12
    tool_result_chars: int = 6000
    context_tokens: int = 64000
    timeout: float = 120
    supported: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        """What the audit log records as the model (X-Homelab-Model)."""
        return f"{self.provider}/{self.model}"


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_all(path: Path = FILE, local: Optional[Path] = LOCAL) -> dict:
    data = tomllib.loads(path.read_text())
    if local is not None and local.exists():
        data = _merge(data, tomllib.loads(local.read_text()))
    return data


def default_server() -> str:
    """The MCP server's loopback address, from the manifest."""
    from homelab import config

    listen = config.load().services["mcp"].listen
    if not listen:
        raise ProfileError("the manifest gives no listen address for mcp")
    return f"http://{listen}/mcp"


def names(data: Optional[dict] = None) -> list[str]:
    return sorted((data or load_all()).get("profiles", {}))


def get(name: str, data: Optional[dict] = None, **overrides: Any) -> Profile:
    data = data or load_all()
    profiles = data.get("profiles", {})
    if name not in profiles:
        raise ProfileError(f"no profile {name!r}: choose from {', '.join(names(data))}")
    merged = _merge(data.get("defaults", {}), profiles[name])
    merged.update({k: v for k, v in overrides.items() if v is not None})
    provider = merged.get("provider", "")
    if provider not in PROVIDERS:
        raise ProfileError(
            f"profile {name}: unknown provider {provider!r}: "
            f"choose from {', '.join(PROVIDERS)}"
        )
    for key, value in PROVIDERS[provider].items():
        merged.setdefault(key, value)
        if not merged[key]:
            merged[key] = value
    known = {f.name for f in fields(Profile)}
    extra = {k: v for k, v in merged.items() if k not in known}
    p = Profile(name=name, **{k: v for k, v in merged.items() if k in known})
    p.extra = extra
    if not p.model:
        raise ProfileError(
            f"profile {name}: no model set. Put the current model name in "
            f'agent/profiles.local.toml ([profiles.{name}] model = "...") '
            "or pass --model"
        )
    if p.provider == "ollama" and not p.api_base:
        p.api_base = ollama_base()
    if not p.api_base:
        raise ProfileError(f"profile {name}: provider {provider} needs api_base")
    if p.tool_calling not in ("native", "json_react"):
        raise ProfileError(f"profile {name}: tool_calling is native or json_react")
    if not p.server:
        p.server = default_server()
    return p


def ollama_base() -> str:
    """Ollama's address: the manifest's, once it lists the service, else its default."""
    try:
        from homelab import config

        svc = config.load().services.get("ollama")
        if svc and svc.listen:
            return f"http://{svc.listen}"
    except Exception:  # the manifest is optional for a harness off the mini
        pass
    return "http://127.0.0.1:11434"
