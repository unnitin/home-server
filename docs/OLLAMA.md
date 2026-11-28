# Ollama: the local model

Ollama runs the harness's local model on the mini, so ops questions and incident triage can be answered without a cloud provider and without anything leaving the machine. Why this model, and what it measured, is in [docs/mcp-refactor/09-local-model.md](mcp-refactor/09-local-model.md); the harness is [agent/README.md](../agent/README.md).

| | |
|---|---|
| Model | `qwen3.5:9b`, pinned by digest (`d63f830f28d5…`, in `agent/profiles.toml`) |
| Server | `ollama serve`, Homebrew formula, LaunchD job `io.homelab.ollama` |
| Address | `127.0.0.1:11434` (the manifest's `services.ollama.listen`). Loopback only: no tailnet mapping |
| Memory | Up to 7.7 GB while a model is loaded. It loads on the first request (5–10 s) and unloads after 5 idle minutes |

## Install

```bash
brew install ollama                                   # the formula, not the desktop app
scripts/automation/configure_launchd.sh ollama        # renders and loads io.homelab.ollama
ollama pull qwen3.5:9b
python3 -m agent check --profile local                # reachable, and the digest is the pinned one
```

The desktop app starts its own server at login; use the formula so the LaunchD job is the only one.

## Settings

The job's environment (`launchd/io.homelab.ollama.plist`) follows 09:

| Variable | Value | Why |
|---|---|---|
| `OLLAMA_HOST` | `127.0.0.1:11434` | never reachable from the network |
| `OLLAMA_FLASH_ATTENTION` | `1` | less memory per token of context |
| `OLLAMA_KV_CACHE_TYPE` | `q8_0` | half the cache memory, measured no worse |
| `OLLAMA_CONTEXT_LENGTH` | `16384` | the harness's budget for the local profile |
| `OLLAMA_MAX_LOADED_MODELS`, `OLLAMA_NUM_PARALLEL` | `1` | one model, one request at a time |
| `OLLAMA_KEEP_ALIVE` | `5m` | unload when idle, so Immich and Plex get the memory back |

## The memory guard

A scheduled run checks `python3 -m homelab guard` first and is deferred (exit 1) when memory pressure isn't normal, swap is in use with under 2 GB free, an Immich machine-learning job is running or Plex is transcoding. A check it can't answer (no API key yet) warns and doesn't defer. Interactive use (`python3 -m agent ask`) isn't guarded.

## A new model build

Ollama can point a tag at a new build without notice. The harness refuses a digest other than the pinned one, so a changed build stops scheduled runs instead of silently changing the model. Run the evals against it, then update `digest` in `agent/profiles.toml`. `--allow-unpinned` overrides for a one-off.

## Troubleshooting

- `python3 -m agent check --profile local`: says whether Ollama answers, whether the model is pulled, and whether the digest matches.
- Logs: `/tmp/homelab-ollama.{out,err}`.
- Slow first answers (minutes): memory was short and the model loaded into swap. `python3 -m homelab guard` shows why; see 09, "The constraint".
