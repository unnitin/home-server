#!/usr/bin/env bash
# Back up Immich's database into the manifest's backup folder, and check it:
#
#   backup_immich_db.sh [--restore-test]
#
#   <backup_root>/immich/immich-db-<UTC time>-v<version>.sql.gz
#
# pg_dumpall runs inside the database container, over its own socket (no
# password), gzipped to a partial file that's checked before it takes its
# name: gzip -t, and the dump's own "dump complete" last line. Immich's nightly
# dumps (<library>/backups) are left alone.
#
# --restore-test also restores the dump into a throwaway Postgres container:
# the same image, no bind mounts, no ports, capped at 1 GB, removed at the end.
# It counts the assets, albums and people there, and compares the assets with
# the live database. Nothing it does reaches the live database.
#
# Run by the photos_backup_db tool as a job, and before every Immich upgrade
# (updates_apply). Prints ::stage, ::progress and one ::result line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "${SCRIPT_DIR}/../core/environment.sh"

RESTORE_TEST=false
case "${1:-}" in
    "") ;;
    --restore-test) RESTORE_TEST=true ;;
    *) log_error "usage: backup_immich_db.sh [--restore-test]"; exit 2 ;;
esac

DB_CONTAINER="${IMMICH_DB_CONTAINER:-immich-db}"
ROOT="${HOMELAB_BACKUP_ROOT:-}"
[[ -n "$ROOT" ]] || { log_error "the manifest has no storage.backup_root"; exit 1; }
DEST="$ROOT/immich"
MIN_FREE_GB=5

# The tier holding the backup folder must be mounted: a folder under /Volumes
# isn't proof (an unmounted tier leaves an empty mount point on the internal disk).
tier_mount=""
for tier in ${HOMELAB_TIERS:-}; do
    mount=$(homelab_tier_mount "$tier")
    if [[ "$ROOT" == "$mount"/* ]]; then tier_mount="$mount"; fi
done
[[ -n "$tier_mount" ]] || { log_error "$ROOT is on no tier in the manifest"; exit 1; }
homelab_is_mounted "$tier_mount" || { log_error "$tier_mount is not mounted"; exit 1; }

command -v docker >/dev/null || { log_error "docker isn't installed"; exit 1; }
running=$(docker inspect -f '{{.State.Running}}' "$DB_CONTAINER" 2>/dev/null || true)
[[ "$running" == "true" ]] || { log_error "$DB_CONTAINER isn't running"; exit 1; }

free_kb=$(df -Pk "$tier_mount" | awk 'NR == 2 {print $4}')
if [[ "${free_kb:-0}" -lt $((MIN_FREE_GB * 1024 * 1024)) ]]; then
    log_error "less than ${MIN_FREE_GB} GB free on $tier_mount"
    exit 1
fi

# The version goes in the name: a dump restores into the version that made it.
image=$(docker inspect -f '{{.Config.Image}}' immich-server 2>/dev/null || true)
version="${image##*:}"
[[ "$version" == v* ]] || version="unknown"

mkdir -p "$DEST"
chmod 700 "$ROOT" "$DEST"
stamp=$(date -u '+%Y%m%dT%H%M%SZ')
final="$DEST/immich-db-$stamp-$version.sql.gz"
partial="$DEST/.partial-$stamp.sql.gz"
test_name="immich-restore-test-$(date -u '+%Y%m%d%H%M%S')"
cleanup() {
    rm -f "$partial"
    docker rm -f "$test_name" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "::stage dumping"
log_info "pg_dumpall from $DB_CONTAINER (Immich $version)"
( umask 077 && docker exec "$DB_CONTAINER" pg_dumpall --clean --if-exists \
    --username=postgres | gzip -6 >"$partial" )
echo "::progress 60"

echo "::stage checking"
gzip -t "$partial"
last=$(gzip -dc "$partial" | tail -n 3 | tr -d '\r')
grep -q "PostgreSQL database cluster dump complete" <<<"$last" || {
    log_error "the dump doesn't end with 'dump complete': not kept"
    exit 1
}
mv "$partial" "$final"
chmod 600 "$final"
bytes=$(stat -f %z "$final")
log_info "Kept $final ($((bytes / 1024 / 1024)) MB)"
echo "::progress 75"

count() {  # count CONTAINER TABLE: rows in public.TABLE, or empty if there's none
    docker exec "$1" psql -U postgres -d immich -tAc \
        "SELECT CASE WHEN to_regclass('public.$2') IS NULL THEN '' ELSE (SELECT count(*)::text FROM public.$2) END" \
        2>/dev/null | tr -d '[:space:]'
}

restored_assets="" restored_albums="" restored_people="" live_assets=""
if $RESTORE_TEST; then
    echo "::stage restore-test"
    db_image=$(docker inspect -f '{{.Config.Image}}' "$DB_CONTAINER")
    log_info "Restoring into a throwaway $db_image ($test_name)"
    docker run -d --name "$test_name" --memory 1g --network none \
        -e POSTGRES_USER=postgres -e POSTGRES_DB=immich \
        -e POSTGRES_PASSWORD="$(openssl rand -hex 16)" \
        "$db_image" >/dev/null
    # The image's first start runs a temporary server for its init, then the
    # real one: wait for the init to finish, then for the server.
    ready=false
    for _ in $(seq 1 90); do
        if docker logs "$test_name" 2>&1 | grep -q "init process complete" &&
            docker exec "$test_name" pg_isready -U postgres >/dev/null 2>&1; then
            ready=true
            break
        fi
        sleep 2
    done
    $ready || { log_error "the throwaway database didn't start"; exit 1; }
    # Immich's own restore step: the dump clears search_path, which the vector
    # extensions need (immich.app/docs/administration/backup-and-restore).
    gzip -dc "$final" \
        | sed "s/SELECT pg_catalog.set_config('search_path', '', false);/SELECT pg_catalog.set_config('search_path', 'public, pg_catalog', true);/g" \
        | docker exec -i "$test_name" psql -q -v ON_ERROR_STOP=0 -U postgres -d postgres \
            >/dev/null 2>"$DEST/.restore-test-$stamp.err" || true
    restored_assets=$(count "$test_name" asset)
    restored_albums=$(count "$test_name" album)
    restored_people=$(count "$test_name" person)
    live_assets=$(count "$DB_CONTAINER" asset)
    log_info "Restored: $restored_assets assets, $restored_albums albums, $restored_people people (live: $live_assets assets)"
    docker rm -f "$test_name" >/dev/null
    errors=$(grep -c "ERROR" "$DEST/.restore-test-$stamp.err" || true)
    # The first few, for the record: a dump made by the postgres role can't
    # drop or recreate that role, so two are expected.
    error_text=$(grep "ERROR" "$DEST/.restore-test-$stamp.err" | head -3 | cut -c1-160 \
        | sed 's/\\/\\\\/g; s/"/\\"/g' | paste -sd '|' - || true)
    rm -f "$DEST/.restore-test-$stamp.err"
    if [[ -z "$restored_assets" || "$restored_assets" == "0" ]]; then
        log_error "the restored database has no assets ($errors errors)"
        exit 1
    fi
fi
echo "::progress 100"
printf '::result {"path": "%s", "bytes": %s, "version": "%s", "restore_test": %s, "restored_assets": "%s", "restored_albums": "%s", "restored_people": "%s", "live_assets": "%s", "restore_errors": "%s", "restore_error_text": "%s"}\n' \
    "$final" "$bytes" "$version" "$RESTORE_TEST" "$restored_assets" "$restored_albums" \
    "$restored_people" "$live_assets" "${errors:-}" "${error_text:-}"
