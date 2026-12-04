#!/usr/bin/env bash
set -euo pipefail

# Set up the Takeout importer's own Python, once, on the mini: a venv beside
# the state database with the packages in requirements.txt. The import job
# (import_takeout_job.sh, photos_import_takeout) uses it and installs nothing
# itself. ffmpeg and immich-go come from Homebrew: this says if they're missing.
#
# Usage: setup_takeout_env.sh

log_info()  { echo "[INFO]  $(date '+%H:%M:%S') $*"; }
log_warn()  { echo "[WARN]  $(date '+%H:%M:%S') $*" >&2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "$SCRIPT_DIR/../core/environment.sh"
for dir in /opt/homebrew/bin /usr/local/bin; do
    case ":$PATH:" in *":$dir:"*) ;; *) PATH="$PATH:$dir" ;; esac
done

VENV="$HOMELAB_STATE_DIR/takeout-venv"
BASE="${TAKEOUT_BASE_PYTHON:-/opt/homebrew/bin/python3.11}"
if [[ ! -x "$VENV/bin/python3" ]]; then
    log_info "Creating $VENV with $BASE"
    mkdir -p "$HOMELAB_STATE_DIR"
    "$BASE" -m venv "$VENV"
fi
log_info "Installing the importer's packages into $VENV"
"$VENV/bin/python3" -m pip install --quiet --upgrade pip
"$VENV/bin/python3" -m pip install --quiet -r "$SCRIPT_DIR/requirements.txt"
"$VENV/bin/python3" -c 'import piexif, PIL, ffmpeg' && log_info "Packages ready"

missing=0
for tool in ffmpeg immich-go; do
    if command -v "$tool" >/dev/null 2>&1; then
        log_info "$tool: $(command -v "$tool")"
    else
        log_warn "$tool is missing: brew install $([[ $tool == immich-go ]] && echo immich-app/immich-go/immich-go || echo ffmpeg)"
        missing=1
    fi
done
if [[ $missing -eq 0 ]]; then
    log_info "Ready: photos_import_takeout can run"
else
    log_warn "Install what's missing, then photos_import_takeout can run"
fi
