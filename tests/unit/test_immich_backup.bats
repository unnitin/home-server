#!/usr/bin/env bats
# scripts/services/backup_immich_db.sh: Immich's database into the backup folder.
# Stubs stand in for docker and diskutil, and the tiers are temporary, so no
# real database, container or volume is touched.
# Note: `[[ ]] || false` because bash 3.2 doesn't fail a test on a mid-test [[ ]].

setup() {
    ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd -P)"
    VOL="$BATS_TEST_TMPDIR/Volumes"
    STUBS="$BATS_TEST_TMPDIR/stubs"
    mkdir -p "$VOL/faststore" "$STUBS"
    load ../test_helper
    unset $(compgen -v | grep '^HOMELAB_' || true)
    homelab_volumes_at "$VOL"
    export CALLS="$BATS_TEST_TMPDIR/calls" FAKE_MOUNTS="$VOL/faststore" \
        FAKE_DB_RUNNING=true FAKE_DUMP=complete FAKE_ASSETS=58343 TEST_MODE=1
    : >"$CALLS"
    printf '#!/usr/bin/env bash\npath="${*: -1}"; for m in $FAKE_MOUNTS; do [[ "$path" == "$m" ]] && { printf "<plist><dict><key>MountPoint</key><string>%%s</string></dict></plist>" "$m"; exit 0; }; done; exit 1\n' >"$STUBS/diskutil"
    cat >"$STUBS/docker" <<'STUB'
#!/usr/bin/env bash
echo "docker $*" >> "$CALLS"
case "$*" in
    "inspect -f {{.State.Running}} immich-db") echo "$FAKE_DB_RUNNING" ;;
    "inspect -f {{.Config.Image}} immich-server") echo "ghcr.io/immich-app/immich-server:v2.1.0" ;;
    "inspect -f {{.Config.Image}} immich-db") echo "ghcr.io/immich-app/postgres:16" ;;
    "exec immich-db pg_dumpall"*)
        echo "CREATE TABLE public.asset (id uuid);"
        [[ "$FAKE_DUMP" == complete ]] && printf -- '--\n-- PostgreSQL database cluster dump complete\n--\n'
        ;;
    "run -d"*) echo "c0ffee" ;;
    logs*) echo "PostgreSQL init process complete; ready for start up." ;;
    "exec immich-restore-test-"*" pg_isready"*) exit 0 ;;
    "exec -i "*) cat >/dev/null; echo 'psql:<stdin>:3: ERROR:  role "postgres" already exists' >&2 ;;
    *"FROM public.asset"*) echo "$FAKE_ASSETS" ;;
    *"FROM public.album"*) echo 132 ;;
    *"FROM public.person"*) echo 2489 ;;
    "rm -f"*) ;;
esac
exit 0
STUB
    chmod +x "$STUBS"/*
    export PATH="$STUBS:$PATH"
    [ "$(command -v docker)" = "$STUBS/docker" ] && [ "$(command -v diskutil)" = "$STUBS/diskutil" ]
    DEST="$HOMELAB_BACKUP_ROOT/immich"
    [[ "$DEST" == "$VOL"/* ]] || false   # never the real /Volumes
}

@test "a checked dump is kept in the backup folder, named by time and version" {
    run bash "$ROOT/scripts/services/backup_immich_db.sh"
    [ "$status" -eq 0 ]
    kept=$(ls "$DEST"/immich-db-*-v2.1.0.sql.gz)
    [ -n "$kept" ]
    gzip -dc "$kept" | grep -q "dump complete"
    [ "$(stat -f %Lp "$kept")" = 600 ] && [ "$(stat -f %Lp "$DEST")" = 700 ]
    [[ "$output" == *'::result {"path": "'"$kept"'"'* ]] || false
    [[ "$output" == *'"restore_test": false'* ]] || false
    ! grep -q "docker run" "$CALLS" || false   # no restore test unless asked
}

@test "a dump that doesn't end with 'dump complete' isn't kept" {
    FAKE_DUMP=cut run bash "$ROOT/scripts/services/backup_immich_db.sh"
    [ "$status" -ne 0 ]
    [[ "$output" == *"doesn't end with 'dump complete'"* ]] || false
    [ -z "$(ls -A "$DEST")" ]   # the partial file is gone too
}

@test "it refuses while the backup folder's tier isn't mounted" {
    FAKE_MOUNTS="" run bash "$ROOT/scripts/services/backup_immich_db.sh"
    [ "$status" -ne 0 ]
    [[ "$output" == *"$VOL/faststore is not mounted"* ]] || false
    [ ! -d "$DEST" ]
    ! grep -q "pg_dumpall" "$CALLS" || false
}

@test "it refuses while the database container isn't running" {
    FAKE_DB_RUNNING=false run bash "$ROOT/scripts/services/backup_immich_db.sh"
    [ "$status" -ne 0 ]
    [[ "$output" == *"immich-db isn't running"* ]] || false
}

@test "--restore-test restores into a throwaway container and counts what's there" {
    run bash "$ROOT/scripts/services/backup_immich_db.sh" --restore-test
    [ "$status" -eq 0 ]
    grep -q "docker run -d --name immich-restore-test-.* --memory 1g --network none" "$CALLS"
    ! grep -E "docker run .*(-v |--volume|-p |--publish)" "$CALLS" || false   # no mounts, no ports
    grep -q "docker rm -f immich-restore-test-" "$CALLS"
    [[ "$output" == *'"restored_assets": "58343"'*'"restored_people": "2489"'*'"live_assets": "58343"'* ]] || false
    [[ "$output" == *'"restore_errors": "1"'*'role \"postgres\" already exists'* ]] || false
}

@test "a restore with no assets fails the job" {
    FAKE_ASSETS=0 run bash "$ROOT/scripts/services/backup_immich_db.sh" --restore-test
    [ "$status" -ne 0 ]
    [[ "$output" == *"the restored database has no assets"* ]] || false
    grep -q "docker rm -f immich-restore-test-" "$CALLS"   # cleaned up anyway
}

@test "it takes no other arguments" {
    run bash "$ROOT/scripts/services/backup_immich_db.sh" --dest /tmp
    [ "$status" -eq 2 ]
}
