# 🤖 LaunchD Jobs

System-level service configurations for automatic startup and scheduled tasks.

## 📋 Installed Services

### **io.homelab.colima.plist** - Docker Runtime
Auto-starts Colima VM on system boot to ensure Docker containers are available.

**Service**: Colima Docker runtime  
**Trigger**: System startup  
**Purpose**: Ensures Immich containers start automatically

---

### **io.homelab.compose.immich.plist** - Photo Service
Starts Immich Docker containers after Colima is ready.

**Service**: Immich photo management  
**Trigger**: After Colima startup  
**Purpose**: Auto-start photo backup and management service

---

### **io.homelab.snapshot.plist** - History and incidents
Every 15 minutes, `python3 -m homelab snapshot` records what the system looks like in the state database (`~/Library/Application Support/homelab/state.db`, on the internal disk):
- **metrics** for `history_query` (tier usage and mounts, each service up or down, the tailnet, Immich totals);
- **incidents**: one opens when a component starts failing and resolves when it recovers, and a component that flaps within an hour reopens the same one;
- **a text** to the number approval texts go to (`homelab notify setup`) when a storage tier starts failing (not mounted, a mirror member Failed, a disk failing SMART, past its critical use) and when it's over; at most one per incident an hour, and none for services, which you may have stopped on purpose (`homelab/alerts.py`);
- **versions** of macOS, Tailscale, Immich, Plex and Jellyfin, when they change.

It prunes as it goes (full snapshots for 14 days, then one a day; metrics hourly after 7 days, for a year), and once a day copies the database to `coldstore/homelab-backups/` when coldstore is mounted. It runs under the same Python as the MCP job, which can read the external volumes (D27).

**Service**: `homelab/state/snapshot.py`
**Trigger**: At load, then every 15 minutes (`StartInterval` 900)
**Check**: `python3 -m homelab incidents`, `python3 -m homelab history storage.warmstore.used_pct`

---

### **io.homelab.ollama.plist** - The local model
Runs `ollama serve` (Homebrew) on `127.0.0.1:11434`, never on the tailnet, for the harness's `local` profile. A model loads on the first request and unloads after 5 idle minutes. No repo script runs, so D19 and D27 don't apply. See [docs/OLLAMA.md](../docs/OLLAMA.md).

**Service**: Ollama
**Trigger**: System startup, KeepAlive
**Check**: `python3 -m agent check --profile local`

---

### **io.homelab.weekly.plist** - The weekly report
Sundays at 05:00, `python3 -m agent run weekly_maintenance --profile local`: the harness gathers the week's facts with its own observe-scoped token (`agent_weekly_token` in the Keychain), the local model writes the summary, and the report goes to `<log_root>/agent/` (or the state dir's `agent/` while warmstore is offline). It waits up to 3 hours for the memory guard, and never acts: a token that could change anything is refused. See [agent/README.md](../agent/README.md#headless-runs). Python 3.11, which can read the external volumes (D27).

**Service**: `agent/tasks.py`
**Trigger**: `StartCalendarInterval`, Sundays 05:00
**Check**: the newest `weekly_maintenance-*.md` in the report folder

---

### **io.homelab.curate.plist** - Photo rules
Nightly at 03:30, `python3.11 -m homelab curate run` (`homelab/domains/photo_rules.py`): every photo rule saved with `curation_rule_save` runs on the photos added to Immich in the last 30 days, with no model involved. With `auto_apply` on (private albums only), matches go straight into the album, at most 200 a night, each night's additions undoable with `curation_undo`. Otherwise they collect in the album's private review album, which you prune in Immich and finish with `review_apply`. Without an Immich API key it does nothing.

**Check**: `/tmp/homelab-curate.out`, and `curation_changes`

---

### **io.homelab.updatecheck.plist** - Maintenance
The daily update offer: `python3.11 -m homelab updates offer` (`homelab/update_offers.py`).

**Trigger**: `StartCalendarInterval`, daily 10:00 (when someone is awake to approve)  
**What it does**: the newest Immich release in the running major version becomes an `updates_apply` plan, texted with its code. It runs only after a person approves it (the text's link, the harness, or `homelab plan approve` on the mini), and the job then texts how the upgrade went. A version nobody decided on is offered again the next day; a rejected one never. A new major version only gets a one-time notice. Nothing is ever approved by the job.  
**Check**: `/tmp/homelab-updatecheck.out`, and `homelab plan list --state all`  
**Report only**: `scripts/automation/check_updates.sh` still prints what's outdated (Homebrew and Immich) and changes nothing

---

### **io.homelab.tailscale.plist** - VPN Service *(Optional)*
Auto-starts Tailscale VPN connection if Tailscale is installed.

**Service**: Tailscale mesh VPN  
**Trigger**: System startup  
**Purpose**: Automatic secure remote access

---

### **io.homelab.powermgmt.plist** - Power Management
Monitors and maintains Mac mini power settings for 24/7 server operation.

**Service**: Power management monitoring  
**Trigger**: System startup + hourly checks  
**Purpose**: Ensures consistent power settings for headless server operation

**Features**:
- Runs `ensure_power_settings.sh` at load and every hour (no KeepAlive: until 2026-11-29 it relaunched after every exit, every 10 seconds)
- Puts a drifted setting back itself through the scoped sudo rule (`sudo scripts/core/install_sudoers.sh`, exact `pmset` commands only); without the rule it reports the drift and exits 1
- Prevents sleep settings from reverting after system updates
- Logs to `/tmp/homelab-powermgmt.out` and `.err`

---

### **io.homelab.plex.plist** - Plex Media Server
Auto-starts Plex Media Server for local media streaming.

**Service**: Plex Media Server  
**Trigger**: System startup  
**Purpose**: Local media streaming and management

---

### **io.homelab.jellyfin.plist** - Jellyfin Media Server
Auto-starts Jellyfin Media Server for remote media streaming via Tailscale.

**Service**: Jellyfin Media Server  
**Trigger**: System startup  
**Purpose**: Remote media streaming with Tailscale integration

---

### **io.homelab.media.watcher.plist** - Media Processing Automation
Monitors Staging directories for new media files and automatically processes them according to Plex naming conventions.

**Service**: Media processing watcher  
**Trigger**: System startup (RunAtLoad)  
**Purpose**: Automated media file organization for Plex and Jellyfin Media Servers

**Features**:
- Real-time monitoring of `/Volumes/warmstore/staging/{movies,tv-shows,collections}/`
- Automatic file processing using Plex naming standards
- Preserves folder structure for Collections
- Graceful error handling with failed files moved to staging/failed/
- Comprehensive logging to `/Volumes/warmstore/logs/media-watcher/`
- Uses `fswatch` for real-time monitoring (falls back to polling)
- Background daemon operation with automatic restart on failure

**Supported Formats**: `.mkv`, `.mp4`, `.avi`, `.mov`, `.m4v`, `.wmv`, `.flv`, `.webm`

**Management**:
```bash
# Check watcher status
./scripts/media/watcher.sh status

# Start/stop watcher manually
./scripts/media/watcher.sh start
./scripts/media/watcher.sh stop

# View processing logs
tail -f /Volumes/warmstore/logs/media-watcher/media_processor_*.log
```

---

## 🔧 Management Commands

### Check Service Status
```bash
# List all homelab services
sudo launchctl list | grep homelab

# Check specific service
sudo launchctl print system/io.homelab.colima
```

### Manual Control
```bash
# Stop a service
sudo launchctl unload /Library/LaunchDaemons/io.homelab.colima.plist

# Start a service
sudo launchctl load /Library/LaunchDaemons/io.homelab.colima.plist

# Restart a service
sudo launchctl kickstart system/io.homelab.colima
```

### View Logs
```bash
# System logs for specific service
sudo log show --predicate 'subsystem == "io.homelab.colima"' --last 1h

# General system startup logs
sudo log show --predicate 'messageType == 16' --last 1h
```

---

## 🚀 Installation

### Automated Installation
```bash
./scripts/automation/configure_launchd.sh
```

### Manual Installation
```bash
# Copy plist files
sudo cp launchd/*.plist /Library/LaunchDaemons/

# Set permissions
sudo chown root:wheel /Library/LaunchDaemons/io.homelab.*
sudo chmod 644 /Library/LaunchDaemons/io.homelab.*

# Load services
sudo launchctl load /Library/LaunchDaemons/io.homelab.*
```

---

## 🔧 Troubleshooting

### Service Won't Start
```bash
# Check plist syntax
plutil -lint /Library/LaunchDaemons/io.homelab.colima.plist

# Check file permissions
ls -la /Library/LaunchDaemons/io.homelab.*

# View error logs
sudo log show --predicate 'subsystem == "io.homelab.colima"' --last 1h
```

### Boot Issues
```bash
# Disable problematic service
sudo launchctl unload /Library/LaunchDaemons/io.homelab.colima.plist

# Fix and reload
sudo launchctl load /Library/LaunchDaemons/io.homelab.colima.plist
```

### Service Dependencies
- **Colima** must start before **Immich**
- **Network** must be available for **Tailscale**
- **User session** must exist for some services

---

## 🔗 Related Documentation

- **📖 [Detailed Setup Guide](../docs/SETUP.md#phase-6-automation-setup)** - LaunchD setup walkthrough
- **🔧 [Troubleshooting Guide](../docs/TROUBLESHOOTING.md#emergency-recovery)** - Service recovery procedures
- **🔍 [Diagnostics](../diagnostics/README.md)** - Health checks for services
- **⚙️ [Environment Variables](../docs/ENVIRONMENT.md)** - Service configuration

---

**Service issues?** Check the **🔧 [Troubleshooting Guide](../docs/TROUBLESHOOTING.md)** for recovery procedures.
