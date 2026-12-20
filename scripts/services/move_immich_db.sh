#!/usr/bin/env bash
# Move Immich's database off the folder on faststore onto its own Docker volume
# on Colima's disk, after a person approved the plan (photos_db_move, T2):
#
#   move_immich_db.sh --version v2.1.0
#
# Why: the folder reaches Colima's VM over virtiofs, and Postgres there failed
# during an upgrade's migrations in the sandbox (tests/e2e/immich/sandbox.sh);
# on a volume it didn't.
#   1. Stop Immich's server and machine learning, so nothing writes, and back
#      up the database. If that fails, start them again and stop: nothing has
#      changed.
#   2. Stop the database. Create a new volume (immich-db-<time>) and point
#      IMMICH_DB_VOLUME at it. The folder isn't touched.
#   3. Start the database on the new volume, restore the backup, and check it
#      has as many assets as before.
#   4. Start Immich and wait until it answers as the same version.
# If anything fails after step 2, IMMICH_DB_VOLUME goes back to the folder and
# Immich starts as it was (the new volume is kept to look at). Nothing is
# deleted. Prints ::stage, ::progress and one ::result line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "${SCRIPT_DIR}/../core/environment.sh"
# shellcheck source=lib/immich.sh
source "${SCRIPT_DIR}/lib/immich.sh"

usage() { log_error "usage: move_immich_db.sh --version vX.Y.Z"; exit 2; }
[[ $# -eq 2 && "$1" == --version ]] || usage
version="$2"
immich_valid_version "$version" || usage
WAIT="${IMMICH_UPGRADE_WAIT:-900}"

pinned=$(immich_pinned_version)
running=$(immich_running_version)
[[ "$pinned" == "$version" && "$running" == "$version" ]] || {
    log_error "Immich is pinned to ${pinned:-nothing} and answers as ${running:-nothing}, not $version: the plan no longer matches"
    exit 1
}
previous=$(immich_db_volume)
[[ "$previous" == "$IMMICH_FOLDER_VOLUME" ]] || {
    log_error "the database already runs on its own volume, $previous: nothing to move"
    exit 1
}
db_mount=$(immich_tier_mount_of "$IMMICH_DB_DIR")
[[ -n "$db_mount" ]] && homelab_is_mounted "$db_mount" || {
    log_error "the tier holding $IMMICH_DB_DIR isn't mounted"
    exit 1
}
immich_ensure_folder_volume

echo "::stage backup"
immich_compose stop "${IMMICH_APP_SERVICES[@]}"
backup_out=$(bash "$SCRIPT_DIR/backup_immich_db.sh" 2>&1) || {
    printf '%s\n' "$backup_out" | grep -E "ERROR|FATAL|error" | head -5 >&2
    immich_compose up -d --no-deps "${IMMICH_APP_SERVICES[@]}" || true
    log_error "the backup failed: Immich started again, nothing changed"
    exit 1
}
backup=$(printf '%s\n' "$backup_out" | sed -n 's/^::result .*"path": "\([^"]*\)".*/\1/p' | tail -1)
before=$(immich_count "$IMMICH_DB_CONTAINER" asset)
log_info "Backed up the database ($before assets): $backup"
echo "::progress 25"

switched=false new=""
put_back() {
    local rc=$?
    trap - EXIT
    [[ $rc -eq 0 ]] && return 0
    if $switched; then
        log_error "the move failed: putting the database back on the folder"
        immich_compose stop "${IMMICH_APP_SERVICES[@]}" database || true
        immich_set_db_volume "$previous" || true
        immich_compose up -d || true
        immich_wait_version "$version" "$WAIT" || true
        log_error "back on $IMMICH_DB_DIR as it was; nothing was lost, and $new is kept to look at"
    fi
    printf '::result {"version": "%s", "ok": false, "volume": "%s", "previous_volume": "%s", "backup": "%s"}\n' \
        "$version" "$new" "$previous" "$backup"
    exit "$rc"
}
trap put_back EXIT

echo "::stage switch"
immich_compose stop database
new=$(immich_new_volume)
immich_set_db_volume "$new"
switched=true
echo "::progress 35"

echo "::stage restore"
immich_compose up -d --no-deps database
immich_wait_fresh_db "$IMMICH_DB_CONTAINER"
errfile="$(dirname "$backup")/.move-restore-$$.err"
immich_restore_dump "$backup" "$IMMICH_DB_CONTAINER" "$errfile"
errors=$(grep -c "ERROR" "$errfile" || true)
rm -f "$errfile"
after=$(immich_count "$IMMICH_DB_CONTAINER" asset)
[[ -n "$after" && "$after" == "$before" ]] || {
    log_error "the new volume has ${after:-no} assets, not $before ($errors restore errors)"
    exit 1
}
log_info "Restored all $after assets into $new ($errors errors)"
echo "::progress 70"

echo "::stage start"
immich_compose up -d
immich_wait_version "$version" "$WAIT"
echo "::progress 100"
printf '::result {"version": "%s", "ok": true, "assets": "%s", "restore_errors": "%s", "volume": "%s", "previous_volume": "%s", "backup": "%s"}\n' \
    "$version" "$after" "$errors" "$new" "$previous" "$backup"
