#!/usr/bin/env bash
# Rehearse an Immich upgrade and rollback on a copy of the database, next to
# the live Immich and never touching it:
#
#   tests/e2e/immich/sandbox.sh --to v2.7.5 [--keep]
#
# 1. A sandbox folder on the photos tier (<tier>/tmp/immich-sandbox-<time>):
#    an empty media folder with Immich's .immich markers, an empty database
#    folder, its own .env and compose file (project immich-sandbox,
#    containers immich-sandbox-*, Immich on 127.0.0.1:2284, memory capped).
#    Its database trusts its private network: the restored dump carries the
#    live database's password hash, which the sandbox never knows.
# 2. The database restored from the newest backup at the live version
#    (backup_immich_db.sh's), then Immich at that version.
# 3. scripts/services/update_immich.sh to --to, as the updates_apply job runs
#    it, pointed at the sandbox through the IMMICH_* overrides.
# 4. scripts/services/rollback_immich.sh back, with the backup step 3 made.
# 5. Checks: the versions Immich answers with, the same number of assets
#    throughout, and the database folder moved aside, kept.
# 6. The containers and their network removed, and the folder deleted (it
#    holds a copy of the photo metadata), unless --keep.
#
# Writes OUT (default: the sandbox's parent)/immich-sandbox-<time>.log.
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

STAMP=$(date -u '+%Y%m%dT%H%M%SZ')
SANDBOX="$mount/tmp/immich-sandbox-$STAMP"
LOG="$mount/tmp/immich-sandbox-$STAMP.log"
mkdir -p "$SANDBOX"
chmod 700 "$SANDBOX"
exec > >(tee -a "$LOG") 2>&1
log_info "Sandbox $SANDBOX: $FROM -> $TO -> $FROM, from $(basename "$BACKUP")"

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
      - $SANDBOX/database:/var/lib/postgresql/data
    mem_limit: 1536m
EOF

# From here every IMMICH_* points at the sandbox, for this script and the two
# it runs. HOMELAB_BACKUP_ROOT too: their backups land in the sandbox.
export IMMICH_COMPOSE_FILE="$SANDBOX/docker-compose.yml" IMMICH_ENV_FILE="$SANDBOX/.env" \
    IMMICH_PROJECT=immich-sandbox IMMICH_URL=http://127.0.0.1:2284 \
    IMMICH_DB_CONTAINER=immich-sandbox-db IMMICH_SERVER_CONTAINER=immich-sandbox-server \
    IMMICH_DB_DIR="$SANDBOX/database" HOMELAB_BACKUP_ROOT="$SANDBOX/backups"

results=()
check() {  # check NAME OK DETAIL
    local mark=FAIL
    [[ "$2" == true ]] && mark=PASS
    results+=("$mark  $1: $3")
    echo "$mark  $1: $3"
}
teardown() {
    if printf '%s\n' "${results[@]+"${results[@]}"}" | grep -q '^FAIL'; then
        for c in immich-sandbox-db immich-sandbox-server; do
            echo "--- docker logs --tail 40 $c"
            docker logs --tail 40 "$c" 2>&1 | cut -c1-300
        done
    fi
    immich_compose down --remove-orphans >/dev/null 2>&1 || true
    if $KEEP; then
        log_info "Kept $SANDBOX (--keep): remove it with the containers gone"
    elif [[ "$SANDBOX" == "$mount"/tmp/immich-sandbox-* ]]; then
        rm -rf "$SANDBOX"
        log_info "Removed $SANDBOX"
    fi
}
trap teardown EXIT
trap 'exit 130' INT TERM  # stopped: still tear down

# --- 2. the copy, at the live version ------------------------------------------
started=$(date +%s)
immich_compose up -d database
immich_wait_fresh_db immich-sandbox-db
immich_restore_dump "$BACKUP" immich-sandbox-db "$SANDBOX/restore.err"
base=$(immich_count immich-sandbox-db asset)
check "The copy has the backup's assets" "$([[ -n "$base" && "$base" != 0 ]] && echo true || echo false)" \
    "$base assets, $(grep -c ERROR "$SANDBOX/restore.err" || true) restore errors"
immich_compose up -d
immich_wait_version "$FROM" 600 && ok=true || ok=false
check "The sandbox Immich answers as $FROM" "$ok" "$(immich_running_version)"

# --- 3. the upgrade, as the job runs it ------------------------------------------
up_out=$(bash "$REPO/scripts/services/update_immich.sh" --from "$FROM" --to "$TO" 2>&1) && up_rc=0 || up_rc=$?
printf '%s\n' "$up_out" | sed 's/^/  update: /'
now=$(immich_running_version)
after_up=$(immich_count immich-sandbox-db asset)
check "update_immich.sh $FROM -> $TO" "$([[ $up_rc -eq 0 && "$now" == "$TO" ]] && echo true || echo false)" \
    "rc $up_rc, answers ${now:-nothing}, pinned $(immich_pinned_version)"
check "The upgrade keeps every asset" "$([[ "$after_up" == "$base" ]] && echo true || echo false)" \
    "$after_up of $base"
pre=$(printf '%s\n' "$up_out" | sed -n 's/^::result .*"backup": "\([^"]*\)".*/\1/p' | tail -1)
check "It backed up the database first" "$([[ -f "$pre" && "$pre" == *"-$FROM.sql.gz" ]] && echo true || echo false)" \
    "$(basename "${pre:-none}")"

# --- 4. the rollback, with that backup -------------------------------------------
if [[ -f "$pre" ]]; then
    rb_out=$(bash "$REPO/scripts/services/rollback_immich.sh" --from "$TO" --to "$FROM" --backup "$pre" 2>&1) && rb_rc=0 || rb_rc=$?
    printf '%s\n' "$rb_out" | sed 's/^/  rollback: /'
    now=$(immich_running_version)
    after_rb=$(immich_count immich-sandbox-db asset)
    check "rollback_immich.sh $TO -> $FROM" "$([[ $rb_rc -eq 0 && "$now" == "$FROM" ]] && echo true || echo false)" \
        "rc $rb_rc, answers ${now:-nothing}, pinned $(immich_pinned_version)"
    check "The rollback restores every asset" "$([[ "$after_rb" == "$base" ]] && echo true || echo false)" \
        "$after_rb of $base"
    aside=$(ls -d "$SANDBOX"/database.before-rollback-* 2>/dev/null | head -1 || true)
    check "The $TO database is kept aside, not deleted" "$([[ -n "$aside" && -n "$(ls -A "$aside")" ]] && echo true || echo false)" \
        "$(basename "${aside:-none}")"
    now_backup=$(printf '%s\n' "$rb_out" | sed -n 's/^::result .*"backup_now": "\([^"]*\)".*/\1/p' | tail -1)
    check "It backed up the $TO database first" "$([[ -f "$now_backup" && "$now_backup" == *"-$TO.sql.gz" ]] && echo true || echo false)" \
        "$(basename "${now_backup:-none}")"
fi

# --- 5. the live Immich, untouched ----------------------------------------------
live=$(IMMICH_URL=http://127.0.0.1:2283 immich_running_version)
check "The live Immich still answers as $FROM" "$([[ "$live" == "$FROM" ]] && echo true || echo false)" "${live:-nothing}"

echo
echo "Sandbox run: $(( $(date +%s) - started ))s, log $LOG"
failed=0
for r in "${results[@]}"; do [[ "$r" == FAIL* ]] && failed=$((failed + 1)); done
echo "SANDBOX: $([[ $failed -eq 0 ]] && echo PASS || echo "FAIL ($failed)")"
[[ $failed -eq 0 ]]
