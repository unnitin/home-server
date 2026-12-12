#!/usr/bin/env bash
# Upgrade Immich from one pinned version to another, after a person approved
# the plan (updates_apply, T2):
#
#   update_immich.sh --from v2.1.0 --to v2.7.5
#
#   1. Back up the database (backup_immich_db.sh). If that fails, stop:
#      nothing has changed.
#   2. Set IMMICH_VERSION in Immich's .env (that one line only).
#   3. Pull the new server and machine-learning images. If that fails, set
#      the version back: nothing else has changed.
#   4. Recreate those two containers on the new version (--no-deps: the
#      database and Redis are never touched). Immich migrates its database as
#      it starts, which only restoring the backup undoes (rollback_immich.sh).
#   5. Wait until Immich answers as the new version.
#
# If Immich doesn't come back, it's left as it is for a person to look at:
# going back is its own approved plan (updates_rollback), which restores the
# backup from step 1. Prints ::stage, ::progress and one ::result line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "${SCRIPT_DIR}/../core/environment.sh"
# shellcheck source=lib/immich.sh
source "${SCRIPT_DIR}/lib/immich.sh"

usage() { log_error "usage: update_immich.sh --from vX.Y.Z --to vX.Y.Z"; exit 2; }
[[ $# -eq 4 && "$1" == --from && "$3" == --to ]] || usage
from="$2" to="$4"
immich_valid_version "$from" && immich_valid_version "$to" || usage
WAIT="${IMMICH_UPGRADE_WAIT:-900}"

pinned=$(immich_pinned_version)
[[ "$pinned" == "$from" ]] || {
    log_error "IMMICH_VERSION is ${pinned:-not set}, not $from: the plan no longer matches"
    exit 1
}
running=$(immich_running_version)
[[ "$running" == "$from" ]] || {
    log_error "Immich answers as ${running:-nothing}, not $from: nothing changed"
    exit 1
}

echo "::stage backup"
backup_out=$(bash "$SCRIPT_DIR/backup_immich_db.sh" 2>&1) || {
    printf '%s\n' "$backup_out" | grep -E "ERROR|FATAL|error" | head -5 >&2
    log_error "the backup failed: nothing changed"
    exit 1
}
backup=$(printf '%s\n' "$backup_out" | sed -n 's/^::result .*"path": "\([^"]*\)".*/\1/p' | tail -1)
log_info "Backed up the database at $from: $backup"
echo "::progress 30"

echo "::stage pin"
immich_set_version "$to"

echo "::stage pull"
if ! immich_compose pull "${IMMICH_APP_SERVICES[@]}"; then
    immich_set_version "$from"
    log_error "pulling the $to images failed: IMMICH_VERSION is back to $from, nothing else changed"
    exit 1
fi
echo "::progress 60"

echo "::stage restart"
immich_compose up -d --no-deps "${IMMICH_APP_SERVICES[@]}"
echo "::progress 70"

echo "::stage migrate"
if ! immich_wait_version "$to" "$WAIT"; then
    log_error "Immich $to didn't come back. It's left as it is: service_logs(service='immich') shows why, and updates_rollback goes back to $from with $backup"
    printf '::result {"from": "%s", "to": "%s", "backup": "%s", "now": "%s", "ok": false}\n' \
        "$from" "$to" "$backup" "$(immich_running_version)"
    exit 1
fi
echo "::progress 100"
printf '::result {"from": "%s", "to": "%s", "backup": "%s", "now": "%s", "ok": true}\n' \
    "$from" "$to" "$backup" "$to"
