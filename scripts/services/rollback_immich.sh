#!/usr/bin/env bash
# Take Immich back to an earlier version, with the database backed up at that
# version, after a person approved the plan (updates_rollback, T2):
#
#   rollback_immich.sh --from v2.7.5 --to v2.1.0 --backup <backup_root>/immich/immich-db-…-v2.1.0.sql.gz
#
# A newer Immich has migrated its database, and an older one can't read it:
# going back means the older version's database, from its backup.
#   1. Stop Immich's server and machine learning, so nothing writes, and back
#      up the database as it is now. If that fails, start them again and stop:
#      nothing has changed.
#   2. Stop the database. Create a new volume (immich-db-<time>) and point
#      IMMICH_DB_VOLUME at it; the volume it ran on stays as it is.
#   3. Start the database on the new volume and restore the backup.
#   4. Set IMMICH_VERSION back, start Immich, and wait until it answers as
#      that version.
# If anything fails after step 2, IMMICH_DB_VOLUME and IMMICH_VERSION go back
# and Immich starts as it was (the new volume is kept to look at). Nothing is
# deleted. Prints ::stage, ::progress and one ::result line.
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
previous=$(immich_db_volume)
if [[ "$previous" == "$IMMICH_FOLDER_VOLUME" ]]; then
    # Still on the folder: its tier must be mounted (a folder isn't proof).
    db_mount=$(immich_tier_mount_of "$IMMICH_DB_DIR")
    [[ -n "$db_mount" ]] && homelab_is_mounted "$db_mount" || {
        log_error "the tier holding $IMMICH_DB_DIR isn't mounted"
        exit 1
    }
    immich_ensure_folder_volume
fi
docker volume inspect "$previous" >/dev/null 2>&1 || {
    log_error "the database's volume $previous doesn't exist"
    exit 1
}

echo "::stage backup"
immich_compose stop "${IMMICH_APP_SERVICES[@]}"
now_out=$(bash "$SCRIPT_DIR/backup_immich_db.sh" 2>&1) || {
    printf '%s\n' "$now_out" | grep -E "ERROR|FATAL|error" | head -5 >&2
    immich_compose up -d --no-deps "${IMMICH_APP_SERVICES[@]}" || true
    log_error "backing up the database as it is now failed: Immich started again, nothing changed"
    exit 1
}
backup_now=$(printf '%s\n' "$now_out" | sed -n 's/^::result .*"path": "\([^"]*\)".*/\1/p' | tail -1)
log_info "Backed up the database at $from first: $backup_now"
echo "::progress 20"

switched=false new=""
put_back() {
    local rc=$?
    trap - EXIT
    [[ $rc -eq 0 ]] && return 0
    if $switched; then
        log_error "the rollback failed: putting $from back as it was"
        immich_compose stop "${IMMICH_APP_SERVICES[@]}" database || true
        immich_set_db_volume "$previous" || true
        immich_set_version "$from" || true
        immich_compose up -d || true
        immich_wait_version "$from" "$WAIT" || true
        log_error "back on $from with its own database ($previous); $new is kept to look at"
    fi
    printf '::result {"from": "%s", "to": "%s", "ok": false, "volume": "%s", "previous_volume": "%s", "backup_now": "%s"}\n' \
        "$from" "$to" "$new" "$previous" "$backup_now"
    exit "$rc"
}
trap put_back EXIT

echo "::stage switch"
immich_compose stop database
new=$(immich_new_volume)
immich_set_db_volume "$new"
switched=true
log_info "The $from database stays on $previous; restoring into $new"
echo "::progress 35"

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
printf '::result {"from": "%s", "to": "%s", "ok": true, "assets": "%s", "restore_errors": "%s", "volume": "%s", "previous_volume": "%s", "backup_now": "%s"}\n' \
    "$from" "$to" "$assets" "$errors" "$new" "$previous" "$backup_now"
