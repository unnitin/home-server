#!/usr/bin/env bats
# import_takeout_job.sh, the job photos_import_takeout runs after approval: it
# refuses what it can't do safely, before the importer starts, and installs
# nothing. The importer itself is a stub here: nothing is extracted or uploaded.
# Note: `[[ ]] || false` because bash 3.2 doesn't fail a test on a mid-test [[ ]].

setup() {
    ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd -P)"
    SCRIPT="$ROOT/scripts/takeout/import_takeout_job.sh"
    VOL="$BATS_TEST_TMPDIR/Volumes"
    STUBS="$BATS_TEST_TMPDIR/stubs"
    mkdir -p "$VOL/faststore/takeout-downloads" "$STUBS"
    load ../test_helper
    unset $(compgen -v | grep '^HOMELAB_' || true)
    homelab_volumes_at "$VOL"
    export FAKE_MOUNTS="$VOL/faststore" TEST_MODE=1
    printf '#!/usr/bin/env bash\npath="${*: -1}"; for m in $FAKE_MOUNTS; do [[ "$path" == "$m" ]] && { printf "<plist><dict><key>MountPoint</key><string>%%s</string></dict></plist>" "$m"; exit 0; }; done; exit 1\n' >"$STUBS/diskutil"
    # The importer's Python: answers the package check, records how it was run
    printf '#!/usr/bin/env bash\n[[ "$1" == -c ]] && exit 0\necho "importer: $*"\necho "key in env: ${IMMICH_API_KEY:+yes}"\n' >"$STUBS/python3"
    printf '#!/usr/bin/env bash\nexit 0\n' >"$STUBS/ffmpeg"
    printf '#!/usr/bin/env bash\nexit 0\n' >"$STUBS/immich-go"
    chmod +x "$STUBS"/*
    export PATH="$STUBS:$PATH" TAKEOUT_PYTHON="$STUBS/python3"
    [ "$(command -v diskutil)" = "$STUBS/diskutil" ]
    SRC="$VOL/faststore/takeout-downloads"
    WORK="$VOL/faststore/tmp/takeout-processed"
}

@test "takeout job: runs the importer in job mode, the key only in its environment" {
    run env IMMICH_API_KEY=k-123 bash "$SCRIPT" --source "$SRC" --work "$WORK"
    [ "$status" -eq 0 ]
    [[ "$output" == *"importer: "*"--takeout-dir $SRC --output-dir $WORK --progress --remove-extracted --immich-server http://localhost:2283"* ]] || false
    [[ "$output" == *"key in env: yes"* ]] || false
    [[ "$output" != *"k-123"* ]] || false
}

@test "takeout job: --skip-upload needs no key and no immich-go" {
    rm "$STUBS/immich-go"
    run env -u IMMICH_API_KEY bash "$SCRIPT" --source "$SRC" --work "$WORK" --skip-upload
    [ "$status" -eq 0 ]
    [[ "$output" == *"--skip-upload"* ]] || false
    [[ "$output" != *"--immich-server"* ]] || false
}

@test "takeout job: --no-albums reaches the importer" {
    run env IMMICH_API_KEY=k bash "$SCRIPT" --source "$SRC" --work "$WORK" --no-albums
    [ "$status" -eq 0 ]
    [[ "$output" == *"--no-albums"* ]] || false
}

@test "takeout job: no key, no upload" {
    run env -u IMMICH_API_KEY bash "$SCRIPT" --source "$SRC" --work "$WORK"
    [ "$status" -eq 2 ]
    [[ "$output" == *"no Immich API key"* ]] || false
    [[ "$output" != *"importer:"* ]] || false
}

@test "takeout job: the importer's Python must be set up; nothing is installed" {
    export TAKEOUT_PYTHON="$BATS_TEST_TMPDIR/missing/python3"
    run bash "$SCRIPT" --source "$SRC" --work "$WORK" --skip-upload
    [ "$status" -eq 2 ]
    [[ "$output" == *"setup_takeout_env.sh"* ]] || false
}

@test "takeout job: a tier that isn't mounted stops it" {
    export FAKE_MOUNTS=""
    run bash "$SCRIPT" --source "$SRC" --work "$WORK" --skip-upload
    [ "$status" -eq 1 ]
    [[ "$output" == *"faststore is not mounted"* ]] || false
}

@test "takeout job: a folder off the tiers or an unknown argument is refused" {
    run bash "$SCRIPT" --source "$BATS_TEST_TMPDIR" --work "$WORK" --skip-upload
    [ "$status" -eq 2 ]
    [[ "$output" == *"is not on a storage tier"* ]] || false
    run bash "$SCRIPT" --source "$SRC" --work "$WORK" --api-key x
    [ "$status" -eq 2 ]
    [[ "$output" == *"unknown argument"* ]] || false
}
