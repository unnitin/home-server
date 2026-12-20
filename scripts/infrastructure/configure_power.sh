#!/usr/bin/env bash
# scripts/infrastructure/configure_power.sh
# Configure the Mac mini for 24/7 headless server operation.
#
# Two parts:
#   1. The manifest's power profile (sleep, displaysleep, disksleep, womp,
#      powernap, standby), applied by scripts/core/ensure_power_settings.sh: one
#      exact `pmset -a <setting> <value>` per setting, the commands the sudo rule
#      allows, so with the rule installed this part needs no password. The
#      io.homelab.powermgmt job keeps them from then on.
#   2. One-time extras the profile doesn't hold. Each is changed only when pmset
#      reports a different value, so a re-run with nothing to change asks for no
#      password.
#
# Run it from a terminal: it may ask for your password (sudo) for what the rule
# doesn't cover.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "${SCRIPT_DIR}/../core/environment.sh"

PMSET_BIN="/usr/bin/pmset"

# One-time settings outside the manifest's profile: "<pmset flag> <setting> <value>".
EXTRAS=(
    "-c hibernatemode 0"
    "-a acwake 1"
    "-a ttyskeepawake 1"
    "-a autopoweroff 0"
    "-a standbydelayhigh 0"
    "-a standbydelaylow 0"
    "-a sms 0"
)

current_value() {
    awk -v s="$1" '$1 == s { print $2; exit }' <<<"$(pmset -g 2>/dev/null || true)"
}

main() {
    echo "🔧 Configuring Mac mini power management for headless server operation..."
    echo ""
    echo "⚙️  The manifest's power profile..."
    local rc=0
    "${SCRIPT_DIR}/../core/ensure_power_settings.sh" --interactive || rc=1

    echo ""
    echo "⚙️  One-time settings outside the profile..."
    local entry flag setting value have
    for entry in "${EXTRAS[@]}"; do
        read -r flag setting value <<<"$entry"
        have=$(current_value "$setting")
        if [[ -z "$have" ]]; then
            echo "   - $setting: not on this Mac, skipped"
        elif [[ "$have" == "$value" ]]; then
            echo "   - $setting: already $value"
        elif sudo "$PMSET_BIN" "$flag" "$setting" "$value"; then
            echo "✅ $setting set to $value"
        else
            log_warn "Could not set $setting to $value"
        fi
    done

    echo ""
    echo "💡 Current power management settings:"
    pmset -g | grep -E "(sleep|displaysleep|disksleep|womp|powernap|standby|hibernatemode|sms)" | sed 's/^/   /' || true

    echo ""
    if [[ $rc -eq 0 ]]; then
        echo "✅ Mac mini configured for 24/7 headless server operation"
    else
        log_error "The power profile isn't fully applied (see above)"
    fi
    return $rc
}

# Only run if called directly
if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
