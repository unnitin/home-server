#!/usr/bin/env bash
# Stop a native app from the manifest (Plex, Jellyfin) until it's started again:
# unload its LaunchD job first, so the job's watcher (D32) and KeepAlive don't
# start the app again, then quit the app.
#
#   stop_native_app.sh plex
#
# Run by the MCP service_stop tool as a job, after a person approved the plan
# (T2). service_start loads the job again, which starts the app. A restart of
# the mini loads the job too: the plist stays installed.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/native_app.sh
source "$SCRIPT_DIR/lib/native_app.sh"

svc="${1:?usage: stop_native_app.sh SERVICE}"
app=$(_svc "$svc" APP)
label=$(_svc "$svc" LAUNCHD)
[[ -n "$app" ]] || { echo "❌ $svc is not a native app in the manifest" >&2; exit 1; }

echo "::stage unloading"
if [[ -n "$label" ]] && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1; then
    launchctl bootout "gui/$(id -u)/$label"
    echo "Unloaded $label: it won't start $app again"
else
    echo "${label:-$svc}'s job isn't loaded"
fi
echo "::progress 30"
echo "::stage quitting"
quit_native_app "$svc"
echo "::progress 100"
