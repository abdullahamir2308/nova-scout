"""Static checks of the files that run on Linux, and of the control migrations (python deploy/tests/test_static.py).

  * every deploy/ shell script, the Caddyfile, compose templates, the sink wrapper and control SQL: LF only;
  * deploy/server/harden.sh: `bash -n`, shellcheck when installed, and the rules it must keep (key-only SSH, no
    root login, ufw allowing only 80/tcp, 443/tcp, the WireGuard port, SSH only from the tunnel subnet plus the
    documented first-boot rule, fail2ban, unattended-upgrades). It is never executed here;
  * the Caddyfile validates with the pinned Caddy image (when Docker is up; container name w1t-caddy-validate);
  * postgres/control: W1 files only in 001-009, each in a transaction.
The script is never run on this PC.
"""
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.dirname(HERE)
REPO = os.path.dirname(DEPLOY)
N = [0]


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    N[0] += 1


def main():
    linux_files = (glob.glob(os.path.join(DEPLOY, "*.sh")) + glob.glob(os.path.join(DEPLOY, "server", "*.sh")) +
                   [os.path.join(DEPLOY, "caddy", "Caddyfile")] + glob.glob(os.path.join(DEPLOY, "compose", "*.yml")) +
                   glob.glob(os.path.join(DEPLOY, "sink", "*.js")) + glob.glob(os.path.join(DEPLOY, "scoutdeploy", "*")) +
                   glob.glob(os.path.join(REPO, "postgres", "control", "00*.sql")))
    # (W5's 010+ are not under .gitattributes' LF rules and arrive CRLF in this clone; psql reads either, and
    # scoutdeploy/control.py hashes every migration with CRLF folded to LF, so both sites agree on its sha256.)
    for f in linux_files:
        if os.path.isfile(f):
            with open(f, "rb") as fh:
                check(b"\r" not in fh.read(), "CR in %s (Linux-side file must be LF)" % f)

    h = os.path.join(DEPLOY, "server", "harden.sh")
    with open(h, encoding="utf-8") as fh:
        text = fh.read()
    bash = shutil.which("bash")
    if bash:
        p = subprocess.run([bash, "-n", h], capture_output=True, text=True)
        check(p.returncode == 0, "bash -n harden.sh: %s" % p.stderr)
    sc = shutil.which("shellcheck")
    if sc:
        for f in glob.glob(os.path.join(DEPLOY, "*.sh")) + [h]:
            p = subprocess.run([sc, "-S", "warning", f], capture_output=True, text=True)
            check(p.returncode == 0, "shellcheck %s:\n%s" % (f, p.stdout))
    else:
        print("note: shellcheck not installed -- bash -n and the rule checks only")
    for rule in ("PermitRootLogin no", "PasswordAuthentication no", "KbdInteractiveAuthentication no",
                 "AuthenticationMethods publickey", "ufw default deny incoming", "ufw allow 80/tcp",
                 "ufw allow 443/tcp", 'ufw allow "$WG_PORT/udp"', 'ufw allow from "$WG_SUBNET" to any port 22 proto tcp',
                 "fail2ban", "unattended-upgrades", 'Unattended-Upgrade::Automatic-Reboot "false"', "--lock-ssh-to-wg",
                 "adduser --disabled-password"):
        check(rule in text, "harden.sh lacks %r" % rule)
    allows = re.findall(r"^\s*ufw allow (.*?)(?: comment|$| >)", text, re.M)
    check(sorted(set(allows)) == sorted({'80/tcp', '443/tcp', '"$WG_PORT/udp"',
                                          'from "$WG_SUBNET" to any port 22 proto tcp', '22/tcp'}),
          "ufw allows exactly 80, 443, WireGuard, SSH from the tunnel (+ first boot): %r" % allows)
    first_boot = text.split('if [ "$FIRST_BOOT" -eq 1 ]; then', 1)[1].split("fi", 1)[0]
    check("ufw allow 22/tcp" in first_boot, "the public SSH rule only exists under --first-boot")

    ctl = sorted(os.path.basename(f) for f in glob.glob(os.path.join(REPO, "postgres", "control", "00*.sql")))
    # (W5's 010+ are not under .gitattributes' LF rules and arrive CRLF in this clone; psql reads either, and
    # scoutdeploy/control.py hashes every migration with CRLF folded to LF, so both sites agree on its sha256.)
    for f in ctl:
        n = int(f[:3])
        check(1 <= n <= 19, "control migration number %s in a reserved range" % f)
        if n <= 9:
            with open(os.path.join(REPO, "postgres", "control", f), encoding="utf-8") as fh:
                s = fh.read()
            check("BEGIN;" in s and "COMMIT;" in s, "%s in a transaction" % f)

    if shutil.which("docker") and subprocess.run(["docker", "version"], capture_output=True).returncode == 0:
        import json
        with open(os.path.join(DEPLOY, "images.json"), encoding="utf-8") as fh:
            img = json.load(fh)["caddy"]
        # The real site blocks (W5's app.caddy), imported by `import sites/*.caddy`.
        sites = os.path.join(DEPLOY, "caddy", "sites")
        check(glob.glob(os.path.join(sites, "*.caddy")), "deploy/caddy/sites/*.caddy present")
        with open(os.path.join(DEPLOY, "caddy", "Caddyfile"), encoding="utf-8") as fh:
            check(re.search(r"(?m)^import sites/\*\.caddy$", fh.read()), "the Caddyfile imports sites/*.caddy")
        env = dict(os.environ, MSYS_NO_PATHCONV="1")
        p = subprocess.run(["docker", "run", "--rm", "--name", "w1t-caddy-validate", "--network", "none",
                            "-v", os.path.join(DEPLOY, "caddy", "Caddyfile").replace("\\", "/") +
                            ":/etc/caddy/Caddyfile:ro", "-v", sites.replace("\\", "/") + ":/etc/caddy/sites:ro",
                            img, "caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter",
                            "caddyfile"], capture_output=True, text=True, env=env, timeout=300)
        check("Valid configuration" in p.stdout + p.stderr, "caddy validate:\n%s" % (p.stdout + p.stderr)[-800:])
        check("app.amitrixlabs.com" in subprocess.run(
            ["docker", "run", "--rm", "--name", "w1t-caddy-adapt", "--network", "none", "-v",
             os.path.join(DEPLOY, "caddy", "Caddyfile").replace("\\", "/") + ":/etc/caddy/Caddyfile:ro", "-v",
             sites.replace("\\", "/") + ":/etc/caddy/sites:ro", img, "caddy", "adapt", "--config",
             "/etc/caddy/Caddyfile"], capture_output=True, text=True, env=env, timeout=300).stdout,
            "the adapted Caddy config serves app.amitrixlabs.com (sites/*.caddy imported)")
    else:
        print("note: Docker not running -- Caddyfile not validated")
    print("static checks: %d passed" % N[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
