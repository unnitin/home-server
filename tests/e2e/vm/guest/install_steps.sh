#!/usr/bin/env bash
# Follow docs/INSTALL.md in a clean macOS VM, step by step, as a new user would.
# Run by rehearse_install.sh, inside the guest, as the admin user.
#
#   REF=release/v2.0.0 SUDO_PW=admin DATA_DISK_BYTES=<data disk size> bash install_steps.sh
#
# Steps a VM can't do are replaced, and each replacement says so (VM: …):
#   - mirrors deadlock in a macOS VM: plain APFS volumes stand in for the tiers
#   - no Docker in a VM: the compose file is validated instead of deployed
#   - nobody to click Open on Gatekeeper's first-launch dialog: the flag is cleared
#   - no Tailscale sign-in, no Plex claim, no iMessage
#   - nobody to type a password at sudo's prompts (no terminal): admin may sudo
#     without one until the sudo rule is installed (step 7), then must again
# Prints one line per step, "STEP <n> ok|FAIL <what>", and exits 1 if any failed.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=assert_vm.sh
source "$HERE/assert_vm.sh" || exit 3

REF="${REF:-main}"
REPO_URL="${REPO_URL:-https://github.com/unnitin/home-server.git}"
SUDO_PW="${SUDO_PW:?SUDO_PW: the guest admin password}"
DATA_DISK_BYTES="${DATA_DISK_BYTES:?DATA_DISK_BYTES: the size of the blank data disk}"
NOPASSWD=/etc/sudoers.d/admin-nopasswd
HS="$HOME/home-server"
FAILED=0

step() {  # step N "what" command...
    local n="$1" what="$2"
    shift 2
    echo "=== STEP $n: $what"
    if "$@"; then
        echo "STEP $n ok $what"
    else
        echo "STEP $n FAIL $what"
        FAILED=$((FAILED + 1))
    fi
}
as_root() { printf '%s\n' "$SUDO_PW" | sudo -S -p '' "$@"; }

vm_prepare() {
    # VM: stands in for typing your password at each sudo prompt. The base image
    # lets admin sudo without one, through a file whose mode (0644) makes
    # `visudo -c` fail; give it the mode sudo wants. Step 7 takes it away again.
    [[ -f "$NOPASSWD" ]] || { echo "admin" | as_root tee "$NOPASSWD" >/dev/null; }
    as_root chmod 0440 "$NOPASSWD" && as_root /usr/sbin/visudo -c >/dev/null
}

s1_code() {
    git clone -q "$REPO_URL" "$HS" && git -C "$HS" checkout -q "$REF" &&
        git -C "$HS" log --oneline -1
}

s2_tools() {
    cd "$HS" &&
        setup/setup.sh >/tmp/install-setup.log 2>&1 &&
        brew install -q python@3.11 >/tmp/install-python.log 2>&1 &&
        python3.11 -m pip install -q -e ".[mcp,agent]" >/tmp/install-pip.log 2>&1 &&
        command -v homelab homelab-agent &&
        homelab config validate
}

disk_field() { diskutil info -plist "$1" 2>/dev/null | plutil -extract "$2" raw - 2>/dev/null || true; }

s3_storage() {
    # VM: one blank virtual disk, two APFS volumes in place of the mirrors. The
    # disk is the one of exactly DATA_DISK_BYTES with nothing on it.
    local disk="" d container
    for d in $(diskutil list | awk '/^\/dev\/disk[0-9]+ / {sub("/dev/", "", $1); print $1}'); do
        [[ "$(disk_field "$d" TotalSize)" == "$DATA_DISK_BYTES" ]] || continue
        [[ -z "$(disk_field "$d" Content)" ]] && disk="$d"
    done
    [[ -n "$disk" ]] || { echo "no blank ${DATA_DISK_BYTES}-byte disk"; diskutil list; return 1; }
    echo "VM: data disk $disk"
    as_root diskutil eraseDisk APFS faststore GPT "$disk" >/dev/null &&
        container="$(diskutil info /Volumes/faststore | awk '/APFS Container:/ {print $3}')" &&
        as_root diskutil apfs addVolume "$container" APFS warmstore >/dev/null &&
        cd "$HS" && scripts/storage/setup_direct_mounts.sh | tail -1 &&
        [[ -d /Volumes/warmstore/movies && -d /Volumes/faststore/immich ]]
}

s4_docker_immich() {
    cd "$HS" && scripts/infrastructure/install_docker.sh | tail -2 &&
        docker compose version &&
        (
            cd services/immich && cp .env.example .env &&
                pw="$(openssl rand -base64 24 | tr -d '/+=')" &&
                sed -i '' "s/^IMMICH_DB_PASSWORD=.*/IMMICH_DB_PASSWORD=$pw/" .env &&
                docker compose config -q && echo "VM: compose file valid (no Docker to deploy it)"
        )
}

s5_apps() {
    cd "$HS" || return 1
    scripts/services/install_plex.sh </dev/null >/tmp/install-plex.log 2>&1 || return 1
    scripts/services/install_jellyfin.sh </dev/null >/tmp/install-jellyfin.log 2>&1 || return 1
    # VM: stands in for opening each app once and clicking Open.
    xattr -d com.apple.quarantine "/Applications/Plex Media Server.app" "/Applications/Jellyfin.app" ||
        return 1
    pkill -f "Plex Media Server.app/Contents/MacOS" || true # install_plex.sh's launch
    sleep 3
    scripts/services/configure_plex_direct.sh </dev/null >/tmp/install-plex-config.log 2>&1 || return 1
    scripts/services/configure_jellyfin.sh </dev/null >/tmp/install-jellyfin-config.log 2>&1 || return 1
    [[ -L "$HOME/Library/Application Support/Plex Media Server" ]] &&
        [[ -L "$HOME/Library/Application Support/jellyfin" ]]
}

s6_tailscale() {
    cd "$HS" && scripts/infrastructure/install_tailscale.sh </dev/null | tail -1 &&
        command -v tailscale && sudo -n brew services list | grep -E "^tailscale +started" &&
        echo "VM: not signed in (no tailscale up)"
}

s7_power_sudo() {
    cd "$HS" && scripts/infrastructure/configure_power.sh </dev/null | tail -1 &&
        sudo -n scripts/core/install_sudoers.sh --yes </dev/null | tail -1 &&
        scripts/core/install_sudoers.sh --check | tail -1 || return 1
    # From here sudo asks for a password, as on the mini: only the rule's exact
    # pmset commands run without one.
    sudo -n mv "$NOPASSWD" "/var/root/$(basename "$NOPASSWD").disabled" && sudo -k &&
        sudo -n /usr/bin/pmset -a displaysleep 1 && echo "the rule's pmset: no password" &&
        ! sudo -n /usr/bin/pmset -a sleep 5 2>/dev/null && echo "anything else: password"
}

s8_launchd() {
    cd "$HS" && scripts/automation/configure_launchd.sh </dev/null >/tmp/install-launchd.log 2>&1 &&
        tail -12 /tmp/install-launchd.log | grep -E "installed|Failed" &&
        grep -q "Skipping: Ollama isn't installed" /tmp/install-launchd.log &&
        for _ in $(seq 1 24); do
            lsof -nP -iTCP:18765 -sTCP:LISTEN >/dev/null && break
            sleep 5
        done && lsof -nP -iTCP:18765 -sTCP:LISTEN | tail -1
}

s9_secrets() { cd "$HS" && homelab secrets list; }

s10_token() {
    local token code
    cd "$HS" && token="$(homelab token create install-test --scope ops | grep -o 'hlk_[A-Za-z0-9_-]*' | head -1)" &&
        [[ -n "$token" ]] &&
        MCP_TOKEN="$token" python3.11 "$HERE/mcp_probe.py" http://127.0.0.1:18765/mcp >/tmp/install-probe.json &&
        python3.11 -c "import json; d=json.load(open('/tmp/install-probe.json')); print(len(d['tools']), 'tools;', d['calls']['system_overview']['summary'][:120])" &&
        code="$(curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:18765/mcp -H 'Content-Type: application/json' -d '{}')" &&
        echo "without a token: HTTP $code" && [[ "$code" == 401 ]]
}

s12_check() {
    # The apps' jobs wait 2 to 3 minutes after loading.
    for _ in $(seq 1 60); do
        [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:32400/identity)" == 200 ]] &&
            [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:8080/)" == 200 ]] && break
        sleep 5
    done
    cd "$HS" && homelab status | head -12
    python3.11 - <<'EOF'
import json, subprocess
r = json.loads(subprocess.run(["homelab", "tool", "system_overview", "verbose=true"],
                              capture_output=True, text=True).stdout)
bad = [c for c in r["checks"] if c["status"] == "fail"]
vm_only = ("colima", "immich", "tailscale", "tailnet")
unexpected = [c for c in bad if not any(k in c["id"] for k in vm_only)]
for c in unexpected:
    print("UNEXPECTED", c["id"], "-", c["message"])
print(f"{len(bad)} failing, {len(unexpected)} not explained by the VM (no Docker, no tailnet)")
raise SystemExit(1 if unexpected else 0)
EOF
}

vm_prepare
step 1 "get the code" s1_code
step 2 "bootstrap the tools" s2_tools
step 3 "storage (VM: APFS volumes for mirrors)" s3_storage
step 4 "Docker and Immich (VM: compose validated)" s4_docker_immich
step 5 "Plex and Jellyfin" s5_apps
step 6 "Tailscale (VM: not signed in)" s6_tailscale
step 7 "power and the sudo rule" s7_power_sudo
step 8 "LaunchD jobs" s8_launchd
step 9 "secrets" s9_secrets
step 10 "a token and an MCP client" s10_token
step 12 "check it" s12_check
echo "=== $FAILED step(s) failed"
((FAILED == 0))
