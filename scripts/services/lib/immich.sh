#!/usr/bin/env bash
# Shared by update_immich.sh, rollback_immich.sh and backup_immich_db.sh:
# where Immich is, its pinned version, and waiting for it to answer.
#
# Everything defaults to the manifest's Immich. The IMMICH_* overrides below
# point the same scripts at another stack, which is how the sandbox test
# (tests/e2e/immich/sandbox.sh) runs them on a copy, never on the live one:
#   IMMICH_COMPOSE_FILE, IMMICH_ENV_FILE, IMMICH_PROJECT, IMMICH_URL,
#   IMMICH_DB_CONTAINER, IMMICH_SERVER_CONTAINER, IMMICH_DB_DIR,
#   IMMICH_FOLDER_VOLUME, IMMICH_VOLUME_PREFIX
#
# The database runs on the Docker volume IMMICH_DB_VOLUME names in .env (the
# compose file mounts it, external). IMMICH_FOLDER_VOLUME is the original
# database folder on faststore (IMMICH_DB_DIR) as a volume, a bind: it's the
# default, so a .env without the line runs on the folder as before.
# photos_db_move restores into a new volume on Colima's disk and points the
# line at it; a rollback does the same with an older backup. Volumes are only
# ever created, never removed: the one switched away from stays as it was.
#
# Source it after scripts/core/environment.sh.

IMMICH_COMPOSE_FILE="${IMMICH_COMPOSE_FILE:-$HOMELAB_REPO/${HOMELAB_SVC_IMMICH_COMPOSE_DIR:-services/immich}/docker-compose.yml}"
IMMICH_ENV_FILE="${IMMICH_ENV_FILE:-$(dirname "$IMMICH_COMPOSE_FILE")/.env}"
IMMICH_PROJECT="${IMMICH_PROJECT:-}"
IMMICH_URL="${IMMICH_URL:-http://127.0.0.1:${HOMELAB_SVC_IMMICH_PORTS:-2283}}"
IMMICH_DB_CONTAINER="${IMMICH_DB_CONTAINER:-immich-db}"
IMMICH_SERVER_CONTAINER="${IMMICH_SERVER_CONTAINER:-immich-server}"
IMMICH_DB_DIR="${IMMICH_DB_DIR:-${HOMELAB_PHOTOS_LIBRARY:-/Volumes/faststore/immich}/database}"
IMMICH_FOLDER_VOLUME="${IMMICH_FOLDER_VOLUME:-immich-db-faststore}"
IMMICH_VOLUME_PREFIX="${IMMICH_VOLUME_PREFIX:-immich-db}"
# The services an upgrade recreates; the database and Redis are never touched.
# shellcheck disable=SC2034  # used by the scripts that source this
IMMICH_APP_SERVICES=(immich-server immich-machine-learning)

immich_compose() {
    if [[ -n "$IMMICH_PROJECT" ]]; then
        docker compose -p "$IMMICH_PROJECT" -f "$IMMICH_COMPOSE_FILE" --env-file "$IMMICH_ENV_FILE" "$@"
    else
        docker compose -f "$IMMICH_COMPOSE_FILE" --env-file "$IMMICH_ENV_FILE" "$@"
    fi
}

# The mount of the manifest tier holding PATH, or nothing.
immich_tier_mount_of() {  # immich_tier_mount_of PATH
    local tier mount found=""
    for tier in ${HOMELAB_TIERS:-}; do
        mount=$(homelab_tier_mount "$tier")
        if [[ "$1" == "$mount"/* ]]; then found="$mount"; fi
    done
    printf '%s' "$found"
}

immich_valid_version() { [[ "${1:-}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; }

# The IMMICH_VERSION line of the env file. The file also holds the database
# password: only this one line is ever read or written.
immich_pinned_version() {
    { grep -E '^IMMICH_VERSION=' "$IMMICH_ENV_FILE" 2>/dev/null || true; } |
        tail -1 | cut -d= -f2 | tr -d '"'"'"' \r'
}

immich_set_version() {  # immich_set_version vX.Y.Z
    immich_valid_version "$1" || { log_error "not a version: $1"; return 1; }
    grep -qE '^IMMICH_VERSION=' "$IMMICH_ENV_FILE" || {
        log_error "$IMMICH_ENV_FILE has no IMMICH_VERSION line: pin it first"
        return 1
    }
    sed -i '' -E "s/^IMMICH_VERSION=.*/IMMICH_VERSION=$1/" "$IMMICH_ENV_FILE"
    [[ "$(immich_pinned_version)" == "$1" ]] || { log_error "couldn't set IMMICH_VERSION=$1"; return 1; }
    log_info "IMMICH_VERSION=$1"
}

# The volume the database runs on: the IMMICH_DB_VOLUME line, or the folder's.
immich_db_volume() {
    local v
    v=$({ grep -E '^IMMICH_DB_VOLUME=' "$IMMICH_ENV_FILE" 2>/dev/null || true; } |
        tail -1 | cut -d= -f2 | tr -d '"'"'"' \r')
    printf '%s' "${v:-$IMMICH_FOLDER_VOLUME}"
}

immich_set_db_volume() {  # immich_set_db_volume NAME (adds the line if it's missing)
    [[ "$1" =~ ^[a-z0-9][a-z0-9_.-]*$ ]] || { log_error "not a volume name: $1"; return 1; }
    if grep -qE '^IMMICH_DB_VOLUME=' "$IMMICH_ENV_FILE"; then
        sed -i '' -E "s/^IMMICH_DB_VOLUME=.*/IMMICH_DB_VOLUME=$1/" "$IMMICH_ENV_FILE"
    else
        printf 'IMMICH_DB_VOLUME=%s\n' "$1" >>"$IMMICH_ENV_FILE"
    fi
    [[ "$(immich_db_volume)" == "$1" ]] || { log_error "couldn't set IMMICH_DB_VOLUME=$1"; return 1; }
    log_info "IMMICH_DB_VOLUME=$1"
}

# The database folder as a named volume (a bind to IMMICH_DB_DIR), created if
# it's missing. One that points anywhere else is an error, never changed.
immich_ensure_folder_volume() {
    local device
    if docker volume inspect "$IMMICH_FOLDER_VOLUME" >/dev/null 2>&1; then
        device=$(docker volume inspect -f '{{index .Options "device"}}' "$IMMICH_FOLDER_VOLUME")
        [[ "$device" == "$IMMICH_DB_DIR" ]] || {
            log_error "$IMMICH_FOLDER_VOLUME points at ${device:-nothing}, not $IMMICH_DB_DIR"
            return 1
        }
        return 0
    fi
    docker volume create --driver local --opt type=none --opt o=bind \
        --opt device="$IMMICH_DB_DIR" "$IMMICH_FOLDER_VOLUME" >/dev/null
    log_info "Created $IMMICH_FOLDER_VOLUME: $IMMICH_DB_DIR as a volume"
}

# A new, empty volume on Colima's disk; prints its name.
immich_new_volume() {
    local name
    name="$IMMICH_VOLUME_PREFIX-$(date -u '+%Y%m%dt%H%M%Sz')"
    docker volume create "$name" >/dev/null
    printf '%s' "$name"
}

# The version the server answers with, as vX.Y.Z, or nothing while it doesn't.
# Always succeeds: under set -e a caller must be able to ask while it's down.
immich_running_version() {
    { curl -s -m 5 "$IMMICH_URL/api/server/version" 2>/dev/null || true; } |
        sed -nE 's/.*"major":([0-9]+).*"minor":([0-9]+).*"patch":([0-9]+).*/v\1.\2.\3/p'
}

immich_wait_version() {  # immich_wait_version vX.Y.Z SECONDS
    local want="$1" limit="$2" waited=0 now=""
    while [[ $waited -lt $limit ]]; do
        now=$(immich_running_version)
        if [[ "$now" == "$want" ]]; then
            log_info "Immich answers as $want after ${waited}s"
            return 0
        fi
        if [[ $((waited % 60)) -eq 0 ]]; then
            log_info "waiting for Immich $want (${waited}s, answers: ${now:-nothing})"
        fi
        sleep 5
        waited=$((waited + 5))
    done
    log_error "Immich didn't answer as $want within ${limit}s (answers: ${now:-nothing})"
    return 1
}

# Rows in public.TABLE of the database in CONTAINER, or nothing if there's no such table.
immich_count() {  # immich_count CONTAINER TABLE (always succeeds)
    { docker exec "$1" psql -U postgres -d immich -tAc \
        "SELECT CASE WHEN to_regclass('public.$2') IS NULL THEN '' ELSE (SELECT count(*)::text FROM public.$2) END" \
        2>/dev/null || true; } | tr -d '[:space:]'
}

# Wait for a database container that was just created on an empty folder: its
# first start runs a temporary server for the init, then the real one.
immich_wait_fresh_db() {  # immich_wait_fresh_db CONTAINER
    local _
    for _ in $(seq 1 90); do
        if docker logs "$1" 2>&1 | grep -q "init process complete" &&
            docker exec "$1" pg_isready -U postgres >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    log_error "the database in $1 didn't start"
    return 1
}

# Restore a pg_dumpall dump into CONTAINER, as Immich's docs do: the dump
# clears search_path, which the vector extensions need. Errors go to ERRFILE.
immich_restore_dump() {  # immich_restore_dump DUMP.sql.gz CONTAINER ERRFILE
    gzip -dc "$1" |
        sed "s/SELECT pg_catalog.set_config('search_path', '', false);/SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);/g" |
        docker exec -i "$2" psql -q -v ON_ERROR_STOP=0 -U postgres -d postgres >/dev/null 2>"$3" || true
}
