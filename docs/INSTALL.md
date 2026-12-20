# Installing the home server (v2.0)

This guide takes a Mac mini from a clean macOS install to a running server: Immich for photos, Plex and Jellyfin for movies and TV, three storage tiers, everything started at login, and an MCP server that lets an AI client (Claude, or a local model) check and fix it over your tailnet.

Plan on about an hour, plus the time to copy your media in. Every step below was run in a clean macOS 15 virtual machine on 2026-12-19, except the ones marked **Not testable in a VM**, which run daily on the author's mini. [What was tested](#what-was-tested) has the details.

Upgrading from v1.0.0? Read [Upgrading from v1.0.0](#upgrading-from-v100) first.

---

## What you need

- **A Mac mini with Apple Silicon** on macOS 15 Sequoia (tested on 15.7 and 15.8), and an admin account. Plan to be at the screen, or on Screen Sharing, for a few one-time prompts.
- **Disks for the storage tiers.** Each tier is a mirror of two disks, or a single disk with no redundancy:

  | Tier | Disks | Holds |
  |---|---|---|
  | `faststore` | NVMe | Immich's photos and database, and Plex's and Jellyfin's data |
  | `warmstore` | SSD | Movies, TV and logs |
  | `coldstore` | HDD, optional | An archive |

  Give each disk its own enclosure: a shared multi-disk dock has dropped a mirror mid-rebuild ([STORAGE.md](STORAGE.md)).
- **A Tailscale account** (the free plan works). In its admin console, turn on MagicDNS and HTTPS certificates.
- **A Plex account**, to claim your server.
- **Optional:**
  - iMessage signed in on the mini, for the approval texts;
  - 16 GB of memory, if you want the local model.

---

## 1. Get the code

```bash
git clone https://github.com/unnitin/home-server.git ~/home-server
cd ~/home-server
git checkout v2.0.0
```

Keep the checkout at `~/home-server`:
- **Not under `~/Documents`.** macOS stops LaunchD jobs from running scripts there.
- **Not in a git worktree.** Jobs loaded from one break when it's removed.

## 2. Bootstrap the tools

```bash
setup/setup.sh                                  # Command Line Tools, Homebrew, git, jq, …
brew install python@3.11
python3.11 -m pip install -e ".[mcp,agent]"     # the control plane, the MCP server, the harness
homelab config validate                         # → OK: 15 services, 3 tiers, 5 tailnet mappings
```

- **The `pip install` puts two commands on your PATH:** `homelab` and `homelab-agent`.
- **Use them rather than `python3 -m homelab`.** On a fresh Mac, `python3` is Homebrew's newest Python, and it doesn't have these packages.
- **Python 3.11 matters.** The LaunchD jobs run `/opt/homebrew/bin/python3.11`, and it's the Python that gets permission to read the external volumes (see [Known limitations](#known-limitations)).

## 3. Storage

> **Destructive.** Creating a tier erases its disks. The scripts refuse to start unless you set `RAID_I_UNDERSTAND_DATA_LOSS=1`. They never erase a disk or set that holds a file system.

Find your disks. Use the whole-disk identifiers, like `disk4`, never slices like `disk4s2`:

```bash
diskutil list external physical
```

Create the tiers you have, then mount them:

```bash
export RAID_I_UNDERSTAND_DATA_LOSS=1
export NVME_DISKS="disk4 disk5"     # faststore: two disks make a mirror, one is a plain volume
export SSD_DISKS="disk6 disk7"      # warmstore
export COLD_DISKS="disk8"           # coldstore (optional)
scripts/storage/create_nvme_raid.sh
scripts/storage/create_ssd_raid.sh
scripts/storage/create_hdd_raid.sh  # only with COLD_DISKS
scripts/storage/format_and_mount.sh
unset RAID_I_UNDERSTAND_DATA_LOSS
```

Then make the folders each service expects. This runs as you, with no `sudo`, and creates nothing on a tier that isn't mounted:

```bash
scripts/storage/setup_direct_mounts.sh
```

- **Already have volumes** named `faststore`, `warmstore` and `coldstore`, mounted at `/Volumes/<name>`? Skip the create scripts and only run `setup_direct_mounts.sh`.
- **Checking a tier:** a folder under `/Volumes` doesn't prove a volume is mounted, because macOS leaves empty folders behind. `homelab tool storage_status` asks `diskutil`.

**Not testable in a VM:** creating the mirrors, which deadlock inside a macOS VM. The VM test used plain APFS volumes, and the rest of this step ran as written.

## 4. Docker and Immich

```bash
scripts/infrastructure/install_docker.sh     # Colima, the Docker CLI, and docker compose
scripts/infrastructure/start_docker.sh       # starts the Colima VM, sized from the manifest
```

`install_docker.sh` also tells the Docker CLI where Homebrew keeps the compose plugin (`~/.docker/config.json`). Without that, `docker compose` is an unknown command.

Set Immich's database password, then deploy:

```bash
cd services/immich
cp .env.example .env
openssl rand -base64 24 | tr -d '/+='        # use this as IMMICH_DB_PASSWORD
${EDITOR:-nano} .env                         # IMMICH_DB_PASSWORD, and IMMICH_PUBLIC_URL (your tailnet name)
cd ~/home-server
scripts/services/deploy_containers.sh
```

- **Create Immich's admin account** at http://localhost:2283 once the containers are healthy.
- **Never commit `services/immich/.env`:** it holds the database password, and git ignores it.

**Not testable in a VM:** macOS VMs can't run Docker. The VM test installed the tools and validated Immich's compose file (`docker compose config`). The containers run on the author's mini.

## 5. Plex and Jellyfin

```bash
scripts/services/install_plex.sh
scripts/services/install_jellyfin.sh
```

**Open each app once yourself before going on:** Finder → Applications, open Plex Media Server and then Jellyfin. macOS asks "…downloaded from the Internet. Are you sure you want to open it?": click **Open**.

Until you do, every scripted start of either app waits on that dialog, and so do the LaunchD jobs.

Then move their data onto faststore:

```bash
scripts/services/configure_plex_direct.sh
scripts/services/configure_jellyfin.sh
```

- **Plex:** claim the server at http://localhost:32400/web. Add a Movies library on `/Volumes/warmstore/movies` and a TV library on `/Volumes/warmstore/tv-shows`.
- **Jellyfin:** run its setup wizard at http://localhost:8096, with the same two folders.

## 6. Tailscale

```bash
scripts/infrastructure/install_tailscale.sh
sudo tailscale up --accept-dns=true          # sign in in the browser it opens
sudo tailscale set --operator="$USER"        # so `tailscale serve` works without sudo
```

- **Serve only, never Funnel:** the services are reachable from your tailnet devices, not the internet.
- **The mappings come later:** step 8 publishes them, once the services answer.

**Not testable in a VM:** signing in. The VM test installed Tailscale and ran without a tailnet.

## 7. Power and the scoped sudo rule

```bash
scripts/infrastructure/configure_power.sh    # never sleep, restart after a power failure (asks for your password)
sudo scripts/core/install_sudoers.sh         # lets the server put a drifted power setting back
scripts/core/install_sudoers.sh --check      # → The scoped sudo rule allows all 6 commands
```

- **What the rule allows:** your user runs exactly the manifest's `pmset` commands without a password. No wildcard, no shell, and nothing for `diskutil`.
- **Before installing it,** the installer checks your whole sudo configuration with `visudo -c`, and it removes its own file again if that fails.

## 8. Start everything at login

```bash
scripts/automation/configure_launchd.sh      # from ~/home-server, not a worktree
scripts/infrastructure/apply_tailscale_serve.sh
```

`configure_launchd.sh` installs a LaunchD job for each service, in the manifest's boot order:
- storage, power, Colima, Immich, Plex and Jellyfin;
- the landing page and the media watcher;
- the snapshot every 15 minutes, the MCP server, the daily update check, the weekly report and the nightly curation.

It skips two jobs:
- the Ollama job, until Ollama is installed;
- the `tailscale` job when Tailscale already runs its own daemon (the Mac app, or the root service `install_tailscale.sh` starts).

- **Start-up delays:** the app jobs wait 1 to 3 minutes after login, so storage and Docker come up first.
- **The MCP server** listens on 127.0.0.1:18765 only. `apply_tailscale_serve.sh` publishes it, with the apps, at `https://<mini>.<tailnet>.ts.net:8765/mcp`.

**After a restart:** the jobs are LaunchAgents, so they run in your login session.
- With FileVault on (macOS's default), a restart stops at the unlock screen, and nothing starts until someone logs in.
- For a planned restart, use `sudo fdesetup authrestart`: it unlocks once without the prompt.
- Coming back on its own after a power cut needs automatic login, which needs FileVault off. That's a security trade-off for you to weigh.

## 9. API keys and tokens (Keychain)

The server keeps every secret in your login Keychain (service `homelab`), never in a file.

```bash
homelab secrets set immich_api_key     # Immich → Account Settings → API Keys (you're asked for the value)
homelab secrets import-plex            # copies Plex's own token from its preferences
homelab secrets set jellyfin_api_key   # Jellyfin → Dashboard → API Keys
homelab secrets list                   # which are set (never the values)
```

Immich's key needs these permissions:
- read, view, and the jobs;
- for photo curation: album create, album add and remove, tags, asset update.

Leave out delete, share, user and admin. [08-curation.md](mcp-refactor/08-curation.md) explains why.

## 10. Connect an AI client

Make a token for each client. It's printed once:

```bash
homelab token create macbook --scope ops       # reads, plus the safe actions
homelab token list
```

The scopes:
- `observe`: read-only;
- `ops`: adds the safe actions (restart a service, rescan a library), each a dry run unless you say otherwise;
- `admin`: adds changes that need your approval;
- `curator`: the photo and movie curation tools only.

**Claude Code:**

```bash
claude mcp add --transport http homelab https://<mini>.<tailnet>.ts.net:8765/mcp \
  --header "Authorization: Bearer hlk_…"
```

**Claude Desktop, Open WebUI or a local model:** see [homelab_mcp/README.md](../homelab_mcp/README.md#macbook-connect-claude-desktop) and [agent/README.md](../agent/README.md). Then ask "Is everything healthy on the server?"

## 11. Optional extras

- **Approval texts.** Changes that need approval are texted to you with a code, over iMessage from the mini:

  ```bash
  homelab notify setup    # your number, and the approval page's address
  homelab notify test
  ```

- **A local model.** Qwen3.5-9B through Ollama, for the weekly report and for asking questions with no cloud model. See [OLLAMA.md](OLLAMA.md):

  ```bash
  brew install ollama
  ollama pull qwen3.5:9b
  scripts/automation/configure_launchd.sh ollama
  ```

## 12. Check it

```bash
homelab status              # the system overview, worst first, with root causes
diagnostics/run_all.sh      # the shell diagnostics
```

**What a healthy fresh install shows:**
- every tier mounted;
- every service up;
- the five tailnet mappings served;
- no open incidents.

A tier without a mirror shows the warning "mounted but not from a RAID set". When something fails, the summary names the root cause first, for example "warmstore is not mounted → plex, jellyfin down".

---

## Known limitations

- **Bash jobs and external volumes (D27).** Under LaunchD, macOS stops `/bin/bash` from reading or writing external volumes. Until you grant it access, the storage job and the media watcher can't reach them. The Python jobs (MCP server, snapshot, update check) run Python 3.11, which can once it has access too. To grant access:
  - add `/bin/bash` under System Settings → Privacy & Security → Full Disk Access, or leave those two jobs held;
  - if a Python job can't read a tier, add `/opt/homebrew/bin/python3.11` there the same way.

  The VM test can't show this: its tiers were on an internal virtual disk.
- **No mirrors inside a VM.** An AppleRAID mirror deadlocks in a macOS VM, so mirror creation and RAID diagnostics are tested only on real disks.
- **One disk per enclosure** for a mirror (D33).

---

## Upgrading from v1.0.0

v2 replaces v1's setup. The server now runs from one manifest (`config/homelab.yaml`), a Python control plane and a token-protected MCP server. Your data stays where it is.

1. **Move the checkout** if it's under `~/Documents` (for example to `~/home-server`), and check out `v2.0.0`.
2. **Run step 2** (Python 3.11 and `pip install -e`).
3. **Rename a disk still named `Archive`** to `coldstore`. The rename keeps the data: `diskutil rename Archive coldstore`.
4. **Run steps 7 to 10:**
   - the sudo rule;
   - `configure_launchd.sh`, which replaces v1's jobs;
   - the tailnet mappings;
   - your API keys and client tokens.
5. **Update your MCP clients.** v1's `http://<host>:8765/sse` is gone. Clients now use `https://<mini>.<tailnet>.ts.net:8765/mcp`, with a token (step 10).

---

## What was tested

On 2026-12-19, in a clean macOS 15.7.7 VM (Tart, the `macos-sequoia-base` image), cloned from GitHub as a new user would. `tests/e2e/vm/rehearse_install.sh` repeats it:

| Step | In the VM |
|---|---|
| 1–2 Code, tools, Python | As written |
| 3 Storage | Plain APFS volumes, not mirrors; the folder layout as written |
| 4 Docker and Immich | Tools installed, `docker compose` works, Immich's compose file validates; no containers (no Docker in a VM) |
| 5 Plex and Jellyfin | Installed, first launch approved, data moved to faststore; both answer, started by their jobs |
| 6 Tailscale | Installed; not signed in |
| 7 Power, sudo rule | As written; only the manifest's `pmset` commands run without a password |
| 8 LaunchD | 13 jobs installed (the Ollama and `tailscale` jobs skipped); the MCP server answers with a token and refuses without one (401); after a restart, both tiers, Plex, Jellyfin, the landing page and the MCP server come back on their own |
| 9–10 Secrets, tokens | Token created and used by an MCP client (81 tools for `ops`) |
| 12 Check | `homelab status` fails only on what a VM can't have: Docker, the Tailscale sign-in and its mappings |

Fixed along the way, in v2.0.0:
- `docker compose` missing on a fresh install;
- the Ollama job loaded without Ollama;
- `homelab` commands needing a Python that has the packages;
- a Plex start that never returned.
