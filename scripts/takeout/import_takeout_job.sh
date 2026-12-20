#!/usr/bin/env bash
set -euo pipefail

# The Takeout import as a job: what photos_import_takeout runs once a person
# approves its plan. Non-interactive, and it installs nothing: the importer's
# Python comes from setup_takeout_env.sh, ffmpeg and immich-go from Homebrew.
# The Immich API key is read from the Keychain into the importer's environment,
# never onto the job's or the importer's command line. immich-go 0.27 takes it
# only as -k, so it is in that process's arguments while it uploads (newer
# immich-go reads IMMICH_GO_UPLOAD_API_KEY). Progress goes out as ::stage,
# ::progress and ::result lines for the job's status.
#
# Usage: import_takeout_job.sh --source DIR --work DIR [--skip-upload] [--no-albums]

log_info()  { echo "[INFO]  $(date '+%H:%M:%S') $*"; }
log_error() { echo "[ERROR] $(date '+%H:%M:%S') $*" >&2; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "$SCRIPT_DIR/../core/environment.sh"

# LaunchD's default PATH doesn't include Homebrew (append, so an existing PATH wins)
for dir in /opt/homebrew/bin /usr/local/bin; do
    case ":$PATH:" in *":$dir:"*) ;; *) PATH="$PATH:$dir" ;; esac
done
export PATH

SOURCE="" WORK="" UPLOAD=1 ALBUMS=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --source) SOURCE="${2:-}"; shift 2 ;;
        --work) WORK="${2:-}"; shift 2 ;;
        --skip-upload) UPLOAD=0; shift ;;
        --no-albums) ALBUMS=0; shift ;;
        *) log_error "unknown argument: $1"; exit 2 ;;
    esac
done
[[ -n "$SOURCE" && -n "$WORK" ]] || { log_error "usage: $0 --source DIR --work DIR [--skip-upload] [--no-albums]"; exit 2; }

# Both on a really mounted tier: an empty mount-point folder isn't one, and the
# import would fill the internal disk
for path in "$SOURCE" "$WORK"; do
    on_tier=""
    for tier in $HOMELAB_TIERS; do
        mount="$(homelab_tier_mount "$tier")"
        if [[ "$path" == "$mount"/* ]]; then
            homelab_is_mounted "$mount" || { log_error "$tier is not mounted at $mount"; exit 1; }
            on_tier=1
        fi
    done
    [[ -n "$on_tier" ]] || { log_error "$path is not on a storage tier"; exit 2; }
done

PY="${TAKEOUT_PYTHON:-$HOMELAB_STATE_DIR/takeout-venv/bin/python3}"
if [[ ! -x "$PY" ]] || ! "$PY" -c 'import piexif, PIL, ffmpeg' 2>/dev/null; then
    log_error "the importer's Python isn't ready ($PY): run scripts/takeout/setup_takeout_env.sh"
    exit 2
fi
command -v ffmpeg >/dev/null 2>&1 || { log_error "ffmpeg isn't installed: brew install ffmpeg"; exit 2; }

args=(--takeout-dir "$SOURCE" --output-dir "$WORK" --progress --remove-extracted)
if [[ "$UPLOAD" == 1 ]]; then
    command -v immich-go >/dev/null 2>&1 || { log_error "immich-go isn't installed: brew install immich-app/immich-go/immich-go"; exit 2; }
    if [[ "${TEST_MODE:-0}" == 1 ]]; then
        credential="${IMMICH_API_KEY:-}"
    else
        credential=$(security find-generic-password -s homelab -a immich_api_key -w 2>/dev/null || true)
    fi
    [[ -n "$credential" ]] || { log_error "no Immich API key: python3 -m homelab secrets set immich_api_key"; exit 2; }
    export IMMICH_API_KEY="$credential"
    args+=(--immich-server "http://localhost:${HOMELAB_SVC_IMMICH_PORTS%% *}")
    [[ "$ALBUMS" == 1 ]] || args+=(--no-albums)
else
    args+=(--skip-upload)
fi

log_info "Importing the Takeout archives in $SOURCE (work folder $WORK)"
exec "$PY" "$SCRIPT_DIR/enhanced_takeout_import.py" "${args[@]}"
