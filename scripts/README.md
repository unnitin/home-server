# 🛠️ Scripts Directory Reference

**Modular script architecture with clear separation of concerns and dependencies.**

---

## 🏗️ **Modular Architecture Overview**

The scripts are organized into 6 functional modules with layered dependencies:

```
scripts/
├── core/           # 🔧 System bootstrap & environment (6 scripts)
├── storage/        # 💾 RAID & storage management (10 scripts + lib)
├── infrastructure/ # 🏗️ Docker, networking, VPN (7 scripts + lib)
├── services/       # 🚀 Application deployment (10 scripts)
├── automation/     # 🤖 LaunchD & maintenance (3 scripts)
├── media/          # 📁 Media processing (5 scripts)
└── takeout/        # 📸 Google Photos import (4 scripts)
```

**Dependency Flow**: `core` → `storage` → `infrastructure` → `services` → `automation`/`media`

---

## 📋 **Quick Reference Index**

### **🔧 Core Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`core/environment.sh`](core/README.md#environmentsh) | Shared configuration: every `HOMELAB_*` value from the manifest | Sourced by every module |
| [`core/fix_permissions.sh`](core/README.md#fix_permissionssh) | Fix script permissions | Manual maintenance |
| [`core/ensure_power_settings.sh`](core/README.md#ensure_power_settingssh) | Keep the power profile (fixes drift with the sudo rule) | LaunchD io.homelab.powermgmt, infrastructure/configure_power.sh |
| [`core/health_check.sh`](core/README.md#health_checksh) | System health validation | Manual troubleshooting |
| [`core/check_storage_usage.sh`](core/README.md#check_storage_usagesh) | Monitor storage usage | Manual monitoring |
| [`core/install_sudoers.sh`](core/README.md#install_sudoerssh) | Install the scoped sudo rule (exact `pmset` commands only) | `sudo`, by hand at setup |

### **💾 Storage Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`storage/lib/raid_common.sh`](storage/README.md#libraidcommonsh) | RAID utilities library | All RAID creation scripts |
| [`storage/lib/mount_common.sh`](storage/README.md#libmountcommonsh) | Mount checks via diskutil (D22) | storage/setup_direct_mounts.sh, storage/wait_for_storage.sh |
| [`storage/create_ssd_raid.sh`](storage/README.md#create_ssd_raidsh) | Create SSD RAID mirror | setup_full.sh, setup_flags.sh |
| [`storage/create_nvme_raid.sh`](storage/README.md#create_nvme_raidsh) | Create NVMe RAID mirror | setup_full.sh, setup_flags.sh |
| [`storage/create_hdd_raid.sh`](storage/README.md#create_hdd_raidsh) | Create HDD RAID mirror | setup_full.sh, setup_flags.sh |
| [`storage/format_and_mount.sh`](storage/README.md#format_and_mountsh) | Format and mount RAIDs | setup_full.sh, setup_flags.sh |
| [`storage/cleanup_disks.sh`](storage/README.md#cleanup_diskssh) | Prepare disks for RAID | storage/preclean_disks.sh |
| [`storage/preclean_disks.sh`](storage/README.md#preclean_diskssh) | Pre-RAID cleanup | setup_full.sh, setup_flags.sh |
| [`storage/rebuild_storage.sh`](storage/README.md#rebuild_storagesh) | Manual RAID rebuild | Manual use only |
| [`storage/setup_direct_mounts.sh`](storage/README.md#setup_direct_mountssh) | Create missing tier folders on mounted volumes only | LaunchD io.homelab.storage, setup_full.sh |
| [`storage/wait_for_storage.sh`](storage/README.md#wait_for_storagesh) | Wait for the tiers a service needs to be mounted | LaunchD io.homelab.compose.immich (faststore) |

### **🏗️ Infrastructure Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`infrastructure/lib/compose_helpers.sh`](infrastructure/README.md#libcompose_helperssh) | Docker Compose utilities | Various container scripts |
| [`infrastructure/install_docker.sh`](infrastructure/README.md#install_dockersh) | Install Docker runtime | setup_full.sh, setup_flags.sh |
| [`infrastructure/start_docker.sh`](infrastructure/README.md#start_dockersh) | Start Docker runtime | setup_full.sh, setup_flags.sh, LaunchD |
| [`infrastructure/compose_wrapper.sh`](infrastructure/README.md#compose_wrappersh) | Docker Compose wrapper | services/deploy_containers.sh, LaunchD |
| [`infrastructure/install_tailscale.sh`](infrastructure/README.md#install_tailscalesh) | Install VPN service | setup_full.sh, setup_flags.sh |
| [`infrastructure/configure_https.sh`](infrastructure/README.md#configure_httpssh) | Configure HTTPS serving | setup_full.sh, setup_flags.sh |
| [`infrastructure/apply_tailscale_serve.sh`](infrastructure/README.md#apply_tailscale_servesh) | Publish services to the tailnet from `config/tailscale_serve.txt` | services/enable_landing.sh, configure_https.sh |
| [`infrastructure/lib/tailscale.sh`](infrastructure/README.md#libtailscalesh) | Tailscale CLI helpers (finds the Mac app's CLI) | apply_tailscale_serve.sh, configure_https.sh, enable_landing.sh |
| [`infrastructure/configure_power.sh`](infrastructure/README.md#configure_powersh) | Power management setup | setup_full.sh, setup_flags.sh |

### **🚀 Services Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`services/deploy_containers.sh`](services/README.md#deploy_containerssh) | Deploy container services | setup_full.sh, setup_flags.sh |
| [`services/install_jellyfin.sh`](services/README.md#install_jellyfinsh) | Install Jellyfin Media Server | setup_full.sh, setup_flags.sh |
| [`services/configure_jellyfin.sh`](services/README.md#configure_jellyfinsh) | Configure Jellyfin faststore paths | setup_full.sh, Manual |
| [`services/start_jellyfin_safe.sh`](services/README.md#start_jellyfin_safesh) | Safe Jellyfin startup | LaunchD io.homelab.jellyfin |
| [`services/install_plex.sh`](services/README.md#install_plexsh) | Install Plex Media Server | setup_full.sh, setup_flags.sh |
| [`services/start_plex_safe.sh`](services/README.md#start_plex_safesh) | Safe Plex startup | LaunchD io.homelab.plex |
| [`services/lib/native_app.sh`](services/README.md#libnative_appsh) | Start a native app from the manifest safely | start_plex_safe.sh, start_jellyfin_safe.sh |
| [`services/restart_native_app.sh`](services/README.md#restart_native_appsh) | Quit and start a native app (Plex, Jellyfin) | MCP `service_restart` (a job) |
| [`services/stop_native_app.sh`](services/README.md#stop_native_appsh) | Unload a native app's LaunchD job, then quit the app | MCP `service_stop` (a job, after approval) |
| [`services/update_immich.sh`](services/README.md#update_immichsh) | Upgrade Immich from one pinned version to another: back up, pin, pull, recreate the server and ML | MCP `updates_apply` (a job, after approval) |
| [`services/rollback_immich.sh`](services/README.md#rollback_immichsh) | Take Immich back to an earlier version with its database's backup; today's database kept aside | MCP `updates_rollback` (a job, after approval) |
| [`services/move_immich_db.sh`](services/README.md#move_immich_dbsh) | Move Immich's database off the faststore folder onto its own Docker volume | MCP `photos_db_move` (a job, after approval) |
| [`services/lib/immich.sh`](services/README.md#libimmichsh) | Shared by the Immich scripts: where Immich is, its pinned version, waiting for it | Sourced |
| [`services/backup_immich_db.sh`](services/README.md#backup_immich_dbsh) | Back up Immich's database into the backup folder and check it; `--restore-test` restores it into a throwaway container | MCP `photos_backup_db` (a job), and before an Immich upgrade |
| [`services/configure_plex_direct.sh`](services/README.md#configure_plex_directsh) | Configure Plex direct paths | setup_full.sh, Manual |
| [`services/enable_landing.sh`](services/README.md#enable_landingsh) | Landing page service | setup_full.sh, LaunchD |
| [`services/import_takeout.sh`](services/README.md#import_takeoutsh) | Google Takeout import wrapper | Manual |

### **🤖 Automation Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`automation/configure_launchd.sh`](automation/README.md#configure_launchdsh) | LaunchD service setup | setup_full.sh, setup_flags.sh |
| [`automation/check_updates.sh`](automation/README.md#check_updatessh) | Update report (changes nothing) | Manual; the daily LaunchD io.homelab.updatecheck runs `homelab updates offer` |
| [`automation/setup_media_processing.sh`](automation/README.md#setup_media_processingsh) | Media automation setup | setup_full.sh, setup_flags.sh |

### **📁 Media Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`media/processor.sh`](media/README.md#processorsh) | Main media processing orchestrator | media/watcher.sh, Manual |
| [`media/watcher.sh`](media/README.md#watchersh) | File system monitoring | LaunchD io.homelab.media.watcher |
| [`media/process_movie.sh`](media/README.md#process_moviesh) | Movie file processing | media/processor.sh |
| [`media/process_tv_show.sh`](media/README.md#process_tv_showsh) | TV show processing | media/processor.sh |
| [`media/process_collection.sh`](media/README.md#process_collectionsh) | Collection processing | media/processor.sh |

### **📸 Takeout Module**
| Script | Purpose | Used By |
|--------|---------|---------|
| [`takeout/enhanced_takeout_import.sh`](takeout/README.md#enhanced_takeout_importsh) | Enhanced Google Photos import | Manual |
| [`takeout/enhanced_takeout_import.py`](takeout/DOCUMENTATION.md) | Python implementation for import | enhanced_takeout_import.sh, import_takeout_job.sh |
| [`takeout/import_takeout_job.sh`](takeout/README.md#the-import-as-a-job-photos_import_takeout) | The import as a job: non-interactive, installs nothing, progress lines | MCP `photos_import_takeout`, after approval |
| [`takeout/setup_takeout_env.sh`](takeout/README.md#the-import-as-a-job-photos_import_takeout) | Set up the importer's own Python (once, on the mini) | Manual |

---

## 🔑 **Scripts that use sudo**

Nothing the system runs by itself (a LaunchD job, an MCP job) ever waits for a password. Each use of `sudo` is one of three kinds:

| Kind | Scripts | How it runs |
|---|---|---|
| **Unattended, exact commands** | `core/ensure_power_settings.sh` (and the `power_ensure` tool) | `sudo -n` for a command `/etc/sudoers.d/homelab` allows word for word: `pmset -a <setting> <value>` for the manifest's power profile. Without the rule, `sudo -n` fails at once and the script reports what it would have run. Install the rule once with `sudo scripts/core/install_sudoers.sh` |
| **One-time setup, by a person** | `infrastructure/configure_https.sh` (DNS), `infrastructure/configure_power.sh` (settings outside the profile), `infrastructure/install_tailscale.sh`, `core/install_sudoers.sh` | `sudo` with your password, from a terminal. Each skips a change that's already in place, so a re-run with nothing to do asks for nothing |
| **Disks, never automated** | `storage/create_*_raid.sh`, `storage/cleanup_disks.sh`, `storage/format_and_mount.sh` (`storage/lib/raid_common.sh`) | `sudo diskutil …` with your password, behind `RAID_I_UNDERSTAND_DATA_LOSS=1`. There is no sudo rule for `diskutil` and never will be, and no tool runs these |

Scripts that only read or create folders as your user (`storage/setup_direct_mounts.sh`, the start scripts, the media watcher) need no sudo at all. `infrastructure/lib/tailscale.sh` retries a refused `tailscale` call once with `sudo -n`, which never prompts.

## 🔗 **Module Dependencies**

### **Dependency Hierarchy**
```
core/           # Foundation (no dependencies)
  ↑
storage/        # Depends on: core/
  ↑  
infrastructure/ # Depends on: core/, storage/
  ↑
services/       # Depends on: core/, storage/, infrastructure/
  ↑
automation/     # Depends on: all previous modules
  ↑
media/          # Depends on: core/, storage/, services/
```

---

## 📚 **Module Documentation**

Each module has its own detailed README:
- [🔧 Core Module](core/README.md)
- [💾 Storage Module](storage/README.md)  
- [🏗️ Infrastructure Module](infrastructure/README.md)
- [🚀 Services Module](services/README.md)
- [🤖 Automation Module](automation/README.md)
- [📁 Media Module](media/README.md)

---

**💡 This README reflects the new modular architecture. Each module contains focused functionality with clear dependencies.**
