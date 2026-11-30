#!/usr/bin/env bats
# scripts/services/update_immich.sh and rollback_immich.sh, with stubs for
# docker, curl and diskutil: the compose file, .env and database folder are
# temporary, so no container, database or volume is touched.
# Note: `[[ ]] || false` because bash 3.2 doesn't fail a test on a mid-test [[ ]].

setup() {
    ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd -P)"
    VOL="$BATS_TEST_TMPDIR/Volumes"
    STUBS="$BATS_TEST_TMPDIR/stubs"
    STATE="$BATS_TEST_TMPDIR/state"
    mkdir -p "$VOL/faststore/immich/database" "$STUBS" "$STATE" "$BATS_TEST_TMPDIR/immich"
    echo "PG_VERSION 16" >"$VOL/faststore/immich/database/PG_VERSION"
    load ../test_helper
    unset $(compgen -v | grep '^HOMELAB_' || true)
    homelab_volumes_at "$VOL"
    export CALLS="$BATS_TEST_TMPDIR/calls" STATE FAKE_MOUNTS="$VOL/faststore" \
        FAKE_ASSETS=58343 FAKE_PULL_RC=0 FAKE_NEVER_UP=0 TEST_MODE=1 IMMICH_UPGRADE_WAIT=10 \
        IMMICH_COMPOSE_FILE="$BATS_TEST_TMPDIR/immich/docker-compose.yml" \
        IMMICH_ENV_FILE="$BATS_TEST_TMPDIR/immich/.env" \
        IMMICH_DB_DIR="$VOL/faststore/immich/database"
    : >"$CALLS"; : >"$IMMICH_COMPOSE_FILE"
    printf 'IMMICH_DB_PASSWORD=not-read\nIMMICH_VERSION=v2.1.0\n' >"$IMMICH_ENV_FILE"
    echo v2.1.0 >"$STATE/version"   # what the server answers with
    printf '#!/usr/bin/env bash\npath="${*: -1}"; for m in $FAKE_MOUNTS; do [[ "$path" == "$m" ]] && { printf "<plist><dict><key>MountPoint</key><string>%%s</string></dict></plist>" "$m"; exit 0; }; done; exit 1\n' >"$STUBS/diskutil"
    # curl: Immich's /api/server/version from $STATE/version (empty: no answer)
    cat >"$STUBS/curl" <<'STUB'
#!/usr/bin/env bash
v=$(cat "$STATE/version")
[[ -n "$v" ]] || exit 7
IFS=. read -r maj min pat <<<"${v#v}"
printf '{"major":%s,"minor":%s,"patch":%s}' "$maj" "$min" "$pat"
STUB
    cat >"$STUBS/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
pinned() { grep '^IMMICH_VERSION=' "$IMMICH_ENV_FILE" | cut -d= -f2; }
case "$*" in
    "inspect -f {{.State.Running}} immich-db") echo true ;;
    "inspect -f {{.Config.Image}} immich-server") echo "ghcr.io/immich-app/immich-server:$(cat "$STATE/version")" ;;
    "inspect -f {{.Config.Image}} immich-db") echo "ghcr.io/immich-app/postgres:16" ;;
    "exec immich-db pg_dumpall"*) printf 'SELECT 1;\n--\n-- PostgreSQL database cluster dump complete\n--\n' ;;
    *" pull "*) exit "$FAKE_PULL_RC" ;;
    *" stop "*) : >"$STATE/version" ;;
    *" up -d --no-deps database") echo "database up on $(ls -A "$IMMICH_DB_DIR" | wc -l | tr -d ' ') files" >> "$CALLS" ;;
    *" up -d"*) [[ "$FAKE_NEVER_UP" == 1 ]] && : >"$STATE/version" || pinned >"$STATE/version" ;;
    "logs "*) echo "PostgreSQL init process complete; ready for start up." ;;
    "exec immich-db pg_isready"*) exit 0 ;;
    "exec -i "*) cat >/dev/null ;;
    *"FROM public.asset"*) echo "$FAKE_ASSETS" ;;
esac
exit 0
STUB
    chmod +x "$STUBS"/*
    export PATH="$STUBS:$PATH"
    [ "$(command -v docker)" = "$STUBS/docker" ] && [ "$(command -v curl)" = "$STUBS/curl" ]
    BACKUPS="$HOMELAB_BACKUP_ROOT/immich"
    [[ "$BACKUPS" == "$VOL"/* ]] || false   # never the real /Volumes
}

pinned() { grep '^IMMICH_VERSION=' "$IMMICH_ENV_FILE" | cut -d= -f2; }

# --- update_immich.sh ------------------------------------------------------------

@test "an upgrade backs up, pins, pulls and recreates the server and ML only" {
    run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to v2.7.5
    [ "$status" -eq 0 ]
    [ "$(pinned)" = v2.7.5 ]
    grep -q "IMMICH_DB_PASSWORD=not-read" "$IMMICH_ENV_FILE"   # the rest of .env kept
    ls "$BACKUPS"/immich-db-*-v2.1.0.sql.gz
    grep -q "compose .* pull immich-server immich-machine-learning" "$CALLS"
    grep -q "compose .* up -d --no-deps immich-server immich-machine-learning" "$CALLS"
    ! grep -E "compose .* (stop|down|rm)|up -d --no-deps database" "$CALLS" || false
    [[ "$output" == *'"to": "v2.7.5"'*'"ok": true'* ]] || false
}

@test "an upgrade whose plan no longer matches the pin changes nothing" {
    printf 'IMMICH_VERSION=v2.5.0\n' >"$IMMICH_ENV_FILE"
    run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to v2.7.5
    [ "$status" -ne 0 ]
    [[ "$output" == *"IMMICH_VERSION is v2.5.0, not v2.1.0"* ]] || false
    [ ! -d "$BACKUPS" ] && [ "$(pinned)" = v2.5.0 ]
}

@test "a failed pull sets the version back and changes nothing else" {
    FAKE_PULL_RC=1 run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to v2.7.5
    [ "$status" -ne 0 ]
    [ "$(pinned)" = v2.1.0 ]
    ! grep -q " up -d" "$CALLS" || false
    [[ "$output" == *"IMMICH_VERSION is back to v2.1.0, nothing else changed"* ]] || false
}

@test "an Immich that doesn't come back is left as it is, with the way back" {
    FAKE_NEVER_UP=1 run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to v2.7.5
    [ "$status" -ne 0 ]
    [ "$(pinned)" = v2.7.5 ]
    [[ "$output" == *"updates_rollback goes back to v2.1.0 with"*"-v2.1.0.sql.gz"* ]] || false
    [[ "$output" == *'"ok": false'* ]] || false
}

@test "the upgrade takes versions only" {
    run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to release
    [ "$status" -eq 2 ]
}

# --- rollback_immich.sh -----------------------------------------------------------

make_backup() {  # a backup at v2.1.0, as backup_immich_db.sh names it
    mkdir -p "$BACKUPS"
    B="$BACKUPS/immich-db-20261130T070720Z-v2.1.0.sql.gz"
    printf 'SELECT 1;\n' | gzip >"$B"
    printf 'IMMICH_DB_PASSWORD=not-read\nIMMICH_VERSION=v2.7.5\n' >"$IMMICH_ENV_FILE"
    echo v2.7.5 >"$STATE/version"
}

@test "a rollback keeps today's database aside, restores the backup and starts the old version" {
    make_backup
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -eq 0 ]
    [ "$(pinned)" = v2.1.0 ] && [ "$(cat "$STATE/version")" = v2.1.0 ]
    aside=$(ls -d "$IMMICH_DB_DIR".before-rollback-*)
    [ -f "$aside/PG_VERSION" ]                              # renamed, not deleted
    [ "$(stat -f %Lp "$IMMICH_DB_DIR")" = 700 ]
    grep -q "database up on 0 files" "$CALLS"                # a new, empty folder
    ls "$BACKUPS"/immich-db-*-v2.7.5.sql.gz                   # today's, backed up first
    [[ "$output" == *'"ok": true, "assets": "58343"'* ]] || false
}

@test "a restore with no assets puts everything back as it was" {
    make_backup
    FAKE_ASSETS=0 run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -ne 0 ]
    [ -f "$IMMICH_DB_DIR/PG_VERSION" ]                      # the original folder is back
    ls -d "$IMMICH_DB_DIR".failed-restore-*                 # the new one kept, not deleted
    ! ls -d "$IMMICH_DB_DIR".before-rollback-* 2>/dev/null || false
    [ "$(pinned)" = v2.7.5 ] && [ "$(cat "$STATE/version")" = v2.7.5 ]
    [[ "$output" == *"back on v2.7.5 with its own database; nothing was lost"* ]] || false
}

@test "a rollback takes only one of our backups, made at the version going back to" {
    make_backup
    cp "$B" "$BATS_TEST_TMPDIR/elsewhere-v2.1.0.sql.gz"
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$BATS_TEST_TMPDIR/elsewhere-v2.1.0.sql.gz"
    [ "$status" -ne 0 ]
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.0.0 --backup "$B"
    [ "$status" -ne 0 ]
    [ -f "$IMMICH_DB_DIR/PG_VERSION" ] && ! grep -q " stop " "$CALLS" || false
}

@test "a rollback refuses while the database's tier isn't mounted" {
    make_backup
    FAKE_MOUNTS="" run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -ne 0 ]
    [[ "$output" == *"isn't mounted"* ]] || false
    [ -f "$IMMICH_DB_DIR/PG_VERSION" ]
}

@test "an Immich that isn't answering is reported, not a silent exit" {
    : >"$STATE/version"
    run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to v2.7.5
    [ "$status" -eq 1 ]
    [[ "$output" == *"Immich answers as nothing, not v2.1.0: nothing changed"* ]] || false
}

@test "an .env without IMMICH_VERSION is reported, not a silent exit" {
    printf 'IMMICH_DB_PASSWORD=not-read\n' >"$IMMICH_ENV_FILE"
    run bash "$ROOT/scripts/services/update_immich.sh" --from v2.1.0 --to v2.7.5
    [ "$status" -eq 1 ]
    [[ "$output" == *"IMMICH_VERSION is not set, not v2.1.0"* ]] || false
}
