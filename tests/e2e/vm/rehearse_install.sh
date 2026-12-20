#!/usr/bin/env bash
# Rehearse docs/INSTALL.md in a clean macOS VM, as a new user would.
#
#   rehearse_install.sh [--ref REF] [--keep] [--out DIR]
#
# A fresh clone of the base image (not the golden one: nothing of the mini in it)
# gets a blank data disk, clones the repo from GitHub at REF, and follows the
# guide step by step (guest/install_steps.sh, which lists what a VM can't do and
# what stands in for it). Then the VM restarts, and Plex, Jellyfin, the landing
# page and the MCP server must come back on their own.
#
# REF must be on GitHub. About 20 minutes; downloads Homebrew packages, Plex and
# Jellyfin. The VM is deleted afterwards unless --keep. Nothing on this Mac is
# touched: the guest's disks are files under ~/.homelab-sandbox.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$SCRIPT_DIR/lib.sh"

REF=main
KEEP=false
OUT=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --ref) REF="$2"; shift 2 ;;
        --keep) KEEP=true; shift ;;
        --out) OUT="$2"; shift 2 ;;
        -h | --help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) log_error "unknown argument: $1"; exit 2 ;;
    esac
done

NAME="homelab-install-$(date +%Y%m%d%H%M%S)"
OUT="${OUT:-$SANDBOX_DIR/$NAME-report}"
KIT=/private/var/tmp/homelab-vm
mkdir -p "$OUT"

cleanup() {
    if $KEEP; then
        log_info "Kept $NAME: tests/e2e/vm/vm.sh destroy $NAME"
    else
        vm_delete "$NAME"
    fi
}
trap cleanup EXIT

log_info "Cloning $VM_BASE_IMAGE to $NAME (a clean Mac)"
tart_cmd clone "$VM_BASE_IMAGE" "$NAME"
tart_cmd set "$NAME" --cpu "$VM_CPU" --memory "$VM_MEMORY_MB"
vm_make_disks "$NAME" # the blank disk the tiers go on
vm_start "$NAME"
vm_wait_ready "$NAME" 600
vm_wait_login "$NAME" 300
vm_push "$NAME" "$SCRIPT_DIR/guest" "$KIT"

rc=0
log_info "Following docs/INSTALL.md at $REF (log: $OUT/install.log)"
bytes=$(stat -f %z "$(vm_disk "$NAME")")
VM_EXEC_TIMEOUT=2700 vm_sh "$NAME" \
    "REF='$REF' SUDO_PW='$VM_PASSWORD' DATA_DISK_BYTES=$bytes bash $KIT/install_steps.sh" \
    >"$OUT/install.log" 2>&1 || rc=1
grep -E '^STEP|step\(s\) failed' "$OUT/install.log" || true

log_info "Restarting $NAME: everything must come back on its own"
vm_stop "$NAME"
vm_start "$NAME"
vm_wait_ready "$NAME" 600
vm_wait_login "$NAME" 300
vm_sh "$NAME" '
code() { curl -s -o /dev/null -w "%{http_code}" --max-time 3 "$1"; }
for _ in $(seq 1 72); do
    p=$(code http://127.0.0.1:32400/identity); l=$(code http://127.0.0.1:8080/)
    m=$(lsof -nP -iTCP:18765 -sTCP:LISTEN -t 2>/dev/null | head -1)
    [[ $p == 200 && $l == 200 && -n $m ]] && break
    sleep 5
done
mount | grep -oE "on /Volumes/(faststore|warmstore)" | tr "\n" " "; echo
echo "after restart: plex $p, jellyfin $(code http://127.0.0.1:8096/health), landing $l, mcp ${m:+listening}${m:-down}"
[[ $p == 200 && $l == 200 && -n $m ]]' >"$OUT/restart.log" 2>&1 || rc=1
cat "$OUT/restart.log"

if ((rc == 0)); then
    log_info "PASS: docs/INSTALL.md at $REF installs and comes back after a restart"
else
    log_error "FAIL: see $OUT/install.log and $OUT/restart.log"
fi
exit "$rc"
