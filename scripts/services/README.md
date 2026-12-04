# 🚀 Services Module

Application layer managing Jellyfin, Plex, Immich, web services, and data import/export.

## 📋 Scripts

### **Container Services**

#### **deploy_containers.sh**
**Purpose**: Deploy and start containerized services (Immich)  
**Usage**: Run during setup and for service recovery  
**Dependencies**: `../infrastructure/compose_wrapper.sh`, Docker runtime

### **Native Applications**

#### **install_jellyfin.sh**
**Purpose**: Install Jellyfin Media Server as native macOS application  
**Usage**: Run during setup for video streaming  
**Dependencies**: Internet connection
**Documentation**: [Jellyfin Setup Guide](../../docs/JELLYFIN.md)

#### **configure_jellyfin.sh**
**Purpose**: Configure Jellyfin to use faststore for metadata/transcoding  
**Usage**: Run after installation to optimize storage paths  
**Dependencies**: Jellyfin installed, faststore mounted

#### **lib/native_app.sh**
**Purpose**: `start_native_app <service>`: start a native app from the manifest safely (the steps the two start scripts share)  
**Usage**: `source scripts/services/lib/native_app.sh` (source it; don't run it)

#### **start_jellyfin_safe.sh**
**Purpose**: Start Jellyfin if it isn't answering  
**Usage**: Called by LaunchD `io.homelab.jellyfin`, or by hand  
**Features**: Steps in `lib/native_app.sh`, values from the manifest (app, health URL, port, data tier). Leaves a running app alone; won't start the app unless its data tier is really mounted; takes the tailnet mapping on its port down while it starts and puts the manifest's mappings back either way; waits up to the app's `start_timeout` in the manifest (default 60 s; Jellyfin 240, since its first start after a reboot takes longer), or `START_TIMEOUT` seconds

#### **install_plex.sh**
**Purpose**: Install Plex Media Server as native macOS application  
**Usage**: Run during setup when Plex is requested  
**Dependencies**: Internet connection
**Documentation**: [Plex Setup Guide](../../docs/PLEX.md)

#### **start_plex_safe.sh**
**Purpose**: Start Plex if it isn't answering  
**Usage**: Called by LaunchD `io.homelab.plex` with `--foreground`, or by hand (returns once Plex answers)  
**Features**: Steps in `lib/native_app.sh`, values from the manifest (app, health URL, port, data tier). Leaves a running app alone; won't start the app unless its data tier is really mounted; takes the tailnet mapping on its port down while it starts and puts the manifest's mappings back either way; waits up to the app's `start_timeout` in the manifest (default 60 s; Jellyfin 240, since its first start after a reboot takes longer), or `START_TIMEOUT` seconds. With `--foreground` it then stays running while the app answers and exits after `WATCH_FAILS` failed checks in a row (default 3, every `WATCH_INTERVAL` = 60 s), so the LaunchD job no longer relaunches every two minutes (D32)

#### **restart_native_app.sh**
**Purpose**: Restart a native app from the manifest (Plex, Jellyfin): quit it, then start it the way its LaunchD job does  
**Usage**: `scripts/services/restart_native_app.sh plex`; run as a job by the MCP `service_restart` tool  
**Features**: Refuses before quitting anything if the app's data tier isn't mounted. Sends TERM to every process of the app's bundle, KILL after `QUIT_TIMEOUT` seconds (default 30), then `start_native_app`. Prints `::stage`/`::progress` lines for the job runner

#### **stop_native_app.sh**
**Purpose**: Stop a native app from the manifest (Plex, Jellyfin) until it's started again  
**Usage**: `scripts/services/stop_native_app.sh plex`; run as a job by the MCP `service_stop` tool, after a person approves the plan  
**Features**: Unloads the app's LaunchD job first (`launchctl bootout`), so its watcher and KeepAlive don't start the app again, then quits it like `restart_native_app.sh`. `service_start` loads the job again, which starts the app; so does a restart of the mini

#### **update_immich.sh**
**Purpose**: Upgrade Immich from one pinned version to another  
**Usage**: `scripts/services/update_immich.sh --from v2.1.0 --to v2.7.5`; run as a job by the MCP `updates_apply` tool, after a person approves the plan  
**Features**:
1. Backs up the database (`backup_immich_db.sh`). If that fails, it stops with nothing changed.
2. Sets `IMMICH_VERSION` in `.env`, that one line only. The file's password is never read.
3. Pulls the server and machine-learning images. If that fails, it puts the version back.
4. Recreates those two containers with `--no-deps`, so the database and Redis are never touched.
5. Waits up to 15 minutes for Immich to answer as the new version. If Immich doesn't come back, it's left as it is, and the job's result names the backup `updates_rollback` would restore.

#### **rollback_immich.sh**
**Purpose**: Take Immich back to an earlier version, with the database backed up at that version  
**Usage**: `scripts/services/rollback_immich.sh --from v2.7.5 --to v2.1.0 --backup <backup_root>/immich/immich-db-…-v2.1.0.sql.gz`; run as a job by the MCP `updates_rollback` tool, after approval  
**Features**:
- It takes only one of homelab's backups made at the target version, and checks it with `gzip -t`.
- The steps:
  1. Stop the server and ML so nothing writes, and back up the database as it is now. If that fails, it starts them again and stops.
  2. Create a new Docker volume and point `IMMICH_DB_VOLUME` at it. The volume the database ran on is kept.
  3. Restore the backup into the new volume and check it has assets.
  4. Set the version and start Immich.
- If anything fails after the switch, both lines go back and Immich starts as it was. Nothing is deleted.

#### **move_immich_db.sh**
**Purpose**: Move Immich's database off the faststore folder (a virtiofs bind into Colima's VM) onto its own Docker volume on Colima's disk  
**Usage**: `scripts/services/move_immich_db.sh --version v2.1.0`; run as a job by the MCP `photos_db_move` tool, after approval  
**Features**:
- The steps:
  1. Stop the server and ML, and back up.
  2. Point `IMMICH_DB_VOLUME` at a new volume.
  3. Restore the backup into it, checking it has every asset the folder had.
  4. Start the same version.
- The folder is left as it was. If anything fails, `IMMICH_DB_VOLUME` goes back to the folder ([docs/IMMICH.md](../../docs/IMMICH.md#the-database)).

#### **lib/immich.sh**
**Purpose**: Shared by the Immich scripts: the compose file and `.env`, the pinned version (`IMMICH_VERSION` only), the database's volume (`IMMICH_DB_VOLUME` only, and the folder as a volume), the version Immich answers with, waiting for it, and restoring a dump as Immich's docs do  
**Features**: Everything defaults to the manifest's Immich. The `IMMICH_*` overrides point the scripts at another stack, which is how `tests/e2e/immich/sandbox.sh` rehearses an upgrade and a rollback on a copy

#### **backup_immich_db.sh**
**Purpose**: Back up Immich's database into the manifest's `storage.backup_root` (`<backup_root>/immich/immich-db-<UTC time>-<version>.sql.gz`)  
**Usage**: `scripts/services/backup_immich_db.sh [--restore-test]`; run as a job by the MCP `photos_backup_db` tool  
**Features**: `pg_dumpall` inside the database container (its own socket, no password), gzipped to a partial file that's kept only after `gzip -t` and the dump's "dump complete" line; mode 0600 in a 0700 folder. Refuses unless the backup folder's tier is mounted (asks `diskutil`), the database container runs, and 5 GB are free. `--restore-test` restores the dump into a throwaway container from the same image (no network, no mounts, 1 GB, removed at the end) and compares its assets with the live database. Immich's own nightly dumps are left alone

#### **configure_plex_direct.sh**
**Purpose**: Configure Plex to use direct mount paths (no symlinks)  
**Usage**: Run during setup to set metadata and transcoding paths  
**Dependencies**: Plex Media Server installed

### **Web Services**

#### **enable_landing.sh**
**Purpose**: Enable landing page with direct service access via Tailscale  
**Usage**: Run during setup and by automation to configure web access  
**Dependencies**: Tailscale, Python 3, `web/index.html`

### **Data Management**

#### **import_takeout.sh**
**Purpose**: Import Google Takeout archives into Immich photo management  
**Usage**: `./scripts/services/import_takeout.sh /path/to/Takeout.zip`  
**Features**: Extracts Google Photos, organizes by date, bulk imports

## 🔗 Module Dependencies

**Depends on**: `core/`, `storage/`, `infrastructure/`  
**Used by**: `automation/`, `media/`

## 📁 Module Architecture

```
scripts/services/
├── deploy_containers.sh    # Container service deployment
├── install_jellyfin.sh     # Jellyfin Media Server setup
├── configure_jellyfin.sh   # Jellyfin storage configuration
├── start_jellyfin_safe.sh  # Safe Jellyfin startup
├── install_plex.sh         # Plex Media Server setup
├── start_plex_safe.sh      # Safe Plex startup
├── restart_native_app.sh   # Quit and start Plex or Jellyfin (service_restart)
├── stop_native_app.sh      # Unload the job, quit the app (service_stop, approved)
├── configure_plex_direct.sh # Plex direct path configuration
├── enable_landing.sh       # Landing page service
├── import_takeout.sh       # Google Takeout import
└── README.md              # This documentation
```

---

**📖 For complete script documentation**: → [**🛠️ Scripts Reference**](../README.md)
