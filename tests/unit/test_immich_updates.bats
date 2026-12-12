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
    : >"$CALLS"; : >"$IMMICH_COMPOSE_FILE"; : >"$STATE/volumes"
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
dbvol() { v=$(grep '^IMMICH_DB_VOLUME=' "$IMMICH_ENV_FILE" | cut -d= -f2); echo "${v:-immich-db-faststore}"; }
case "$*" in
    "inspect -f {{.State.Running}} immich-db") echo true ;;
    "inspect -f {{.Config.Image}} immich-server") echo "ghcr.io/immich-app/immich-server:$(pinned)" ;;   # stopped too
    "inspect -f {{.Config.Image}} immich-db") echo "ghcr.io/immich-app/postgres:16" ;;
    "exec immich-db pg_dumpall"*) printf 'SELECT 1;\n--\n-- PostgreSQL database cluster dump complete\n--\n' ;;
    *" pull "*) exit "$FAKE_PULL_RC" ;;
    *" stop "*) : >"$STATE/version" ;;
    *" up -d --no-deps database") echo "database up on $(dbvol)" >> "$CALLS" ;;
    "volume inspect -f"*) [[ "${*: -1}" == immich-db-faststore ]] && echo "${FAKE_FOLDER_DEVICE:-$IMMICH_DB_DIR}" ;;
    "volume inspect "*) grep -qx "${*: -1}" "$STATE/volumes" || exit 1 ;;
    "volume create"*) echo "${*: -1}" >> "$STATE/volumes" ;;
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
dbvol() { v=$(grep '^IMMICH_DB_VOLUME=' "$IMMICH_ENV_FILE" | cut -d= -f2); echo "${v:-immich-db-faststore}"; }

@test "a rollback restores into a new volume, keeps the old one and starts the old version" {
    make_backup
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -eq 0 ]
    [ "$(pinned)" = v2.1.0 ] && [ "$(cat "$STATE/version")" = v2.1.0 ]
    new=$(dbvol)
    [[ "$new" == immich-db-2*z ]] || false
    grep -qx immich-db-faststore "$STATE/volumes"            # the folder, as a volume
    grep -q "database up on $new" "$CALLS"
    [ -f "$IMMICH_DB_DIR/PG_VERSION" ]                       # the folder untouched
    ! grep -E "volume rm|rm -rf" "$CALLS" || false           # nothing removed
    ls "$BACKUPS"/immich-db-*-v2.7.5.sql.gz                    # today's, backed up first
    # the server and ML stop before that backup: nothing writes during it
    [ "$(grep -n " stop immich-server immich-machine-learning$" "$CALLS" | head -1 | cut -d: -f1)" -lt \
      "$(grep -n "pg_dumpall" "$CALLS" | head -1 | cut -d: -f1)" ]
    [[ "$output" == *'"ok": true, "assets": "58343"'*'"previous_volume": "immich-db-faststore"'* ]] || false
}

@test "a restore with no assets switches back to the volume it ran on" {
    make_backup
    FAKE_ASSETS=0 run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -ne 0 ]
    [ "$(dbvol)" = immich-db-faststore ] && [ "$(pinned)" = v2.7.5 ]
    [ "$(cat "$STATE/version")" = v2.7.5 ]
    [[ "$output" == *"back on v2.7.5 with its own database (immich-db-faststore)"*"is kept to look at"* ]] || false
}

@test "a failed backup starts Immich again and changes nothing" {
    make_backup
    printf '#!/usr/bin/env bash\necho "docker $*" >> "$CALLS"\ncase "$*" in "inspect -f {{.State.Running}} immich-db") echo false ;; *" stop "*) : >"$STATE/version" ;; *" up -d"*) echo v2.7.5 >"$STATE/version" ;; "volume inspect -f"*) echo "$IMMICH_DB_DIR" ;; esac\nexit 0\n' >"$STUBS/docker"
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Immich started again, nothing changed"* ]] || false
    grep -q "up -d --no-deps immich-server immich-machine-learning" "$CALLS"
    [ "$(dbvol)" = immich-db-faststore ] && [ "$(pinned)" = v2.7.5 ]
}

@test "a rollback takes only one of our backups, made at the version going back to" {
    make_backup
    cp "$B" "$BATS_TEST_TMPDIR/elsewhere-v2.1.0.sql.gz"
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$BATS_TEST_TMPDIR/elsewhere-v2.1.0.sql.gz"
    [ "$status" -ne 0 ]
    run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.0.0 --backup "$B"
    [ "$status" -ne 0 ]
    ! grep -q " stop " "$CALLS" || false
}

@test "a rollback from the folder refuses while its tier isn't mounted" {
    make_backup
    FAKE_MOUNTS="" run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -ne 0 ]
    [[ "$output" == *"isn't mounted"* ]] || false
}

@test "a folder volume that points somewhere else is an error, never changed" {
    make_backup
    echo immich-db-faststore >"$STATE/volumes"
    FAKE_FOLDER_DEVICE=/somewhere/else run bash "$ROOT/scripts/services/rollback_immich.sh" --from v2.7.5 --to v2.1.0 --backup "$B"
    [ "$status" -ne 0 ]
    [[ "$output" == *"points at /somewhere/else"* ]] || false
    ! grep -q " stop " "$CALLS" || false
}

# --- move_immich_db.sh -----------------------------------------------------------

@test "the move restores into its own volume, with every asset, and leaves the folder" {
    run bash "$ROOT/scripts/services/move_immich_db.sh" --version v2.1.0
    [ "$status" -eq 0 ]
    new=$(dbvol)
    [[ "$new" == immich-db-2*z ]] || false
    grep -q "database up on $new" "$CALLS"
    [ "$(pinned)" = v2.1.0 ] && [ "$(cat "$STATE/version")" = v2.1.0 ]
    [ -f "$IMMICH_DB_DIR/PG_VERSION" ]
    grep -q "volume create --driver local --opt type=none --opt o=bind --opt device=$IMMICH_DB_DIR immich-db-faststore" "$CALLS"
    ! grep -E "volume rm|rm -rf" "$CALLS" || false
    [[ "$output" == *'"ok": true, "assets": "58343"'*'"previous_volume": "immich-db-faststore"'* ]] || false
}

@test "a move whose restore is missing assets goes back to the folder" {
    printf '#!/usr/bin/env bash\nn=$(cat "$STATE/n" 2>/dev/null || echo 0); echo $((n + 1)) >"$STATE/n"; [[ $n -eq 0 ]] && echo 58343 || echo 58000\n' >"$STUBS/assets"
    chmod +x "$STUBS/assets"
    sed -i '' 's|\*"FROM public.asset"\*) echo "$FAKE_ASSETS" ;;|*"FROM public.asset"*) assets ;;|' "$STUBS/docker"
    run bash "$ROOT/scripts/services/move_immich_db.sh" --version v2.1.0
    [ "$status" -ne 0 ]
    [[ "$output" == *"has 58000 assets, not 58343"* ]] || false
    [ "$(dbvol)" = immich-db-faststore ] && [ "$(cat "$STATE/version")" = v2.1.0 ]
    [[ "$output" == *"back on $IMMICH_DB_DIR as it was; nothing was lost"* ]] || false
}

@test "a database already on its own volume isn't moved" {
    printf 'IMMICH_VERSION=v2.1.0\nIMMICH_DB_VOLUME=immich-db-20261201t090000z\n' >"$IMMICH_ENV_FILE"
    run bash "$ROOT/scripts/services/move_immich_db.sh" --version v2.1.0
    [ "$status" -ne 0 ]
    [[ "$output" == *"already runs on its own volume, immich-db-20261201t090000z"* ]] || false
    ! grep -q " stop " "$CALLS" || false
}

@test "a move takes a version only" {
    run bash "$ROOT/scripts/services/move_immich_db.sh" --version latest
    [ "$status" -eq 2 ]
}
