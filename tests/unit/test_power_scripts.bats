#!/usr/bin/env bats
# scripts/core/ensure_power_settings.sh and scripts/infrastructure/configure_power.sh,
# with pmset and sudo stubbed: nothing touches the real power settings.

setup() {
    REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
    ENSURE="$REPO/scripts/core/ensure_power_settings.sh"
    CONFIGURE="$REPO/scripts/infrastructure/configure_power.sh"
    export TEST_MODE=1
    BIN="$BATS_TEST_TMPDIR/bin"
    STATE="$BATS_TEST_TMPDIR/pmset.state"
    mkdir -p "$BIN"
    export STATE SUDO_LOG="$BATS_TEST_TMPDIR/sudo.log" PMSET_STUB="$BIN/pmset"
    # The manifest's profile, all held; tests change a line to make drift.
    cat >"$STATE" <<'EOF'
 sleep                0
 displaysleep         1
 disksleep            0
 womp                 1
 powernap             0
 standby              0
 hibernatemode        0
EOF
    # pmset stub: -g prints the state; [-a|-c] SETTING VALUE changes it, unless
    # PMSET_IGNORE=1 (a command that "succeeds" without changing anything).
    cat >"$BIN/pmset" <<'STUB'
#!/usr/bin/env bash
if [[ "$1" == "-g" ]]; then cat "$STATE"; exit 0; fi
[[ "${PMSET_IGNORE:-0}" == "1" ]] && exit 0
setting=$2 value=$3
awk -v s="$setting" -v v="$value" '$1 == s { printf " %-20s %s\n", s, v; next } { print }' \
    "$STATE" >"$STATE.new" && mv "$STATE.new" "$STATE"
STUB
    # sudo stub: logs its argv. With -n it runs only when SUDO_RULE=1 (the rule is
    # installed) and only an exact /usr/bin/pmset -a call; without -n (a person
    # typed the password) it runs when SUDO_PASSWORD=1.
    cat >"$BIN/sudo" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$SUDO_LOG"
if [[ "$1" == "-n" ]]; then
    shift
    [[ "${SUDO_RULE:-0}" == "1" && "$1" == "/usr/bin/pmset" && "$2" == "-a" && $# -eq 4 ]] \
        || { echo "sudo: a password is required" >&2; exit 1; }
else
    [[ "${SUDO_PASSWORD:-0}" == "1" ]] || exit 1
fi
[[ "$1" == "/usr/bin/pmset" ]] || exit 1
shift
exec "$PMSET_STUB" "$@"
STUB
    chmod +x "$BIN/pmset" "$BIN/sudo"
    export PATH="$BIN:$PATH"
    [ "$(command -v pmset)" = "$BIN/pmset" ]
    [ "$(command -v sudo)" = "$BIN/sudo" ]
}

drift() {  # drift SETTING VALUE
    "$PMSET_STUB" -a "$1" "$2"
}

value() {
    awk -v s="$1" '$1 == s { print $2 }' "$STATE"
}

@test "a held profile reports correct and calls no sudo" {
    run "$ENSURE"
    [ "$status" -eq 0 ]
    [[ "$output" == *"verified correct"* ]]
    [ ! -e "$SUDO_LOG" ]
}

@test "with the sudo rule, drift is put back with the exact command the rule allows" {
    drift sleep 10
    drift powernap 1
    SUDO_RULE=1 run "$ENSURE"
    [ "$status" -eq 0 ]
    [ "$(value sleep)" = "0" ]
    [ "$(value powernap)" = "0" ]
    grep -qx -- "-n /usr/bin/pmset -a sleep 0" "$SUDO_LOG"
    grep -qx -- "-n /usr/bin/pmset -a powernap 0" "$SUDO_LOG"
    # one setting per command: the rule has no combined form
    [ "$(wc -l <"$SUDO_LOG" | tr -d ' ')" = "2" ]
}

@test "without the rule, the LaunchD run never prompts: it reports and exits 1" {
    drift disksleep 10
    run "$ENSURE"
    [ "$status" -eq 1 ]
    [[ "$output" == *"drifted: disksleep"* ]]
    [[ "$output" == *"install_sudoers.sh"* ]]
    [ "$(value disksleep)" = "10" ]
    # only non-interactive sudo was tried
    [ "$(grep -cv -- "^-n " "$SUDO_LOG")" = "0" ]
}

@test "--interactive falls back to sudo with a password" {
    drift displaysleep 10
    SUDO_PASSWORD=1 run "$ENSURE" --interactive
    [ "$status" -eq 0 ]
    [ "$(value displaysleep)" = "1" ]
    grep -qx -- "/usr/bin/pmset -a displaysleep 1" "$SUDO_LOG"
}

@test "--check changes nothing" {
    drift sleep 10
    SUDO_RULE=1 run "$ENSURE" --check
    [ "$status" -eq 1 ]
    [ "$(value sleep)" = "10" ]
    [ ! -e "$SUDO_LOG" ]
}

@test "a setting this Mac doesn't report is skipped, not drift" {
    grep -v womp "$STATE" >"$STATE.new" && mv "$STATE.new" "$STATE"
    run "$ENSURE"
    [ "$status" -eq 0 ]
    [ ! -e "$SUDO_LOG" ]
}

@test "a command that runs but changes nothing is still drift" {
    drift standby 1
    SUDO_RULE=1 PMSET_IGNORE=1 run "$ENSURE"
    [ "$status" -eq 1 ]
    [[ "$output" == *"drifted: standby"* ]]
}

@test "the profile comes from the manifest" {
    drift sleep 10
    HOMELAB_POWER_SETTINGS="displaysleep" SUDO_RULE=1 run "$ENSURE"
    [ "$status" -eq 0 ]
    [ "$(value sleep)" = "10" ]
    [ ! -e "$SUDO_LOG" ]
}

@test "the manifest renders the profile's settings for bash" {
    grep -qx 'HOMELAB_POWER_SETTINGS="sleep displaysleep disksleep womp powernap standby"' \
        "$REPO/config/homelab.env"
}

@test "configure_power: with the rule and nothing else to change, no password is asked" {
    drift sleep 10
    SUDO_RULE=1 run "$CONFIGURE"
    [ "$status" -eq 0 ]
    [ "$(value sleep)" = "0" ]
    # every sudo call was non-interactive
    [ "$(grep -cv -- "^-n " "$SUDO_LOG")" = "0" ]
}

@test "configure_power: an extra outside the profile is set only when it differs" {
    drift hibernatemode 3
    SUDO_PASSWORD=1 run "$CONFIGURE"
    [ "$status" -eq 0 ]
    [ "$(value hibernatemode)" = "0" ]
    grep -qx -- "/usr/bin/pmset -c hibernatemode 0" "$SUDO_LOG"
    # acwake, sms... aren't on this (stubbed) Mac: skipped without sudo
    [ "$(grep -c "acwake\|sms" "$SUDO_LOG")" = "0" ]
    [[ "$output" == *"sms: not on this Mac"* ]]
}
