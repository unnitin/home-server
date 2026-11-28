#!/usr/bin/env bash
# Configure Tailscale HTTPS serving with DNS fix
# This script resolves DNS resolution issues and sets up secure HTTPS access

set -euo pipefail

# Simple banner function
banner() { echo; echo "=== $* ==="; }

banner "Configuring Tailscale HTTPS with DNS Fix"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../core/environment.sh
source "$SCRIPT_DIR/../core/environment.sh"
# shellcheck source=lib/tailscale.sh
source "$SCRIPT_DIR/lib/tailscale.sh"

# Check if Tailscale is installed and running (the Mac app's CLI isn't on PATH;
# tailscale_cli finds it)
if ! tailscale_cli >/dev/null; then
    echo "ERROR: Tailscale not found. Please run scripts/infrastructure/install_tailscale.sh first"
    exit 1
fi

# Check Tailscale status
if ! ts status >/dev/null 2>&1; then
    echo "ERROR: Tailscale not connected. Open the Tailscale app, or run: tailscale up --accept-dns=true"
    exit 1
fi

# Get current Tailscale IP and hostname
TAILSCALE_IP=$(ts ip -4 2>/dev/null | head -1 || echo "")
TAILSCALE_HOSTNAME=$(ts_hostname)

if [[ -z "$TAILSCALE_IP" || -z "$TAILSCALE_HOSTNAME" ]]; then
    echo "ERROR: Could not determine Tailscale IP or hostname"
    exit 1
fi

echo "Tailscale IP: $TAILSCALE_IP"
echo "Tailscale Hostname: $TAILSCALE_HOSTNAME"

# Detect active network interface
NETWORK_INTERFACE=""
if networksetup -getairportnetwork en0 >/dev/null 2>&1; then
    NETWORK_INTERFACE="Wi-Fi"
elif networksetup -getinfo "Ethernet" | grep -q "IP address:"; then
    NETWORK_INTERFACE="Ethernet"
elif networksetup -getinfo "USB 10/100/1000 LAN" | grep -q "IP address:"; then
    NETWORK_INTERFACE="USB 10/100/1000 LAN"
else
    echo "ERROR: Could not determine active network interface"
    exit 1
fi

echo "Active network interface: $NETWORK_INTERFACE"

# Check current DNS servers
echo "Current DNS servers:"
networksetup -getdnsservers "$NETWORK_INTERFACE" || echo "No DNS servers set"

# Each change below needs sudo (your password) and is made only when it's not
# already in place, so a re-run with nothing to change asks for none.
DNS_CHANGED=0

# Configure DNS servers (Tailscale DNS + Cloudflare fallback)
WANT_DNS=$'100.100.100.100\n1.1.1.1'
if [[ "$(networksetup -getdnsservers "$NETWORK_INTERFACE" 2>/dev/null)" == "$WANT_DNS" ]]; then
    echo "DNS servers already set"
else
    echo "Configuring DNS servers..."
    sudo networksetup -setdnsservers "$NETWORK_INTERFACE" 100.100.100.100 1.1.1.1
    DNS_CHANGED=1
fi

# Create domain-specific resolver for .ts.net domains (permanent fix for macOS DNS issues)
WANT_RESOLVER=$'nameserver 100.100.100.100\nport 53'
if [[ -f /etc/resolver/ts.net && "$(cat /etc/resolver/ts.net)" == "$WANT_RESOLVER" ]]; then
    echo "The .ts.net resolver is already in place"
else
    echo "Configuring domain-specific DNS resolver for .ts.net..."
    sudo mkdir -p /etc/resolver
    printf '%s\n' "$WANT_RESOLVER" | sudo tee /etc/resolver/ts.net >/dev/null
    DNS_CHANGED=1
fi

if [[ "$DNS_CHANGED" == "1" ]]; then
    # Flush DNS cache
    echo "Flushing DNS cache..."
    sudo dscacheutil -flushcache
    sudo killall -HUP mDNSResponder

    # Wait for DNS to propagate
    sleep 3
fi

# Test DNS resolution
echo "Testing DNS resolution..."
if ping -c 1 "$TAILSCALE_HOSTNAME" >/dev/null 2>&1; then
    echo "SUCCESS: DNS resolution working for Tailscale domains"
else
    echo "WARNING: DNS may not be fully working yet, continuing..."
fi

# Configure HTTPS serving. One list of mappings (config/tailscale_serve.txt) for
# every service; this script used to point 443 at Immich while enable_landing.sh
# pointed it at the landing page, so the result depended on which ran last.
echo "Applying tailnet HTTPS mappings from config/tailscale_serve.txt..."
"$SCRIPT_DIR/apply_tailscale_serve.sh" --wait 30 || echo "WARNING: some mappings were not applied; re-run scripts/infrastructure/apply_tailscale_serve.sh"

# Show serve status
echo "Current Tailscale serve configuration:"
ts serve status || true

echo
echo "SECURE HTTPS URLS (tailnet only, from config/tailscale_serve.txt):"
while read -r port _ service _; do
    [[ -z "${port:-}" || "$port" == \#* ]] && continue
    if [[ "$port" == 443 ]]; then
        printf '  %-9s https://%s\n' "$service" "$TAILSCALE_HOSTNAME"
    else
        printf '  %-9s https://%s:%s\n' "$service" "$TAILSCALE_HOSTNAME" "$port"
    fi
done <"$HOMELAB_REPO/config/tailscale_serve.txt"

# Test connectivity
if curl -s -I "https://$TAILSCALE_HOSTNAME" | grep -q "HTTP/2"; then
    echo "SUCCESS: HTTPS serving is working! (HTTP/2 detected)"
else
    echo "WARNING: HTTPS may need a moment to become available"
fi

echo
echo "SUCCESS: Tailscale HTTPS configuration complete!"
echo "Your services are now accessible via secure HTTPS URLs from any device on your Tailscale network."
