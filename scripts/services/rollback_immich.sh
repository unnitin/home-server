#!/usr/bin/env bash
# Take Immich back to an earlier version, with the database backed up at that
# version, after a person approved the plan (updates_rollback, T2):
#
#   rollback_immich.sh --from v2.7.5 --to v2.1.0 --backup <backup_root>/immich/immich-db-…-v2.1.0.sql.gz
#
# A newer Immich has migrated its database, and an older one can't read it:
# going back means the older version's database, from its backup.
#   1. Back up the database as it is now (backup_immich_db.sh). If that fails,
#      stop: nothing has changed.
#   2. Stop Immich: the server, machine learning and the database.
#   3. Move the database folder aside, to database.before-rollback-<time>.
#      It's renamed, never deleted.
#   4. Start the database on a new, empty folder and restore the backup.
#   5. Set IMMICH_VERSION back, start Immich, and wait until it answers as
#      that version.
# If anything fails after step 3, the folder moved aside is put back (the new
# one is kept as database.failed-restore-<time>), the version set back, and
# Immich started as it was. Prints ::stage, ::progress and one ::result line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "${SCRIPT_DIR}/../core/environment.sh"
# shellcheck source=lib/immich.sh
source "${SCRIPT_DIR}/lib/immich.sh"

usage() { log_error "usage: rollback_immich.sh --from vX.Y.Z --to vX.Y.Z --backup FILE"; exit 2; }
[[ $# -eq 6 && "$1" == --from && "$3" == --to && "$5" == --backup ]] || usage
from="$2" to="$4" backup="$6"
immich_valid_version "$from" && immich_valid_version "$to" || usage
WAIT="${IMMICH_UPGRADE_WAIT:-900}"

# The backup: one of ours, made at the version going back to, and whole.
[[ "$backup" == "${HOMELAB_BACKUP_ROOT:-/nonexistent}/immich/immich-db-"*"-$to.sql.gz" ]] || {
    log_error "$backup isn't a backup of the database at $to in the backup folder"
    exit 1
}
[[ -f "$backup" ]] || { log_error "$backup doesn't exist"; exit 1; }
gzip -t "$backup" || { log_error "$backup is damaged"; exit 1; }

pinned=$(immich_pinned_version)
[[ "$pinned" == "$from" ]] || {
    log_error "IMMICH_VERSION is ${pinned:-not set}, not $from: the plan no longer matches"
    exit 1
}
# A folder under /Volumes isn't proof: the tier holding the database must be mounted.
db_mount=$(immich_tier_mount_of "$IMMICH_DB_DIR")
[[ -n "$db_mount" ]] && homelab_is_mounted "$db_mount" || {
    log_error "the tier holding $IMMICH_DB_DIR isn't mounted"
    exit 1
}
[[ -d "$IMMICH_DB_DIR" ]] || { log_error "no database folder at $IMMICH_DB_DIR"; exit 1; }
aside="$IMMICH_DB_DIR.before-rollback-$(date -u '+%Y%m%dT%H%M%SZ')"
[[ ! -e "$aside" ]] || { log_error "$aside already exists"; exit 1; }

echo "::stage backup"
now_out=$(bash "$SCRIPT_DIR/backup_immich_db.sh" 2>&1) || {
    printf '%s\n' "$now_out" | grep -E "ERROR|FATAL|error" | head -5 >&2
    log_error "backing up the database as it is now failed: nothing changed"
    exit 1
}
backup_now=$(printf '%s\n' "$now_out" | sed -n 's/^::result .*"path": "\([^"]*\)".*/\1/p' | tail -1)
log_info "Backed up the database at $from first: $backup_now"
echo "::progress 20"

moved=false
put_back() {
    local rc=$?
    trap - EXIT
    [[ $rc -eq 0 ]] && return 0
    if $moved; then
        log_error "the rollback failed: putting $from back as it was"
        immich_compose stop "${IMMICH_APP_SERVICES[@]}" database || true
        if [[ -d "$IMMICH_DB_DIR" ]]; then
            mv "$IMMICH_DB_DIR" "$IMMICH_DB_DIR.failed-restore-$(date -u '+%Y%m%dT%H%M%SZ')"
        fi
        mv "$aside" "$IMMICH_DB_DIR"
        immich_set_version "$from" || true
        immich_compose up -d || true
        immich_wait_version "$from" "$WAIT" || true
        log_error "back on $from with its own database; nothing was lost"
    fi
    printf '::result {"from": "%s", "to": "%s", "ok": false, "backup_now": "%s"}\n' \
        "$from" "$to" "$backup_now"
    exit "$rc"
}
trap put_back EXIT

echo "::stage stop"
immich_compose stop "${IMMICH_APP_SERVICES[@]}" database
echo "::progress 30"

echo "::stage set-aside"
mv "$IMMICH_DB_DIR" "$aside"
moved=true
mkdir -m 700 "$IMMICH_DB_DIR"
log_info "Moved the $from database to $aside"
echo "::progress 40"

echo "::stage restore"
immich_compose up -d --no-deps database
immich_wait_fresh_db "$IMMICH_DB_CONTAINER"
errfile="$(dirname "$backup")/.rollback-restore-$$.err"
immich_restore_dump "$backup" "$IMMICH_DB_CONTAINER" "$errfile"
errors=$(grep -c "ERROR" "$errfile" || true)
rm -f "$errfile"
assets=$(immich_count "$IMMICH_DB_CONTAINER" asset)
[[ -n "$assets" && "$assets" != "0" ]] || {
    log_error "the restored database has no assets ($errors errors)"
    exit 1
}
log_info "Restored $assets assets from $backup ($errors errors)"
echo "::progress 70"

echo "::stage start"
immich_set_version "$to"
immich_compose up -d
immich_wait_version "$to" "$WAIT"
echo "::progress 100"
printf '::result {"from": "%s", "to": "%s", "ok": true, "assets": "%s", "restore_errors": "%s", "set_aside": "%s", "backup_now": "%s"}\n' \
    "$from" "$to" "$assets" "$errors" "$aside" "$backup_now"
