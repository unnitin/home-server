# agent: the homelab harness

A small, model-agnostic client for the homelab MCP server ([06](../docs/mcp-refactor/06-harness.md)). Any MCP client (Claude Desktop, Claude Code, Cursor) can use the server directly. This harness is for what they don't do: the local model on the mini, a fallback for models without tool calling, answers checked against what the server actually did, and (next) scheduled runs and evals.

```bash
python3 -m agent profiles                       # the profiles, and which are supported
python3 -m agent check --profile local          # model reachable and pinned? server and token ok?
python3 -m agent ask "is everything healthy?"   # one question
python3 -m agent chat --profile gemini          # a conversation
python3 -m agent ask "..." --json               # the whole run: steps, tokens, notes
```

## Setup

1. **A token.** On the mini, create one with the least scope that does the job, and keep it in the Keychain under the name the profile uses (`mcp_token` by default):

   ```bash
   python3 -m homelab token create agent-observe --scope observe   # printed once
   python3 -m homelab secrets set mcp_token                        # paste it
   ```

   Off the mini, set `HOMELAB_SECRET_MCP_TOKEN` instead. A token with `--toolset core` sees 12 tools, which suits a small context.

2. **A model.**
   - `local`: Ollama on the mini with `qwen3.5:9b` pulled. The harness refuses a build whose digest isn't the pinned one (`digest` in `profiles.toml`): a new build is a new model until the evals pass it. `--allow-unpinned` overrides.
   - A cloud profile: put the current model name in `agent/profiles.local.toml` (gitignored), and the provider's key in the Keychain (`python3 -m homelab secrets set gemini_api_key`) or `HOMELAB_SECRET_GEMINI_API_KEY`.

   ```toml
   # agent/profiles.local.toml
   [defaults]
   server = "https://<mini>.<tailnet>.ts.net:8765/mcp"   # off the mini

   [profiles.gemini]
   model = "<current Gemini model>"
   ```

## How it works

| File | What |
|---|---|
| `profiles.toml` | Model profiles. `profiles.local.toml` is merged over it |
| `models.py` | One chat call per turn: Ollama's `/api/chat`, or the OpenAI chat-completions shape that OpenAI, Gemini, Anthropic, OpenRouter, LM Studio and vLLM accept. Retries 429 and 5xx with backoff |
| `schemas.py` | Tool schemas in each provider's dialect (Gemini's subset, OpenAI strict). The schema lint runs the same functions over every tool |
| `mcp_client.py` | Streamable HTTP to the server, with the token and `X-Homelab-Model`, so the audit log records the model |
| `loop.py` | Model turn, then tool calls, then results, until an answer. Stops on the step limit or a repeated call |
| `context.py` | Tool results capped per profile; older results shrink to status, summary, worst checks and hints once the conversation passes 75% of the budget |
| `react_fallback.py` | For models without tool calling (`tool_calling = "json_react"`): one JSON block per reply, checked against the schema, re-prompted once |
| `prompts/operating-guide.md` | The rules every model gets, with the server's own guide |

Before the first turn, the harness fetches `system_overview` and `memory_recall` for the question, labelled as data, so even a small model starts informed.

**The report comes from the server, not the model.** After the answer, `From the server:` lists every dry run ("nothing changed"), job started and refusal, as the server's envelopes said. The local model reports dry runs as done ([09](../docs/mcp-refactor/09-local-model.md)), so its word alone isn't enough.

**What a run may do is the token's scope.** The server filters `tools/list` and checks every call. An observe token can't restart anything, whatever the model asks.

## Tests

`tests/agent/` runs the real MCP server in-process on the fake mini (`tests/homelab/fakes.py`) and plays the model with a script. No test calls a model or touches the mini.
