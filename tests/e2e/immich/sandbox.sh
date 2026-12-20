#!/usr/bin/env bash
# Rehearse, on a copy of the database and next to the live Immich (never
# touching it), what the live one would go through: its database moved off
# the faststore folder onto its own volume, an upgrade, and a rollback.
#
#   tests/e2e/immich/sandbox.sh --to v2.7.5 [--keep]
#
# 1. A sandbox folder on the photos tier (<tier>/tmp/immich-sandbox-<time>):
#    an empty media folder with Immich's .immich markers, a database folder,
#    its own .env and compose file (project immich-sandbox, containers
#    immich-sandbox-*, Immich on 127.0.0.1:2284, memory capped). Its database
#    trusts its private network: the restored dump carries the live database's
#    password hash, which the sandbox never knows.
# 2. The database folder as a volume (immich-sandbox-db-folder), as the live
#    one is after the deploy, restored from the newest backup at the live
#    version; then Immich at that version.
# 3. scripts/services/move_immich_db.sh: onto its own volume (photos_db_move).
# 4. scripts/services/update_immich.sh to --to (updates_apply).
# 5. scripts/services/rollback_immich.sh back, with the backup step 4 made
#    (updates_rollback).
# 6. Checks: the versions Immich answers with, the same number of assets
#    throughout, the volumes switched away from kept, the live Immich unchanged.
# 7. The containers, their network and the sandbox's volumes (immich-sandbox-db-*)
#    removed, and the folder deleted (it holds a copy of the photo metadata),
#    unless --keep.
#
# The scripts run exactly as the jobs run them, pointed at the sandbox through
# the IMMICH_* overrides (scripts/services/lib/immich.sh).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
# shellcheck source=../../../scripts/core/environment.sh
source "$REPO/scripts/core/environment.sh"
# shellcheck source=../../../scripts/services/lib/immich.sh
source "$REPO/scripts/services/lib/immich.sh"

TO="" KEEP=false
while [[ $# -gt 0 ]]; do
    case "$1" in
        --to) TO="$2"; shift 2 ;;
        --keep) KEEP=true; shift ;;
        *) log_error "usage: sandbox.sh --to vX.Y.Z [--keep]"; exit 2 ;;
    esac
done
immich_valid_version "$TO" || { log_error "--to vX.Y.Z"; exit 2; }

# --- what's live (read only) ---------------------------------------------------
FROM=$(docker inspect -f '{{.Config.Image}}' immich-server | sed 's/.*://')
DB_IMAGE=$(docker inspect -f '{{.Config.Image}}' immich-db)
immich_valid_version "$FROM" || { log_error "the live Immich isn't pinned: $FROM"; exit 1; }
BACKUP=$(ls -t "$HOMELAB_BACKUP_ROOT"/immich/immich-db-*-"$FROM".sql.gz 2>/dev/null | head -1 || true)
[[ -n "$BACKUP" ]] || { log_error "no backup at $FROM in $HOMELAB_BACKUP_ROOT/immich: run photos_backup_db"; exit 1; }
mount=$(immich_tier_mount_of "$HOMELAB_PHOTOS_LIBRARY")
homelab_is_mounted "$mount" || { log_error "$mount isn't mounted"; exit 1; }
if curl -s -m 2 -o /dev/null http://127.0.0.1:2284/; then
    log_error "something already answers on 127.0.0.1:2284"
    exit 1
fi
if docker volume ls -q | grep -q '^immich-sandbox-db'; then
    log_error "sandbox volumes are left from an earlier run: docker volume ls"
    exit 1
fi

STAMP=$(date -u '+%Y%m%dT%H%M%SZ')
SANDBOX="$mount/tmp/immich-sandbox-$STAMP"
LOG="$mount/tmp/immich-sandbox-$STAMP.log"
mkdir -p "$SANDBOX"
chmod 700 "$SANDBOX"
exec > >(tee -a "$LOG") 2>&1
log_info "Sandbox $SANDBOX: the folder -> its own volume, $FROM -> $TO -> $FROM, from $(basename "$BACKUP")"

for d in library upload thumbs encoded-video profile backups; do
    mkdir -p "$SANDBOX/media/$d"
    echo "This folder is used by Immich (sandbox)." >"$SANDBOX/media/$d/.immich"
done
mkdir -m 700 "$SANDBOX/database" "$SANDBOX/backups"
cat >"$SANDBOX/.env" <<EOF
IMMICH_DB_PASSWORD=sandbox-$(openssl rand -hex 8)
IMMICH_VERSION=$FROM
EOF
chmod 600 "$SANDBOX/.env"
cat >"$SANDBOX/docker-compose.yml" <<EOF
# A throwaway Immich for tests/e2e/immich/sandbox.sh. Never the live one.
services:
  immich-server:
    image: ghcr.io/immich-app/immich-server:\${IMMICH_VERSION}
    container_name: immich-sandbox-server
    depends_on: [redis, database]
    environment:
      - DB_HOST=database
      - DB_PORT=5432
      - DB_DATABASE=immich
      - DB_USERNAME=postgres
      - DB_PASSWORD=\${IMMICH_DB_PASSWORD}
      - REDIS_HOST=redis
      - IMMICH_MEDIA_LOCATION=/photos
      - IMMICH_MACHINE_LEARNING_ENABLED=false
    volumes:
      - $SANDBOX/media:/photos
    ports:
      - "127.0.0.1:2284:2283"
    mem_limit: 1536m
  immich-machine-learning:
    image: ghcr.io/immich-app/immich-machine-learning:\${IMMICH_VERSION}
    container_name: immich-sandbox-ml
    mem_limit: 512m
  redis:
    image: redis:7-alpine
    container_name: immich-sandbox-redis
    mem_limit: 128m
  database:
    image: $DB_IMAGE
    container_name: immich-sandbox-db
    # The image's own config gives Postgres 512 MB of shared buffers; under a
    # cap, a migration's peak then gets it killed. 128 MB keeps it inside.
    command: ["postgres", "-c", "config_file=/etc/postgresql/postgresql.conf", "-c", "shared_buffers=128MB"]
    environment:
      - POSTGRES_DB=immich
      - POSTGRES_USER=postgres
      - POSTGRES_PASSWORD=\${IMMICH_DB_PASSWORD}
      - POSTGRES_HOST_AUTH_METHOD=trust
    shm_size: 128mb
    volumes:
      - pgdata:/var/lib/postgresql/data
    mem_limit: 1536m
volumes:
  pgdata:
    external: true
    name: \${IMMICH_DB_VOLUME:-immich-sandbox-db-folder}
EOF

# From here every IMMICH_* points at the sandbox, for this script and the ones
# it runs. HOMELAB_BACKUP_ROOT too: their backups land in the sandbox.
export IMMICH_COMPOSE_FILE="$SANDBOX/docker-compose.yml" IMMICH_ENV_FILE="$SANDBOX/.env" \
    IMMICH_PROJECT=immich-sandbox IMMICH_URL=http://127.0.0.1:2284 \
    IMMICH_DB_CONTAINER=immich-sandbox-db IMMICH_SERVER_CONTAINER=immich-sandbox-server \
    IMMICH_DB_DIR="$SANDBOX/database" IMMICH_FOLDER_VOLUME=immich-sandbox-db-folder \
    IMMICH_VOLUME_PREFIX=immich-sandbox-db HOMELAB_BACKUP_ROOT="$SANDBOX/backups"

results=()
check() {  # check NAME OK DETAIL
    local mark=FAIL
    [[ "$2" == true ]] && mark=PASS
    results+=("$mark  $1: $3")
    echo "$mark  $1: $3"
}
is() { [[ "$1" == "$2" ]] && echo true || echo false; }
teardown() {
    if printf '%s\n' "${results[@]+"${results[@]}"}" | grep -q '^FAIL'; then
        for c in immich-sandbox-db immich-sandbox-server; do
            echo "--- docker logs --tail 40 $c"
            docker logs --tail 40 "$c" 2>&1 | cut -c1-300
        done
    fi
    immich_compose down --remove-orphans >/dev/null 2>&1 || true
    if $KEEP; then
        log_info "Kept $SANDBOX and the immich-sandbox-db-* volumes (--keep)"
        return
    fi
    docker volume ls -q | grep '^immich-sandbox-db' | while read -r v; do
        docker volume rm "$v" >/dev/null && log_info "Removed volume $v"
    done
    if [[ "$SANDBOX" == "$mount"/tmp/immich-sandbox-* ]]; then
        rm -rf "$SANDBOX"
        log_info "Removed $SANDBOX"
    fi
}
trap teardown EXIT
trap 'exit 130' INT TERM  # stopped: still tear down
started=$(date +%s)
result_of() { printf '%s\n' "$1" | sed -n "s/^::result .*\"$2\": \"\\([^\"]*\\)\".*/\\1/p" | tail -1; }

# --- 2. the copy, on the folder, at the live version ---------------------------
immich_ensure_folder_volume
immich_compose up -d database
immich_wait_fresh_db immich-sandbox-db
immich_restore_dump "$BACKUP" immich-sandbox-db "$SANDBOX/restore.err"
base=$(immich_count immich-sandbox-db asset)
check "The copy on the folder has the backup's assets" "$([[ -n "$base" && "$base" != 0 ]] && echo true || echo false)" \
    "$base assets, $(grep -c ERROR "$SANDBOX/restore.err" || true) restore errors"
immich_compose up -d
immich_wait_version "$FROM" 600 && ok=true || ok=false
check "The sandbox Immich answers as $FROM" "$ok" "$(immich_running_version)"

# --- 3. the move, as photos_db_move's job runs it --------------------------------
mv_out=$(bash "$REPO/scripts/services/move_immich_db.sh" --version "$FROM" 2>&1) && mv_rc=0 || mv_rc=$?
printf '%s\n' "$mv_out" | sed 's/^/  move: /'
moved_to=$(immich_db_volume)
check "move_immich_db.sh onto its own volume" \
    "$([[ $mv_rc -eq 0 && "$moved_to" == immich-sandbox-db-2* && "$(immich_running_version)" == "$FROM" ]] && echo true || echo false)" \
    "rc $mv_rc, IMMICH_DB_VOLUME=$moved_to, answers $(immich_running_version)"
check "The move keeps every asset" "$(is "$(immich_count immich-sandbox-db asset)" "$base")" \
    "$(immich_count immich-sandbox-db asset) of $base"
check "The folder is left as it was" "$([[ -f "$SANDBOX/database/PG_VERSION" ]] && echo true || echo false)" \
    "$(ls "$SANDBOX/database" | wc -l | tr -d ' ') entries in $SANDBOX/database"

# --- 4. the upgrade, as updates_apply's job runs it -------------------------------
up_out=$(bash "$REPO/scripts/services/update_immich.sh" --from "$FROM" --to "$TO" 2>&1) && up_rc=0 || up_rc=$?
printf '%s\n' "$up_out" | sed 's/^/  update: /'
check "update_immich.sh $FROM -> $TO" "$([[ $up_rc -eq 0 && "$(immich_running_version)" == "$TO" ]] && echo true || echo false)" \
    "rc $up_rc, answers $(immich_running_version), pinned $(immich_pinned_version)"
check "The upgrade keeps every asset" "$(is "$(immich_count immich-sandbox-db asset)" "$base")" \
    "$(immich_count immich-sandbox-db asset) of $base"
pre=$(result_of "$up_out" backup)
check "It backed up the database first" "$([[ -f "$pre" && "$pre" == *"-$FROM.sql.gz" ]] && echo true || echo false)" \
    "$(basename "${pre:-none}")"
denied=$(docker logs immich-sandbox-db 2>&1 | grep -c "Permission denied" || true)
check "No permission errors on the volume" "$(is "$denied" 0)" "$denied in the database's log"

# --- 5. the rollback, as updates_rollback's job runs it -------------------------
if [[ -f "$pre" ]]; then
    rb_out=$(bash "$REPO/scripts/services/rollback_immich.sh" --from "$TO" --to "$FROM" --backup "$pre" 2>&1) && rb_rc=0 || rb_rc=$?
    printf '%s\n' "$rb_out" | sed 's/^/  rollback: /'
    check "rollback_immich.sh $TO -> $FROM" "$([[ $rb_rc -eq 0 && "$(immich_running_version)" == "$FROM" ]] && echo true || echo false)" \
        "rc $rb_rc, answers $(immich_running_version), pinned $(immich_pinned_version), on $(immich_db_volume)"
    check "The rollback restores every asset" "$(is "$(immich_count immich-sandbox-db asset)" "$base")" \
        "$(immich_count immich-sandbox-db asset) of $base"
    check "The $TO database's volume is kept" "$(docker volume inspect "$moved_to" >/dev/null 2>&1 && echo true || echo false)" \
        "$moved_to"
    now_backup=$(result_of "$rb_out" backup_now)
    check "It backed up the $TO database first" "$([[ -f "$now_backup" && "$now_backup" == *"-$TO.sql.gz" ]] && echo true || echo false)" \
        "$(basename "${now_backup:-none}")"
fi

# --- 6. the live Immich, untouched ----------------------------------------------
live=$(IMMICH_URL=http://127.0.0.1:2283 immich_running_version)
live_mount=$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Type}} {{.Source}}{{end}}{{end}}' immich-db)
check "The live Immich still answers as $FROM, on its own database" \
    "$([[ "$live" == "$FROM" && "$live_mount" != *sandbox* ]] && echo true || echo false)" "${live:-nothing}; $live_mount"

echo
echo "Sandbox run: $(( $(date +%s) - started ))s, log $LOG"
failed=0
for r in "${results[@]}"; do [[ "$r" == FAIL* ]] && failed=$((failed + 1)); done
echo "SANDBOX: $([[ $failed -eq 0 ]] && echo PASS || echo "FAIL ($failed)")"
[[ $failed -eq 0 ]]
