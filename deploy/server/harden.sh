#!/usr/bin/env bash
# Harden a fresh Ubuntu LTS server for Scout (docs/CLOUD_PLAN.md W1). Run as root, once, by cloud_up; safe to
# re-run (every step checks before it changes). NEVER run this on the operator's PC.
#
#   bash harden.sh --deploy-user deploy --pubkey-file /root/.ssh/authorized_keys \
#                  --wg-port 51820 --wg-subnet 10.77.0.0/24 [--first-boot] [--install-docker]
#   bash harden.sh --lock-ssh-to-wg --wg-subnet 10.77.0.0/24     # later, once the tunnel is proven
#
# What it does:
#   1. apt update + full-upgrade (non-interactive), installs ufw, fail2ban, unattended-upgrades, python3, git;
#   2. a non-root deploy user (sudo, docker group) holding the given SSH public key(s);
#   3. sshd: key-only (no passwords, no keyboard-interactive), no root login, at most 3 tries;
#   4. ufw: deny incoming; allow 80/tcp, 443/tcp, the WireGuard UDP port; SSH only from the WireGuard subnet.
#      FIRST-BOOT EXCEPTION: with --first-boot, SSH (22/tcp) is also allowed from anywhere, because cloud_up
#      reaches the server over its public IP before the tunnel exists. `--lock-ssh-to-wg` removes that rule;
#      cloud_up prints the command, to be run after `ssh deploy@10.77.0.1` has been seen to work.
#   5. fail2ban on sshd; unattended-upgrades for security updates (auto-reboot off: a reboot is the operator's);
#   6. optionally Docker Engine + compose plugin from Docker's apt repository.
set -euo pipefail

DEPLOY_USER="deploy"
PUBKEY_FILE=""
WG_PORT="51820"
WG_SUBNET="10.77.0.0/24"
FIRST_BOOT=0
INSTALL_DOCKER=0
LOCK_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --deploy-user) DEPLOY_USER="$2"; shift 2 ;;
    --pubkey-file) PUBKEY_FILE="$2"; shift 2 ;;
    --wg-port) WG_PORT="$2"; shift 2 ;;
    --wg-subnet) WG_SUBNET="$2"; shift 2 ;;
    --first-boot) FIRST_BOOT=1; shift ;;
    --install-docker) INSTALL_DOCKER=1; shift ;;
    --lock-ssh-to-wg) LOCK_ONLY=1; shift ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$(id -u)" -ne 0 ]; then
  echo "run as root" >&2
  exit 2
fi
if ! grep -qi ubuntu /etc/os-release; then
  echo "this script is for Ubuntu LTS" >&2
  exit 2
fi
case "$WG_PORT" in ''|*[!0-9]*) echo "bad --wg-port" >&2; exit 2 ;; esac
case "$WG_SUBNET" in */*) ;; *) echo "bad --wg-subnet" >&2; exit 2 ;; esac

lock_ssh() {
  ufw allow from "$WG_SUBNET" to any port 22 proto tcp comment 'ssh over WireGuard' >/dev/null
  while ufw status numbered | grep -q 'ssh first boot'; do
    n="$(ufw status numbered | grep 'ssh first boot' | head -n1 | sed -e 's/^\[ *\([0-9]*\)\].*/\1/')"
    ufw --force delete "$n" >/dev/null
  done
  echo "ssh: only from $WG_SUBNET"
}

if [ "$LOCK_ONLY" -eq 1 ]; then
  lock_ssh
  ufw status verbose
  exit 0
fi

if [ -z "$PUBKEY_FILE" ] || [ ! -s "$PUBKEY_FILE" ]; then
  echo "--pubkey-file must name a non-empty authorized_keys file (key-only SSH would lock you out)" >&2
  exit 2
fi

export DEBIAN_FRONTEND=noninteractive
echo "== 1. updates"
apt-get update -q
apt-get -q -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold full-upgrade
apt-get -q -y install ufw fail2ban unattended-upgrades python3 git ca-certificates curl tar

echo "== 2. deploy user $DEPLOY_USER"
if ! id "$DEPLOY_USER" >/dev/null 2>&1; then
  adduser --disabled-password --gecos "" "$DEPLOY_USER"
fi
usermod -aG sudo "$DEPLOY_USER"
install -d -m 700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "/home/$DEPLOY_USER/.ssh"
touch "/home/$DEPLOY_USER/.ssh/authorized_keys"
while IFS= read -r key; do
  [ -n "$key" ] || continue
  grep -qxF "$key" "/home/$DEPLOY_USER/.ssh/authorized_keys" || printf '%s\n' "$key" >> "/home/$DEPLOY_USER/.ssh/authorized_keys"
done < "$PUBKEY_FILE"
chown "$DEPLOY_USER:$DEPLOY_USER" "/home/$DEPLOY_USER/.ssh/authorized_keys"
chmod 600 "/home/$DEPLOY_USER/.ssh/authorized_keys"
# sudo without a password for the deploy user only (it has no password: key-only).
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$DEPLOY_USER" > "/etc/sudoers.d/90-$DEPLOY_USER"
chmod 440 "/etc/sudoers.d/90-$DEPLOY_USER"
visudo -cf "/etc/sudoers.d/90-$DEPLOY_USER" >/dev/null
install -d -m 700 -o "$DEPLOY_USER" -g "$DEPLOY_USER" "/home/$DEPLOY_USER/scout-backups"

echo "== 3. sshd: key-only, no root"
cat > /etc/ssh/sshd_config.d/10-scout-hardening.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
PubkeyAuthentication yes
AuthenticationMethods publickey
MaxAuthTries 3
X11Forwarding no
AllowAgentForwarding no
EOF
sshd -t
systemctl reload ssh 2>/dev/null || systemctl reload sshd

echo "== 4. firewall"
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 80/tcp comment 'caddy http (ACME, redirect)' >/dev/null
ufw allow 443/tcp comment 'caddy https' >/dev/null
ufw allow "$WG_PORT/udp" comment 'wireguard' >/dev/null
ufw allow from "$WG_SUBNET" to any port 22 proto tcp comment 'ssh over WireGuard' >/dev/null
if [ "$FIRST_BOOT" -eq 1 ]; then
  ufw allow 22/tcp comment 'ssh first boot - remove with --lock-ssh-to-wg' >/dev/null
  echo "FIRST BOOT: ssh open from anywhere until: bash harden.sh --lock-ssh-to-wg --wg-subnet $WG_SUBNET"
fi
ufw --force enable >/dev/null
ufw status verbose

echo "== 5. fail2ban + unattended-upgrades"
cat > /etc/fail2ban/jail.d/scout-sshd.conf <<'EOF'
[sshd]
enabled = true
backend = systemd
maxretry = 5
findtime = 10m
bantime = 1h
EOF
systemctl enable --now fail2ban >/dev/null
systemctl restart fail2ban
cat > /etc/apt/apt.conf.d/20auto-upgrades <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
APT::Periodic::AutocleanInterval "7";
EOF
cat > /etc/apt/apt.conf.d/52scout-unattended <<'EOF'
Unattended-Upgrade::Automatic-Reboot "false";
Unattended-Upgrade::Remove-Unused-Dependencies "true";
EOF
systemctl enable --now unattended-upgrades >/dev/null

if [ "$INSTALL_DOCKER" -eq 1 ]; then
  echo "== 6. docker engine"
  if ! command -v docker >/dev/null 2>&1; then
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc
    # shellcheck disable=SC1091
    codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
    printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu %s stable\n' \
      "$(dpkg --print-architecture)" "$codename" > /etc/apt/sources.list.d/docker.list
    apt-get update -q
    apt-get -q -y install docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  fi
  usermod -aG docker "$DEPLOY_USER"
  # Docker publishes ports through its own iptables chains, bypassing ufw: that is why every compose port is
  # bound to 127.0.0.1 and only Caddy publishes 80/443 (deploy/scoutdeploy/guard.py refuses anything else).
  systemctl enable --now docker >/dev/null
fi

echo "hardening done."
