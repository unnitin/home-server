# Changelog

## v2.0.0 (2026-12-19)

v2 turns the setup scripts into a server that runs and checks itself, and that any AI client can operate safely over your tailnet. Install or upgrade: [docs/INSTALL.md](docs/INSTALL.md).

### Breaking changes

- **The MCP server moved.** v1's `http://<host>:8765/sse` is gone. Clients now connect to `https://<mini>.<tailnet>.ts.net:8765/mcp`, over Tailscale Serve only, with a bearer token per client (`homelab token create`).
- **One manifest.** `config/homelab.yaml` describes the tiers, services, ports, LaunchD jobs, tailnet mappings and media paths. Bash reads it through the generated `config/homelab.env`, and per-machine overrides go in `config/homelab.local.yaml`.
- **The Python control plane is installed as a package:** `python3.11 -m pip install -e ".[mcp,agent]"` gives the `homelab` and `homelab-agent` commands.
- **LaunchD jobs are replaced.** Run `scripts/automation/configure_launchd.sh` from a checkout outside `~/Documents`. Jobs are never loaded from a git worktree.
- **Names:**
  - the HDD tier is `coldstore` (rename a disk still called `Archive`);
  - the media folders are kebab-case under `/Volumes/warmstore` (`movies`, `tv-shows`, `staging/…`).
- **`setup/setup_flags.sh` is deprecated.** Follow the install guide.

### Added

- **An MCP server with safety enforced by the server.** Every tool has a tier:
  - T0 reads;
  - T1 safe actions, a dry run by default;
  - T2 changes that need your approval;
  - T3 never exposed: no tool erases a disk.

  Tokens have scopes (`observe`, `ops`, `admin`, `curator`). Every call is audited, a rate limit caps safe actions, and long work runs as jobs that survive a restart.
- **Approval by text.** A change becomes a plan whose exact steps are bound by a hash. Its code is texted to you over iMessage from the mini, and nothing runs until you approve.
- **About 85 structured tools.** Each answers with the same envelope: status, a short summary, worst-first checks, hints for the next call.
- **Diagnostics an agent can act on:**
  - root causes ("warmstore is not mounted → plex, jellyfin down");
  - when an incident began;
  - services that won't come back after a reboot;
  - the mini's own memory and disk (`system_resources`);
  - a stopped snapshot job;
  - what a running service knows: failed or paused Immich jobs, a rejected key or Plex token, Plex libraries on a missing tier, containers killed for memory or crash-looping.
- **Memory on the server.** Every 15 minutes a snapshot records history and opens and closes incidents. You get a text when a storage tier starts or stops failing.
- **Immich operations:**
  - its database on its own Docker volume;
  - pinned versions, with upgrades that take a backup first and can roll back;
  - a daily update offer you approve by text;
  - Google Takeout import as a job.
- **Storage care:**
  - mount checks that ask `diskutil` (an empty `/Volumes` folder is never a volume);
  - recovery plans for a failed tier;
  - a guard that refuses library scans while a mirror rebuilds.
- **A model-agnostic harness** (`agent/`): Ollama or any OpenAI-compatible API, evals, and a weekly report written by a local model on the mini.
- **Curation:**
  - photo dates;
  - album suggestions you approve;
  - saved photo rules, run nightly;
  - movie matching across Plex and Jellyfin;
  - labels, with a Toddler allow-list that no model can widen.
- **A scoped sudo rule** with exact `pmset` commands only, so the server can put a drifted power setting back.

### Fixed

Found by installing on a clean Mac for this release:
- `docker compose` was missing on a fresh install;
- the Ollama job was loaded without Ollama;
- `homelab` commands needed a Python that has the packages;
- a Plex start never returned when run headless;
- an optional service that isn't installed showed as a failure.

Earlier in v2: 34 defects recorded in [docs/mcp-refactor/01-assessment.md](docs/mcp-refactor/01-assessment.md) (D1–D34). Two examples:
- a Plex or Jellyfin start while a tier it needs is missing is now refused (D34);
- diagnostics no longer take an empty mount-point folder for a volume (D31).

### Known limitations

- LaunchD jobs run through `/bin/bash` can't reach external volumes until you grant access (D27).
- AppleRAID mirrors can't be tested inside a macOS VM.
- Give each mirror disk its own enclosure (D33).
- With FileVault on, nothing starts after a restart until you log in.

## v1.0.0 (2026-04-08)

First release: Plex, Jellyfin, Immich and Tailscale on a Mac mini, three AppleRAID tiers, LaunchD start-up, and a 16-tool diagnostic MCP server.
