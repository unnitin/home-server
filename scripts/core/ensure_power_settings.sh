#!/usr/bin/env bash
# scripts/core/ensure_power_settings.sh
# Keep the manifest's power profile (called by the io.homelab.powermgmt LaunchD job).
#
# For each setting in the profile that has drifted, it runs
# `sudo -n /usr/bin/pmset -a <setting> <value>`. That never prompts: it works once
# the sudo rule is installed (scripts/core/install_sudoers.sh allows exactly these
# commands) and otherwise fails at once, and the drift is reported.
#
# Usage: ensure_power_settings.sh [--check] [--interactive]
#   --check        report drift, change nothing
#   --interactive  ask for the sudo password when the rule isn't installed
#                  (for a person at a terminal; LaunchD never passes it)
# Exit status: 0 when the profile holds (or was restored), 1 when drift remains.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=environment.sh
source "${SCRIPT_DIR}/environment.sh"

# The exact path the sudo rule names: sudoers matches the command as written.
PMSET_BIN="/usr/bin/pmset"

# The profile's settings, from the manifest; the defaults match homelab/config.py.
power_settings() {
    echo "${HOMELAB_POWER_SETTINGS:-sleep displaysleep disksleep womp powernap standby}"
}

expected_value() {
    local var
    var="HOMELAB_POWER_$(echo "$1" | tr '[:lower:]' '[:upper:]')"
    echo "${!var:-}"
}

# The current value of a setting, or nothing when pmset doesn't report it (a
# Mac without that feature: `womp` in a VM).
current_value() {
    awk -v s="$1" '$1 == s { print $2; exit }' <<<"$PMSET_OUT"
}

apply_setting() {
    local setting=$1 value=$2
    if sudo -n "$PMSET_BIN" -a "$setting" "$value" 2>/dev/null; then
        return 0
    fi
    if [[ "$INTERACTIVE" == "1" ]]; then
        sudo "$PMSET_BIN" -a "$setting" "$value"
        return
    fi
    return 1
}

main() {
    CHECK_ONLY=0
    INTERACTIVE=0
    local arg
    for arg in "$@"; do
        case "$arg" in
            --check) CHECK_ONLY=1 ;;
            --interactive) INTERACTIVE=1 ;;
            -h|--help) sed -n '2,14p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; return 0 ;;
            *) log_error "Unknown option: $arg"; return 2 ;;
        esac
    done

    echo "$(date): Checking power management settings..."
    PMSET_OUT=$(pmset -g 2>/dev/null || true)
    if [[ -z "$PMSET_OUT" ]]; then
        echo "$(date): ❌ pmset -g returned nothing"
        return 1
    fi

    local setting want have
    local drifted=() fixed=() failed=() held=()
    for setting in $(power_settings); do
        want=$(expected_value "$setting")
        [[ -n "$want" ]] || continue
        have=$(current_value "$setting")
        [[ -n "$have" ]] || continue    # this Mac doesn't have the setting
        if [[ "$have" == "$want" ]]; then
            held+=("$setting=$have")
            continue
        fi
        drifted+=("$setting")
        echo "$(date): $setting is $have (expected $want)"
        if [[ "$CHECK_ONLY" == "1" ]]; then
            failed+=("$setting")
        elif apply_setting "$setting" "$want"; then
            fixed+=("$setting")
        else
            failed+=("$setting")
        fi
    done

    if [[ ${#fixed[@]} -gt 0 ]]; then
        # Read back: a command that ran is not proof the value changed.
        PMSET_OUT=$(pmset -g 2>/dev/null || true)
        for setting in "${fixed[@]}"; do
            want=$(expected_value "$setting")
            if [[ "$(current_value "$setting")" == "$want" ]]; then
                echo "$(date): ✅ $setting restored to $want"
            else
                failed+=("$setting")
            fi
        done
    fi

    if [[ ${#failed[@]} -gt 0 ]]; then
        echo "$(date): ❌ Power settings have drifted: ${failed[*]}"
        if [[ "$CHECK_ONLY" != "1" ]]; then
            echo "$(date):    They can't be put back unattended until the sudo rule is installed:"
            echo "$(date):    sudo scripts/core/install_sudoers.sh"
            echo "$(date):    Or restore them now: scripts/core/ensure_power_settings.sh --interactive"
        fi
        return 1
    fi

    if [[ ${#drifted[@]} -eq 0 ]]; then
        echo "$(date): ✅ Power settings verified correct (${held[*]+${held[*]}})"
    fi
    return 0
}

# Only run if called directly
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
