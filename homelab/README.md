# homelab/: the control plane

The Python side of the home server (docs/mcp-refactor/02-architecture.md).

| Module | What |
|---|---|
| `config.py` | loads, validates and renders the manifest |
| `envfile.py` | reads `config/homelab.env` with the standard library |
| `exec.py` | the one way to run a program: allowlist, timeouts, TEST_MODE fixtures |
| `redact.py` | removes secrets from anything a tool returns |
| `adapters/diskutil.py` | RAID sets, members, volumes, usage, orphaned members (`diskutil -plist`) |
| `adapters/launchd.py` | `io.homelab.*` jobs: loaded, held, pid, last exit, runs |
| `adapters/tailscale.py` | connection, serve mappings, drift from the manifest, Funnel |
| `adapters/docker.py` | compose project containers: state, health, restarts |
| `adapters/brew.py` | outdated formulae and casks |
| `adapters/system.py` | power settings, uptime, macOS version, SMART |
| `adapters/http.py` | HTTP to services on the mini (localhost only; fixtures under TEST_MODE) |
| `adapters/immich_api.py` | Immich version, library totals, background job queues |
| `adapters/plex_api.py` | Plex version, library sections with item counts, recently added |
| `adapters/jellyfin_api.py` | Jellyfin version, item counts, libraries, last library scan |
| `secrets.py` | API secrets in the login Keychain (service `homelab`) |

The adapters are read-only and return plain dataclasses; tests run them against
output recorded on the mini (`tests/fixtures/exec/`).

| Module | What |
|---|---|
| `result.py` | the envelope every tool returns: worst-first checks, a summary under 200 characters, redacted, capped at 8 KB |
| `domains/storage.py` | `storage_status`, and `storage_plan_recovery` (plans only, for a person to run) |
| `domains/services.py` | `service_status`, `launchd_jobs`, `docker_containers` |
| `domains/logs.py` | `service_logs`, `logs_search` (log text is returned as data, not instructions) |
| `domains/network.py` | `network_check_port` (the mini's own ports), `tailscale_status` |
| `domains/system.py` | `power_status` (against the manifest's `power:` profile), `config_get` |
| `domains/media.py` | `media_staging_list`, `media_library_stats` |
| `domains/photos.py` | `photos_stats` |
| `domains/updates.py` | `updates_check` (reports only) |
| `domains/curation.py` | the read-only curation reports: `photos_albums`, `photos_album_profile`, `photos_unsorted`, `media_items` (Plex and Jellyfin joined by file) |
| `domains/movies.py` | the movie matches (08): `media_match_candidates` (both servers' own match search, merged by TMDB id; each result kept an hour, migration 0009) and `media_fix_match` (sends each server back only its own kept result, then reads both back; a plan when the movie is matched already). Items are `media_items`' handles: `p<Plex ratingKey>`, or `j<Jellyfin id>` |
| `domains/movie_labels.py` | `media_label` and `media_unlabel` (08): a Plex label or collection and the matching Jellyfin tag or collection, on both servers, each change kept in `media_changes`. More than 20 movies, or removing a label, is a plan. An access label (`media.access_labels` in the manifest, such as Toddler) is checked against its rules on both servers first and refused outright outside them; adding one is always a plan, removing one never |
| `domains/movie_enrich.py` | `media_enrich` (08), a job (`homelab media-enrich`, lock `media`), with no model. Each movie in scope (one, those added within `since`, or all) is checked against its folder's `Title (Year)` and any `{tmdb-N}`. A movie matched on every server to one agreeing id is fine. One unmatched everywhere, with exactly one fitting candidate offered by every server it's on, gets `media_fix_match`'s T1 fix. Anything else is listed for review and never re-matched. One movie at a time (D33) |
| `domains/photo_rules.py` | saved photo rules (`curation_rules`, the helpers `curation_rule_save` runs on; every version in `state.db`, migration 0008), `photos_album_add` (a plan for a shared album or more than 20 photos), and the nightly engine (`homelab curate run`, io.homelab.curate) |
| `domains/suggest.py` | `photos_suggest_albums`: unsorted photos grouped into trips and events, each a private `Review: New …` album |
| `domains/review.py` | photo curation's review flow (08): `curation_rule_test`, `photos_propose` (a private `Review: <album>` album), the helpers `review_apply` runs on, `curation_changes` and `curation_undo`; reviews, "no" feedback and change sets in `state.db` (migration 0007) |
| `adapters/releases.py` | the latest Immich release on GitHub: the one call that leaves the mini (fixed URL, nothing sent) |
| `domains/health.py` | `system_overview`, built on the above, in parallel |
| `tools.py` | the tools by name (`TOOLS` read, `WRITES` record, `ACTIONS` act, `PLANNED` plan a change), shared by the MCP server and the CLI; a failure becomes an error result |

Phase 3: who may do what, and the safe actions.

| Module | What |
|---|---|
| `policy.py` | `config/policy.yaml`: each tool's tier, the scopes, toolsets, locks, the T1 rate limit, the never-exposed names. The server won't start if its tools and the policy disagree |
| `auth.py` | bearer tokens (`homelab token create|list|revoke`), kept as SHA-256 in `state.db` |
| `audit.py` | one row per tool call (token, Tailscale user, model, redacted args, outcome), mirrored to `audit.jsonl` while the log tier is mounted |
| `jobs.py` | long-running work: a detached supervisor per job, flock locks and slots, `::progress` lines, survives a server restart |
| `sudoers.py` | the scoped sudo rule: exact `pmset` commands from the manifest's power profile, nothing else |
| `bundle.py` | the redacted log bundle `logs_collect` builds |
| `domains/actions.py` | the T1 actions: dry runs by default, guards from the manifest, slow ones as jobs |
| `domains/governance.py` | `audit_recent`, `job_status`, `job_logs`, `job_list`, `job_cancel` |

Phase 5: changes that wait for a person (T2).

| Module | What |
|---|---|
| `plans.py` | plans in `state.db`: pending for 15 minutes (the policy's `plan_ttl`), approved or rejected once (with the code texted for it, or `homelab plan approve|reject`; never a tool), run once; each bound to a hash of exactly what it will do. A code's hash never leaves this module, and 5 wrong codes reject the plan |
| `notify.py`, `adapters/imessage.py` | texts each new plan with its code and the `/approve` link, over iMessage from the mini's Messages app (a fixed AppleScript, `adapters/send_imessage.applescript`); the recipient and the link's address are in the Keychain (`homelab notify setup`). `note()` texts the server's own lines (the update offer's notices, the storage alerts), never a code |
| `alerts.py` | after each snapshot, a text when a storage tier's incident opens (not mounted, a mirror member Failed, SMART failing, past its critical use) and when it ends: one text per snapshot, one per incident per hour, never for services (a stopped Plex is an incident too) or for incidents open before it could text; each text is kept as an incident event |
| `update_offers.py` | `homelab updates offer` (io.homelab.updatecheck, daily 10:00): the newest Immich in the running major version becomes an `updates_apply` plan, texted; it runs once a person approves it, then the outcome is texted. Never decides a plan; a new major version is a one-time notice (`notices` table) |
| `domains/changes.py` | the T2 changes (`service_stop`, `config_set`, `launchd_install`), each a `prepare` (reads only, gives the plan) and an `execute`; `plan_execute` prepares the change again and runs it only if the hash still matches; `plan_status`, `plan_list` |
| `config.py` (`write_local`) | writes `homelab.local.yaml` and renders its `.json` and `.env`, without PyYAML, validated against the committed manifest; the old file is kept as `.bak` |

```bash
python3 -m homelab status                         # the overview, as text (--json for the envelope)
python3 -m homelab tool --list                    # every tool
python3 -m homelab tool storage_status tier=warmstore
python3 -m homelab tool service_logs service=plex lines=50 grep=error
python3 -m homelab tool service_restart service=jellyfin          # a dry run: the plan
python3 -m homelab jobs                           # long-running jobs
python3 -m homelab plan list                      # changes waiting for your approval
python3 -m homelab plan approve p-20261129-…      # asks you first
python3 -m homelab notify setup                   # who gets approval texts (iMessage)
python3 -m homelab notify test                    # one test text
python3 -m homelab audit                          # what MCP clients called
```

## The state database

`~/Library/Application Support/homelab/state.db` (the manifest's `storage.state_dir`), on the internal disk so it survives a RAID failure. SQLite with WAL; `homelab/state/migrations/` holds the schema, applied on open.

| Module | What |
|---|---|
| `state/db.py` | open it, apply migrations (each whole or not at all) |
| `state/snapshot.py` | `homelab snapshot` (io.homelab.snapshot, every 15 min): metrics, incidents (and the storage alerts, `alerts.py`), versions, pruning, the daily copy to coldstore |
| `state/history.py` | `history_query`: series, range, trend, threshold crossings |
| `state/incidents.py` | open, reopen (within an hour), resolve; one incident per failing component |
| `state/memory.py` | notes (redacted, deduplicated, ≤ 1,000 chars) and recall (FTS5 + past fixes) |
| `domains/memory.py` | those as tools |

```bash
python3 -m homelab snapshot                                   # one snapshot now
python3 -m homelab incidents [--all]
python3 -m homelab history storage.warmstore.used_pct --since 30d --above 80
python3 -m homelab tool memory_note body="Immich pinned to v2.1.0 until we test 3.x" kind=decision
```

Tests never touch it: `HOMELAB_STATE_DB` points each one at its own file.

## The manifest

`config/homelab.yaml` is the single source of truth for storage tiers, services, ports,
LaunchD labels, health endpoints, tailnet mappings and media paths. After editing it:

```bash
python3 -m homelab config render     # rewrite homelab.env, homelab.json, tailscale_serve.txt
python3 -m homelab config validate   # check the manifest (and config/homelab.local.yaml)
python3 -m homelab config get media  # print a section as JSON
```

Commit the regenerated files with the manifest; `tests/unit/test_manifest.py` fails while
they're stale. Bash reads `config/homelab.env` through `scripts/core/environment.sh`, so
nothing on the mini needs Python packages to read its configuration.

Per-machine overrides go in `config/homelab.local.yaml` (gitignored). `render` turns them
into `config/homelab.local.env`, holding only the values they change, and
`config/homelab.local.json`.

Python on the mini doesn't need PyYAML either: the LaunchD Python has pydantic but
not PyYAML, so `config.load()` reads `config/homelab.json` (the validated manifest,
committed and kept current by the same test) when PyYAML is missing.

## Running programs

Everything the control plane runs goes through `homelab.exec.run(argv)`:

- a name from its allowlist, found at a fixed path, never on `PATH`;
- read-only uses, plus the T1 actions with arguments the manifest holds: a
  `kickstart` of a manifest job, `compose restart|start` of a manifest compose
  file, `serve --bg` of a manifest mapping, the action scripts with their
  allowed arguments, and `sudo -n` only for the scoped rule's commands. The
  disk-erasing storage scripts and `diskutil erase*`/`appleRAID create|delete`
  are refused, always (`tests/homelab/test_exec.py`);
- under `TEST_MODE=1` nothing runs: results come from `tests/fixtures/exec/`,
  and the only job that runs is `tests/fixtures/jobs/steps.sh`.

## API secrets

Immich, Plex and Jellyfin answer most API calls only with a key. The manifest names
each one (`services.<name>.api.secret`); they live in the login Keychain:

```bash
python3 -m homelab secrets list               # which are set (never the values)
python3 -m homelab secrets set immich_api_key # Immich: Account settings → API keys (an admin's)
python3 -m homelab secrets set jellyfin_api_key  # Jellyfin: Dashboard → API Keys
python3 -m homelab secrets import-plex        # copies Plex's own token from its preferences
```

`set` asks for the value without echoing it and passes it to `security` on stdin,
so it never appears in `ps` or shell history. No MCP tool can write a secret. A
value read is removed from every result (`redact.py`), and a tool that needs a
missing one says which command sets it.

## Requirements

Python 3.11+, with `pydantic`, and `PyYAML` to render (`pip install -e .` from the repo root, or
`pip install -e '.[mcp,dev]'` for the MCP server and the test tools).
