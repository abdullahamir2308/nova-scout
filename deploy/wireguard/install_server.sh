#!/bin/sh
# Install the Scout WireGuard tunnel on the cloud server (W4, docs/CLOUD_PLAN.md section 5). Run as root, once,
# after deploy/wireguard/generate.py made generated/wg0.conf and it was copied to the server (cloud_up does that).
#
#   sh install_server.sh /path/to/wg0.conf [--dry-run]
#
# Brings up wg0 (10.77.0.1, UDP 51820) at boot via wg-quick@wg0. It does NOT open the firewall: W1's server
# hardening allows 80, 443 and the WireGuard port and nothing else (docs/CLOUD_PLAN.md section 4).
set -eu

CONF="${1:-}"
DRY=0
[ "${2:-}" = "--dry-run" ] && DRY=1
run() { if [ "$DRY" = 1 ]; then echo "would run: $*"; else "$@"; fi; }

[ -n "$CONF" ] && [ -f "$CONF" ] || { echo "usage: $0 /path/to/wg0.conf [--dry-run]" >&2; exit 2; }
grep -q '^\[Interface\]' "$CONF" && grep -q '^ListenPort' "$CONF" || { echo "$CONF is not a server config" >&2; exit 2; }
if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then echo "run as root" >&2; exit 1; fi

if ! command -v wg >/dev/null 2>&1; then
  run apt-get update
  run apt-get install -y --no-install-recommends wireguard-tools
fi
run install -d -m 700 /etc/wireguard
run install -m 600 "$CONF" /etc/wireguard/wg0.conf
run systemctl enable --now wg-quick@wg0
run wg show wg0
echo "wg0 is up. Check from here: sh $(dirname "$0")/check_tunnel.sh"
