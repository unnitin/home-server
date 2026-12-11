# 💾 Storage Management Guide

Comprehensive guide for managing storage arrays, expansion, backups, and optimization on your Mac mini home server.

## 📋 Storage Architecture Overview

### Three-Tier Storage Design

| Tier | Purpose | Technology | Mount Point | Array Name | Status |
|------|---------|------------|-------------|------------|---------|
| **🚀 Faststore** | Photos/high-speed | NVMe RAID | `/Volumes/faststore` | `faststore` | ✅ **Active** |
| **💾 Warmstore** | Media/good-speed | SSD RAID | `/Volumes/warmstore` | `warmstore` | ✅ **Active** |
| **🗄️ Coldstore** | Archive/capacity | HDD RAID | `/Volumes/coldstore` | `coldstore` | ⚪ Not attached |

### Current Direct Mount Configuration

**Mount Structure** (no symlinks, direct access):
```bash
/Volumes/faststore/          # NVMe RAID array (case-sensitive APFS)
├── immich/                  # Immich: library, upload, thumbs, encoded-video, database (0700), backups
├── plex/                    # Plex metadata, transcoding
├── jellyfin/                # Jellyfin config
└── takeout-downloads/       # Google Takeout zips

/Volumes/warmstore/          # SSD RAID array for media (2.0TB)
├── movies/                  # 10 folders, ~320GB (Plex Movies)
├── tv-shows/               # 25 folders, ~554GB (Plex TV Shows)
├── collections/
├── music/                  # Plex music library
├── staging/{movies,tv-shows,collections,failed}/   # the media watcher's inbox
└── logs/{media-watcher,takeout}/

/Volumes/coldstore/          # HDD RAID array (not attached yet)
```

**Direct Access Benefits**:
- **No symlink complexity** - services access storage directly
- **Better mobile app compatibility** - Immich mobile app works properly
- **Improved performance** - eliminates symlink overhead
- **Simplified permissions** - no symlink permission issues

### Where the layout comes from

Tier mount points and the media layout live in the manifest, `config/homelab.yaml`. `scripts/storage/setup_direct_mounts.sh` (run at login by `io.homelab.storage`) creates missing folders on mounted tiers only; it never creates a mount point and never changes existing files' owner or mode (D22).

### Renaming coldstore (from `Archive`)

The HDD volume was once named `Archive`. Since 2026-11-26 the tier is `coldstore`, mounted at `/Volumes/coldstore`, as `create_hdd_raid.sh` names it. A disk still named `Archive` mounts under that name, not at `/Volumes/coldstore`, so rename it once it's attached. Renaming keeps the data:

```bash
diskutil rename Archive coldstore
```

### RAID Configurations
- **2 disks**: Mirror (RAID1) - 50% capacity, 1-disk fault tolerance
- **4 disks**: RAID10 - 50% capacity, 2-disk fault tolerance
- **Single disk**: JBOD - 100% capacity, no fault tolerance

---

## 🔧 Initial Storage Setup

### Disk Identification
```bash
# List all disks
diskutil list

# Identify disk types and sizes
system_profiler SPSerialATADataType
system_profiler SPNVMeDataType
```

**Example output interpretation**:
```
/dev/disk2 (external, physical):    <-- Use "disk2"
   #:  TYPE NAME       SIZE       IDENTIFIER
   0:  GUID_partition_scheme        *1.0 TB    disk2
   1:  Apple_APFS Container disk2   1.0 TB     disk2s1    <-- Don't use slices
```

### Environment Configuration
```bash
# Required safety gate
export RAID_I_UNDERSTAND_DATA_LOSS=1

# Example configurations
export SSD_DISKS="disk4 disk5"          # 2-disk SSD mirror
export NVME_DISKS="disk2 disk3"         # 2-disk NVMe mirror
export COLD_DISKS="disk6"               # Single HDD

# For 4-disk arrays
export SSD_DISKS="disk4 disk5 disk6 disk7"    # 4-disk RAID10
```

### Creating Arrays

**Automated approach**:
```bash
# Create and format all configured arrays
./scripts/storage/rebuild_storage.sh warmstore faststore coldstore
./scripts/storage/format_and_mount.sh
```

**Step-by-step approach**:
```bash
# Create individual arrays
./scripts/storage/create_ssd_raid.sh       # SSD warmstore
./scripts/storage/create_nvme_raid.sh      # NVMe faststore
./scripts/storage/create_hdd_raid.sh   # HDD coldstore

# Format and mount
./scripts/storage/format_and_mount.sh
```

---

## 📈 Scaling Storage

### Planning Expansion

**Growth scenarios**:
1. **Add new tier**: Add coldstore to existing setup
2. **Expand tier**: 2 disks → 4 disks (rebuild required)
3. **Replace tier**: Upgrade to larger/faster disks

### Expansion Process (2 → 4 Disks)

> ⚠️ **DESTRUCTIVE PROCESS** - Requires backup and restore

**1. Backup existing data**:
```bash
# Backup warmstore to external drive
rsync -av --progress /Volumes/warmstore/ /Volumes/Backup/MediaBackup/

# Verify backup
ls -la /Volumes/Backup/MediaBackup/
```

**2. Update environment**:
```bash
export RAID_I_UNDERSTAND_DATA_LOSS=1
export SSD_DISKS="disk4 disk5 disk6 disk7"  # Add new disks
```

**3. Rebuild array**:
```bash
# This destroys the existing 2-disk array
./scripts/storage/rebuild_storage.sh warmstore
./scripts/storage/format_and_mount.sh
```

**4. Restore data**:
```bash
# Restore from backup using rsync
rsync -av --progress /Volumes/Backup/MediaBackup/ /Volumes/warmstore/
```

**5. Verify**:
```bash
./diagnostics/check_raid_status.sh
./diagnostics/verify_media_paths.sh
```

### Adding New Storage Tier

**Example: Adding coldstore**:
```bash
# Configure new disks
export RAID_I_UNDERSTAND_DATA_LOSS=1
export COLD_DISKS="disk8 disk9"

# Create new array (doesn't affect existing)
./scripts/storage/create_hdd_raid.sh
./scripts/storage/format_and_mount.sh
```

---

## 🔄 Backup & Restore

### Backup Procedures

**External drive backup**:
```bash
# Backup specific array
rsync -av --progress /Volumes/warmstore/ /Volumes/MyBackup/MediaBackup/
rsync -av --progress /Volumes/faststore/ /Volumes/MyBackup/PhotoBackup/

# Check backup progress (dry run first)
rsync --dry-run -av /Volumes/warmstore/ /Volumes/MyBackup/MediaBackup/
```

**What gets backed up**:
- All files and directory structure
- Preserves timestamps and permissions
- Uses rsync for incremental backups
- Excludes temporary and system files

**Backup verification**:
```bash
# Compare source and backup
diff -r /Volumes/warmstore/ /Volumes/MyBackup/MediaBackup/

# Check backup size
du -sh /Volumes/MyBackup/*
```

### Restore Procedures

**Restore from backup**:
```bash
# Restore specific array (dry run first - recommended)
rsync --dry-run -av /Volumes/MyBackup/MediaBackup/ /Volumes/warmstore/

# Actual restore
rsync -av --progress /Volumes/MyBackup/MediaBackup/ /Volumes/warmstore/
```

**Selective restore**:
```bash
# Restore specific folders
rsync -av /Volumes/MyBackup/MediaBackup/Movies/ /Volumes/warmstore/Movies/
rsync -av /Volumes/MyBackup/PhotoBackup/2023/ /Volumes/faststore/2023/
```

### Automated Backup Scripts

**Weekly backup script** (`backup_weekly.sh`):
```bash
#!/bin/bash
BACKUP_ROOT="/Volumes/Backup"
DATE=$(date +%Y%m%d)

# Backup each tier using rsync
rsync -av --progress /Volumes/warmstore/ "$BACKUP_ROOT/Media_$DATE/"
rsync -av --progress /Volumes/faststore/ "$BACKUP_ROOT/Photos_$DATE/"

# Cleanup old backups (keep 4 weeks)
find "$BACKUP_ROOT" -name "Media_*" -mtime +28 -exec rm -rf {} \;
find "$BACKUP_ROOT" -name "Photos_*" -mtime +28 -exec rm -rf {} \;
```

---

## 🔍 Monitoring & Health

### RAID Health Checks
```bash
# Comprehensive RAID status
./diagnostics/check_raid_status.sh

# Manual checks
diskutil appleRAID list
diskutil info /dev/disk5
```

**Healthy output example**:
```
AppleRAID sets (1 found)
================================================================================
Name:                 warmstore
Unique ID:            12345678-1234-1234-1234-123456789ABC
Type:                 Mirror
Status:               Online
Size:                 1.0 TB (1000204886016 Bytes)
Rebuild:              manual
Device Node:          /dev/disk5
```

### Storage Usage Monitoring
```bash
# Quick overview
./diagnostics/verify_media_paths.sh

# Detailed usage
df -h /Volumes/*
du -sh /Volumes/warmstore/*
du -sh /Volumes/faststore/*
```

### Performance Testing
```bash
# Write speed test
dd if=/dev/zero of=/Volumes/faststore/test_file bs=1m count=1000
rm /Volumes/faststore/test_file

# Read speed test
dd if=/Volumes/faststore/large_file of=/dev/null bs=1m
```

### Disk Health
```bash
# Check individual disk health
diskutil info disk4 | grep -E "(SMART|Error)"

# For more detailed SMART data (requires smartctl)
# brew install smartmontools
# sudo smartctl -a /dev/disk4
```

---

## ⚠️ Troubleshooting Storage Issues

### Array Won't Mount

**Check array status**:
```bash
diskutil appleRAID list
diskutil list
```

**Common fixes**:
```bash
# Force mount
sudo diskutil mount /dev/disk5

# Repair filesystem
sudo diskutil verifyVolume /Volumes/warmstore
sudo diskutil repairVolume /Volumes/warmstore
```

### Degraded Array

**Identify failed disk**:
```bash
diskutil appleRAID list
# Look for "Degraded" status or missing members
```

**Rebuild a mirror onto a disk** (a person does this, never a tool). This is how
warmstore's rebuild was started on 2026-12-08, after `DISK01` dropped out (D21,
D33). Give each disk its own enclosure first: in a shared dual-bay dock the
rebuild took the whole set offline at 34% (below).

1. **Copy the data off first.** The rebuild reads the one good disk end to end.
   If that disk fails partway through, the copy is all there is. Check the
   copy: the same file count and bytes, and a second `rsync` pass with nothing
   left to send.
2. **Stop what reads the tier** (for warmstore, Plex and Jellyfin), so the
   rebuild is the only thing reading the disks:
   `scripts/services/stop_native_app.sh plex`.
3. **Check the disk you'll add.** Use `diskutil info diskN | grep -E "Media Name|Block Size"`:
   it must be the disk you mean, and it must show the same block size as its
   twin (512 bytes; D21 shows an enclosure presenting 4096). `diskutil
   appleRAID list` should show the good member Online.
4. **Add it:** `diskutil appleRAID repairMirror <set-UUID> diskN`, with the
   whole disk. diskutil repartitions it as a new member. The set goes offline
   and unmounts for about 20 seconds, then mounts again Degraded, with the new
   member at `0% (Rebuilding)`. The manual says to remove the old, failed
   member afterwards with `diskutil appleRAID remove <member-UUID> <set-UUID>`.
   On 2026-12-08 diskutil dropped it by itself.
5. **Leave it alone until both members are Online.** The rebuild copies the
   whole disk, not just the space in use. Through warmstore's USB dock it ran
   at about 1% every 21 minutes, roughly 36 hours for 2 TB. The MCP tools
   refuse `library_scan` while it runs, and warn about starting Plex or
   Jellyfin.

**If the enclosure drops mid-rebuild.** On 2026-12-09, 12 h 47 min into
warmstore's rebuild, a write to the new member timed out and the dock's bridge
went off the bus ("hardware connection lost" in `log show`). The set ended and
both disks disappeared. The disk being rebuilt holds nothing usable; the good
disk was only read. Expect the rebuild to start again from 0% when both disks
come back. Don't reconnect them together in the same enclosure: bring the good
disk back alone, check the set mounts Degraded with it Online, and rebuild once
the disks have an enclosure each.

### Performance Issues

**Slow array performance**:
1. **Check individual disks**: One slow disk affects entire array
2. **Verify connections**: USB 3.0 vs Thunderbolt vs internal
3. **Check system load**: High CPU/memory usage affects I/O
4. **Consider array type**: Mirror vs RAID10 performance differences

**Optimization tips**:
- Use fastest disks in most active tier (faststore)
- Ensure good cooling for external drives
- Use quality cables and enclosures
- Monitor for thermal throttling

### Data Recovery

**Partial data loss**:
```bash
# Use backup to restore missing files
rsync -av --existing /Volumes/Backup/MediaBackup/ /Volumes/warmstore/

# Find and restore specific files
find /Volumes/Backup -name "missing_file.mkv" -exec cp {} /Volumes/warmstore/ \;
```

**Complete array failure**:
1. **Don't panic**: Data may still be recoverable
2. **Stop using the array**: Prevent further damage
3. **Professional recovery**: Consider data recovery services for critical data
4. **Restore from backup**: Use latest backup if available

---

## 🔄 Maintenance Procedures

### Regular Maintenance (Weekly)

```bash
# Check array health
./diagnostics/check_raid_status.sh

# Monitor disk usage
df -h /Volumes/*

# Verify mounts
./diagnostics/verify_media_paths.sh
```

### Monthly Maintenance

```bash
# Full backup verification (dry run)
rsync --dry-run -av /Volumes/warmstore/ /tmp/backup_test/

# Disk health check
diskutil verifyVolume /Volumes/warmstore
diskutil verifyVolume /Volumes/faststore

# Performance test
dd if=/dev/zero of=/Volumes/warmstore/perf_test bs=1m count=100
rm /Volumes/warmstore/perf_test
```

### Quarterly Maintenance

```bash
# Complete backup refresh
rsync -av --progress /Volumes/warmstore/ /Volumes/Backup/MediaBackup_Q$(date +%q)/
rsync -av --progress /Volumes/faststore/ /Volumes/Backup/PhotoBackup_Q$(date +%q)/

# Array rebuild test (if spare disks available)
# Document the process and timing

# Update documentation
# Record any configuration changes
```

---

## 📊 Optimization Strategies

### Performance Optimization

**Tier assignment**:
- **NVMe (faststore)**: Immich photos, active projects
- **SSD (warmstore)**: Plex media, frequently accessed files
- **HDD (coldstore)**: Archives, backups, rarely accessed data

**File organization**:
```bash
# Optimize by access patterns
/Volumes/faststore/          # Current photos (NVMe)
/Volumes/warmstore/Current/   # Recently added media (SSD)
/Volumes/warmstore/Archive/   # Older media (consider moving to coldstore)
/Volumes/coldstore/         # Long-term storage (HDD)
```

### Capacity Planning

**Monitor growth trends**:
```bash
# Track usage over time
echo "$(date): $(df -h /Volumes/faststore | tail -1)" >> /tmp/storage_growth.log
echo "$(date): $(df -h /Volumes/warmstore | tail -1)" >> /tmp/storage_growth.log
```

**Expansion triggers**:
- **85% full**: Plan expansion
- **90% full**: Execute expansion soon
- **95% full**: Critical - expand immediately

### Cost Optimization

**Storage tier strategy**:
1. **Start small**: 2-disk mirrors for each tier
2. **Expand when needed**: Upgrade to 4-disk RAID10
3. **Move data down**: Archive old content to cheaper storage

**Hardware choices**:
- **NVMe**: Premium for photos (smaller capacity OK)
- **SSD**: Good balance for media (larger capacity)
- **HDD**: Cheapest per GB for archives (largest capacity)

---

## 🔧 Advanced Configuration

### Custom Array Names

```bash
# Override default names
export SSD_RAID_NAME="media_server"
export NVME_RAID_NAME="photo_vault"
export COLD_RAID_NAME="archive_depot"

# Custom mount points
export MEDIA_MOUNT="/Volumes/warmstoreServer"
export PHOTOS_MOUNT="/Volumes/PhotoVault"
export ARCHIVE_MOUNT="/Volumes/coldstoreDepot"
```

### Pre-cleaning Disks

**For problem disks**:
```bash
export CLEAN_BEFORE_RAID=1
export RAID_I_UNDERSTAND_DATA_LOSS=1

# This will completely wipe and repartition disks
./scripts/storage/preclean_disks.sh
./scripts/storage/rebuild_storage.sh warmstore
```

### External Drive Integration

**Single external drives**:
```bash
# Use external drive as coldstore without RAID
export COLD_DISKS=""  # Empty to skip RAID creation

# Mount it: diskutil mounts a volume at /Volumes/<its name>, so name it coldstore
diskutil rename /dev/disk6s1 coldstore   # only if it has another name; keeps the data
diskutil mount /dev/disk6s1
```

---

## 🔗 Related Documentation

- **📋 [Quick Start Guide](QUICKSTART.md)** - Initial storage setup
- **📖 [Detailed Setup Guide](SETUP.md)** - Step-by-step storage configuration
- **⚙️ [Environment Variables](ENVIRONMENT.md)** - Storage configuration reference
- **🔧 [Troubleshooting](TROUBLESHOOTING.md)** - Storage problem solutions
- **📸 [Immich Setup](IMMICH.md)** - Photo storage optimization
- **🎬 [Plex Setup](PLEX.md)** - Media storage optimization

---

**Need help with storage issues?** Check the [🔧 Troubleshooting Guide](TROUBLESHOOTING.md) or run `./diagnostics/check_raid_status.sh` for health checks.
