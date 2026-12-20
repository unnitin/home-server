# Mac Mini Home Server (hakuna_mateti)

A Mac mini that serves your photos and your movies and looks after itself, and that an AI client can check and fix over your tailnet:

- **Immich**: photo backup and browsing, a Google Photos alternative (Docker on Colima)
- **Plex and Jellyfin**: movies and TV (native apps)
- **Three storage tiers** on AppleRAID mirrors: `faststore` (NVMe) for photos and app data, `warmstore` (SSD) for media, `coldstore` (HDD) for an archive
- **Tailscale**: remote access over HTTPS from your own devices, never the open internet
- **An MCP server**: Claude, another model, or a local one on the mini can see what's wrong, explain the root cause and take safe actions. Changes that matter wait for your approval by text.

## Install

**[docs/INSTALL.md](docs/INSTALL.md)**: from a clean Mac to a running server in about an hour. It was tested end to end in a clean macOS 15 VM for v2.0.0. Upgrading from v1? The guide has a section for that.

## How it fits together

```
your devices ──tailnet (HTTPS)──► tailscale serve ──► Immich :2283 · Plex :32400 · Jellyfin :8096 · landing :443
                                                └───► MCP server :8765 → 127.0.0.1:18765 (token required)

config/homelab.yaml   the manifest: tiers, services, ports, LaunchD jobs, tailnet mappings
homelab/              the control plane (Python): every check, action and approval
homelab_mcp/          the MCP server: tokens, scopes, audit log
agent/                a model-agnostic client and the local-model harness
scripts/ diagnostics/ the shell layer: storage, services, LaunchD, health checks
launchd/              the jobs that start everything at login, in boot order
```

**Safety comes from the server, not the prompt.** Every tool has a tier:
- **Reads:** anything with a token can read.
- **Safe actions:** a dry run unless you say otherwise.
- **Changes:** a plan whose code is texted to you, and that runs only once you approve it.
- **Erasing disks:** never exposed as a tool at all.

Every call is audited, and secrets live in the Keychain. [docs/MCP.md](docs/MCP.md) has the details.

## Documentation

| Start here | |
|---|---|
| [INSTALL.md](docs/INSTALL.md) | Install, or upgrade from v1 |
| [MCP.md](docs/MCP.md) | The tools, scopes, approvals, and connecting clients |
| [USER-GUIDE.md](docs/USER-GUIDE.md) | Using Plex, Jellyfin and Immich on the web and on phones |

| Services | Operations |
|---|---|
| [IMMICH.md](docs/IMMICH.md): photos, Google Takeout import | [STORAGE.md](docs/STORAGE.md): tiers, mirrors, rebuilds |
| [PLEX.md](docs/PLEX.md), [JELLYFIN.md](docs/JELLYFIN.md) | [AUTOMATION.md](docs/AUTOMATION.md): LaunchD jobs, snapshots |
| [TAILSCALE.md](docs/TAILSCALE.md): remote access | [DIAGNOSTICS.md](docs/DIAGNOSTICS.md), [TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) |
| [OLLAMA.md](docs/OLLAMA.md): the local model | [RECOVERY.md](docs/RECOVERY.md): after a failure |
| [PARENTAL-CONTROLS.md](docs/PARENTAL-CONTROLS.md) | [docs/mcp-refactor/](docs/mcp-refactor/): the design behind v2 |

## Important

- **Storage scripts erase disks.** They refuse to run without `RAID_I_UNDERSTAND_DATA_LOSS=1`, and never erase a disk or set that holds a file system. Keep a copy of your photos somewhere else: a mirror isn't a backup.
- **Apple Silicon and macOS 15**, with Homebrew. Keep the checkout at `~/home-server`, not under `~/Documents` and not in a git worktree.
- **What's new in v2.0.0:** [CHANGELOG.md](CHANGELOG.md).

## License

MIT: see [LICENSE](LICENSE).
