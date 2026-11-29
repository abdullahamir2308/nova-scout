#!/bin/sh
# On the cloud server: is the PC's Ollama reachable over the tunnel? (W4, docs/CLOUD_PLAN.md section 5)
#
#   sh check_tunnel.sh [pc_ip] [n8n_container]
#
# 1. the WireGuard handshake (wg show), 2. Ollama's /api/version from the host, 3. the same from a tenant's n8n
# container -- the path the GPU gate uses (containers leave through the host and are masqueraded to 10.77.0.1,
# the one source the PC's firewall rule admits). A PC that is off fails 1-3; that is normal, leads wait.
set -u
PC="${1:-10.77.0.2}"
N8N="${2:-}"
echo "== wg show wg0"; wg show wg0 latest-handshakes 2>&1 || echo "(wg0 not up)"
echo "== host -> http://$PC:11434/api/version"
curl -sS -m 3 "http://$PC:11434/api/version" || echo "(no answer within 3 s)"
echo
if [ -n "$N8N" ]; then
  echo "== $N8N -> http://$PC:11434/api/version"
  docker exec "$N8N" node -e "fetch('http://$PC:11434/api/version',{signal:AbortSignal.timeout(3000)}).then(r=>r.text()).then(t=>console.log(t),e=>console.log('(no answer: '+e.message+')'))"
fi
