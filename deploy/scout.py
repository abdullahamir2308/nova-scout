"""Scout deploy tool -- one entry point for every deploy/ script (docs/CLOUD_PLAN.md W1). deploy/README.md has
the walk-through. Runs on Windows (python, PowerShell 5.1 or Git Bash) and on the Linux server (python3).

  generate       --site S                  render deploy/state/S/ (compose + env files), refusing a public port
  up             --site S                  generate, base services, every tenant, then the start-up lock check
  down           --site S                  stop the site's projects (volumes are kept)
  status         --site S                  lock, tenants, published workflows, containers
  new-tenant     ID [--site S] [--workflows-dir D] [--no-workflows] [--no-publish] [--no-migrate]
  remove-tenant  ID [--site S] [--keep-files]           dry-run tenants only
  switch-to-cloud [--yes]                  pc -> cloud (SCOUT_CLOUD_SITE=sim: pc -> sim)
  switch-to-pc    [--yes]                  cloud -> pc
  switch         --from A --to B [--allow-stranded]
  take-over-pc   --force [--from DIR]      the cloud is gone: newest pulled backup -> PC, PC active
  resume         --site S --yes            make S active after a failed switch / a standby start
  backup         --site S [--force]        daily dump of the active site, 14 days kept
  pull-backups   [--from-site cloud]       PC side: copy the cloud's backups here
  restore        --site S --tenant ID --from DIR [--yes] | --verify
  monitor        --site S [--confirm-after N] [--ignore NAME,...]
  cloud-up       --host IP | --site sim --dry-run
  guard          --site S                  only the port/image guard over the rendered files

Default site: SCOUT_SITE or pc. A site whose daemon is remote (deploy/secrets/sites.json) gets the commands
that need compose forwarded to its server over SSH.
"""
import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from scoutdeploy import backup, cloudup, control, generate, guard, monitor, sites, stack, switch, tenantops  # noqa
from scoutdeploy.common import DeployError, tenant  # noqa: E402
from scoutdeploy.n8n import N8n  # noqa: E402
from scoutdeploy.pg import Pg  # noqa: E402

REMOTE_OK = {"switch", "switch-to-cloud", "switch-to-pc", "take-over-pc", "pull-backups", "cloud-up", "status",
             "resume"}


def cmd_up(a):
    pg, changed = tenantops.ensure_base(a.site)
    for tid in tenant.list_tenants(a.site):
        changed += tenantops.new_tenant(a.site, tid, workflows_dir=a.workflows_dir)
    state, why = switch.on_start(a.site)
    print("up %s: %d change(s); site is %s (%s)" % (a.site, len(changed), state, why))


def cmd_status(a):
    pg = Pg(a.site)
    print(json.dumps({"lock": control.get_lock(pg), "tenants": {
        tid: {"published": N8n(a.site, tid, pg=pg).published(),
              "site_state": tenantops.read_site_state(pg, tid)} for tid in switch.site_tenants(a.site, pg)}},
        indent=2, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="scout.py", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("command")
    ap.add_argument("tenant_id", nargs="?")
    ap.add_argument("--site", default=os.environ.get("SCOUT_SITE") or "pc")
    ap.add_argument("--tenant")
    ap.add_argument("--from", dest="src")
    ap.add_argument("--to", dest="dst")
    ap.add_argument("--from-site", default=None)
    ap.add_argument("--workflows-dir")
    ap.add_argument("--no-workflows", action="store_true")
    ap.add_argument("--no-publish", action="store_true")
    ap.add_argument("--no-migrate", action="store_true")
    ap.add_argument("--keep-files", action="store_true")
    ap.add_argument("--allow-stranded", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--verify", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--host")
    ap.add_argument("--confirm-after", type=int)
    ap.add_argument("--ignore", default="")
    a = ap.parse_args(argv)
    c = a.command
    cloud = os.environ.get("SCOUT_CLOUD_SITE") or "cloud"
    if sites.is_remote(a.site) and c not in REMOTE_OK and a.site != "pc":
        return stack.remote_scout(a.site, (argv if argv is not None else sys.argv[1:]))
    tid = a.tenant_id or a.tenant
    if c == "generate":
        print("\n".join(generate.generate(a.site)) or "(nothing changed)")
    elif c == "guard":
        files = generate.render(a.site, ensure_secrets=False)
        print("guard: %d compose file(s) pass" % guard.check_site_files(files, bool(sites.config(a.site).get("public"))))
    elif c == "up":
        cmd_up(a)
    elif c == "down":
        for t in tenant.list_tenants(a.site):
            stack.tenant_down(a.site, t)
        stack.base_down(a.site)
    elif c == "status":
        cmd_status(a)
    elif c == "new-tenant":
        tenantops.new_tenant(a.site, tid, workflows_dir=a.workflows_dir, import_workflows=not a.no_workflows,
                             publish=not a.no_publish, migrate=not a.no_migrate)
    elif c == "remove-tenant":
        tenantops.remove_tenant(a.site, tid, keep_files=a.keep_files)
    elif c in ("switch", "switch-to-cloud", "switch-to-pc"):
        src, dst = {"switch": (a.src, a.dst), "switch-to-cloud": ("pc", cloud), "switch-to-pc": (cloud, "pc")}[c]
        r = switch.switch(src, dst, allow_stranded=a.allow_stranded)
        print("switched %s -> %s (epoch %d) in %ss" % (src, dst, r["epoch"], r["seconds"]))
    elif c == "take-over-pc":
        r = switch.take_over_pc(force=a.force, source_dir=a.src)
        print("PC took over from the backup of %s: %s" % (r["taken_at"], ", ".join(r["restored"])))
    elif c == "resume":
        if not a.yes:
            raise DeployError("resume makes %s active: add --yes" % a.site)
        print(json.dumps(switch.resume(a.site), default=str))
    elif c == "backup":
        backup.backup(a.site, force=a.force)
    elif c == "pull-backups":
        backup.pull(a.from_site or cloud)
    elif c == "restore":
        if a.verify:
            print(json.dumps(backup.verify_restore(a.site, a.src, tid)))
        else:
            backup.restore(a.site, a.src, tid, yes=a.yes)
    elif c == "monitor":
        r = monitor.run_once(a.site, confirm_after=a.confirm_after, ignore=[x for x in a.ignore.split(",") if x])
        return 1 if r.get("problems") else 0
    elif c == "cloud-up":
        cloudup.cloud_up(host=a.host, site=a.site if a.site != "pc" else "cloud", dry_run=a.dry_run)
    else:
        ap.error("unknown command %r" % c)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except DeployError as e:
        print("ERROR: %s" % e, file=sys.stderr)
        sys.exit(1)
