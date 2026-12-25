"""cloud_up: the first deploy to a new server (docs/CLOUD_PLAN.md section 8, steps 4-7).

    python deploy/scout.py cloud-up --host 203.0.113.10                 # the real thing (prompts nothing)
    python deploy/scout.py cloud-up --site sim --dry-run                # the tested rehearsal on this PC

Steps: (1) SSH in as root with the operator's key; (2) copy and run deploy/server/harden.sh (--first-boot
keeps SSH open on the public IP until the tunnel works; --install-docker); (3) copy the repository (git
archive of HEAD -- committed files only), the tenants allowed on the cloud (their tenant.json and secrets.env,
mode 600) and the cloud's base secrets; (4) on the server: `scout.py up --site cloud` -- base services,
control DB, every tenant provisioned and its workflows imported, all STANDBY (a new site never starts active);
(5) restore: the PC's newest backup is copied over and restored into the standby cloud, so it is warm (the
switch dumps and restores again anyway); (6) cron on the server: the daily backup and the 5-minute monitor;
(7) repoint: deploy/sites/cloud.json gets exists: true, deploy/secrets/sites.json the cloud's endpoint
(ssh://deploy@10.77.0.1 over WireGuard), and the n8n MCP repoint is printed. Then: switch_to_cloud.

--dry-run never opens an SSH connection: every remote command is printed instead. With --site sim (the
simulated cloud on this PC), the steps that have a local equivalent run for real against sim: generate,
bring up, provision every tenant standby, restore the PC's newest backup, mark the site as existing.
"""
import io
import json
import os
import shlex

from . import control, sites
from .common import DEPLOY, REPO, DeployError, backup_root, log, secrets_dir, tenant, write_private
from .generate import base_secrets_path, ensure_base_secrets
from .pg import Pg

REMOTE_REPO = "/opt/scout"
WG_CONF = os.path.join(DEPLOY, "wireguard", "generated", "wg0.conf")      # deploy/wireguard/generate.py
WG_INSTALL = os.path.join(DEPLOY, "wireguard", "install_server.sh")
DRY_NEWEST = "daily-NEWEST"   # dry-run stand-in; a real run resolves the PC's newest backup first


def plan(host, deploy_user="deploy", site="cloud", wg=None, newest=DRY_NEWEST):
    """`newest`: the name of the PC backup directory to restore (switch.latest_backup("pc")), resolved by
    cloud_up() BEFORE anything runs, so a PC without a backup fails before the server is touched."""
    wg = wg or sites.config(site).get("wireguard") or {}
    wg_subnet = ".".join(str(wg.get("server_ip", "10.77.0.1")).split(".")[:3]) + ".0/24"
    wg_port = int(wg.get("port", 51820))
    root, dep = "root@%s" % host, "%s@%s" % (deploy_user, host)
    tids = tenant.list_tenants(site)
    steps = [
        ("check SSH as root", ["ssh", "-o", "StrictHostKeyChecking=accept-new", root, "true"]),
        ("copy the WireGuard server config and installer",
         ["scp", WG_CONF, WG_INSTALL, root + ":/root/"]),
        ("install WireGuard (wg0, %s)" % wg.get("server_ip", "10.77.0.1"),
         ["ssh", root, "sh /root/install_server.sh /root/wg0.conf && shred -u /root/wg0.conf"]),
        ("copy harden.sh", ["scp", os.path.join(DEPLOY, "server", "harden.sh"), root + ":/root/scout-harden.sh"]),
        ("harden (first boot, docker)", ["ssh", root, "bash /root/scout-harden.sh --deploy-user %s --pubkey-file "
                                         "/root/.ssh/authorized_keys --wg-port %d --wg-subnet %s --first-boot "
                                         "--install-docker" % (deploy_user, wg_port, wg_subnet)]),
        ("copy the repository (git archive HEAD)",
         ["sh", "-c", "git -C %s archive --format=tar HEAD | ssh %s 'sudo install -d -o %s -g %s %s && tar -x -C %s'"
          % (shlex.quote(REPO), dep, deploy_user, deploy_user, REMOTE_REPO, REMOTE_REPO)]),
    ]
    for tid in tids:
        steps.append(("copy tenant %s (tenant.json, secrets.env mode 600)" % tid,
                      ["sh", "-c", "tar -C %s -cf - %s | ssh %s 'tar -x -C %s/tenants && chmod 600 %s/tenants/%s/"
                       "secrets.env'" % (shlex.quote(tenant.tenants_dir()), tid, dep, REMOTE_REPO, REMOTE_REPO,
                                         tid)]))
    steps += [
        ("copy the cloud's base secrets",
         ["sh", "-c", "ssh %s 'install -d -m 700 %s/deploy/secrets' && scp %s %s:%s/deploy/secrets/%s && "
          "ssh %s chmod 600 %s/deploy/secrets/%s" % (dep, REMOTE_REPO, shlex.quote(base_secrets_path(site)), dep,
                                                    REMOTE_REPO, os.path.basename(base_secrets_path(site)), dep,
                                                    REMOTE_REPO, os.path.basename(base_secrets_path(site)))]),
        ("bring the site up, every tenant standby", ["ssh", dep, "cd %s && python3 deploy/scout.py up --site %s"
                                                     % (REMOTE_REPO, site)]),
        ("copy the PC's newest backup (%s)" % newest,
         ["sh", "-c", "tar -C %s -cf - %s | ssh %s 'install -d ~/scout-backups && tar -x -C ~/scout-backups'"
          % (shlex.quote(backup_root()), shlex.quote("pc/" + newest), dep)]),
        ("restore it into the standby cloud", ["ssh", dep, "cd %s && for t in %s; do python3 deploy/scout.py restore "
                                               "--site %s --tenant $t --from ~/scout-backups/%s; done"
                                               % (REMOTE_REPO, " ".join(tids), site, shlex.quote("pc/" + newest))]),
        ("cron: daily backup 03:15 UTC, monitor every 5 minutes",
         ["ssh", dep, "(crontab -l 2>/dev/null | grep -v scout.py; echo '15 3 * * * cd %s && python3 deploy/scout.py "
          "backup --site %s >> ~/scout-backup.log 2>&1'; echo '*/5 * * * * cd %s && python3 deploy/scout.py "
          "monitor --site %s >> ~/scout-monitor.log 2>&1') | crontab -" % (REMOTE_REPO, site, REMOTE_REPO, site)]),
    ]
    return steps


def mark_exists(site, ep):
    """deploy/sites/<site>.json exists: true (commit it), and the endpoint into deploy/secrets/sites.json."""
    path = os.path.join(tenant.sites_dir(), site + ".json")
    with io.open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not cfg.get("exists"):
        cfg["exists"] = True
        with io.open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
    if ep:
        p = os.path.join(secrets_dir(), "sites.json")
        cur = sites.endpoints()
        cur[site] = ep
        write_private(p, json.dumps(cur, indent=2) + "\n")


def cloud_up(host=None, site="cloud", dry_run=False, deploy_user="deploy"):
    if site not in ("cloud", "sim"):
        raise DeployError("cloud-up deploys the cloud (or rehearses on sim)")
    if not dry_run and site == "sim":
        raise DeployError("--site sim is a rehearsal: add --dry-run")
    if not host and not dry_run:
        raise DeployError("--host <server IP> is required")
    added = ensure_base_secrets(site)
    for k, n in sorted(added.items()):
        log("  generated %s for %s (%d characters)" % (k, site, n))
    executed, printed = [], []
    newest = DRY_NEWEST
    if not dry_run:
        # Everything a real run needs, checked before the first remote command (no half-built server).
        from .switch import latest_backup
        newest = os.path.basename(latest_backup("pc"))      # raises DeployError when the PC has no backup
        for need, how in ((WG_CONF, "python deploy/wireguard/generate.py --site %s" % site), (WG_INSTALL, "")):
            if not os.path.isfile(need):
                raise DeployError("%s is missing%s" % (need, (" -- run `%s` first" % how) if how else ""))
        log("  restoring the PC's newest backup: %s" % newest)
    for what, cmd in plan(host or "<server-ip>", deploy_user, site, newest=newest):
        if dry_run:
            printed.append(cmd)
            log("  [dry-run] %s: %s" % (what, " ".join(cmd)))
        else:
            from .common import run
            log("  %s" % what)
            run(cmd, timeout=3600)
            executed.append(cmd)
    if dry_run and site == "sim":
        log("  [rehearsal on sim] running the local equivalents")
        from .switch import latest_backup, restore_tenant
        from .tenantops import new_tenant
        for tid in tenant.list_tenants(site):
            new_tenant(site, tid, workflows_dir=os.environ.get("SCOUT_WORKFLOWS_DIR"))
        pg = Pg(site)
        lk = control.get_lock(pg)
        if lk["state"] == "active":
            raise DeployError("%s came up active -- refusing" % site)
        try:
            src = latest_backup("pc")
        except DeployError as e:
            src = None
            log("  no PC backup to restore (%s)" % e)
        if src:
            with io.open(os.path.join(src, "manifest.json"), encoding="utf-8") as fh:
                manifest = json.load(fh)
            for tid, dumps in sorted(manifest["tenants"].items()):
                if site in tenant.load(tid)["sites"]:
                    restore_tenant(site, tid, dumps, src, pg)
                    from .n8n import N8n
                    from .switch import OFF
                    N8n(site, tid, pg=pg).unpublish(OFF)
            log("  restored %s into standby %s" % (src, site))
        mark_exists(site, None)
    elif not dry_run:
        wg = sites.config(site).get("wireguard") or {}
        target = "%s@%s" % (deploy_user, wg.get("server_ip", "10.77.0.1"))
        mark_exists(site, {"docker_host": "ssh://" + target, "ssh": target, "repo": REMOTE_REPO,
                           "public_ip": host, "backup_dir": "/home/%s/scout-backups" % deploy_user})
    log("cloud-up %s: %s. Next: once `ssh %s@10.77.0.1` works over WireGuard, run on the server "
        "`sudo bash /root/scout-harden.sh --lock-ssh-to-wg`; repoint the n8n MCP with an SSH tunnel "
        "(`ssh -N -L 127.0.0.1:5688:127.0.0.1:5678 %s@10.77.0.1`, MCP URL http://127.0.0.1:5688); then "
        "switch_to_cloud." % (site, "rehearsed" if dry_run else "deployed", deploy_user, deploy_user))
    return {"printed": printed, "executed": executed}
