"""Backups: a daily pg_dump -Fc of every tenant database (db_<id>, n8n_<id>) and the control database on the
ACTIVE site, 14 days kept, outside the repository; the PC pulls the cloud's copies whenever it is on
(take_over_pc --force restores from those); and restore, which is tested (deploy/tests/test_sandbox_e2e.py:
dump -> restore into a fresh database -> every table's row count equal).

Layout:  <SCOUT_BACKUP_DIR, default ~/scout-backups>/<site>/daily-<UTC stamp>/{db_x.dump, n8n_x.dump,
         scout_control.dump, manifest.json}      (switch-* directories, written by a switch, sit beside them)
"""
import calendar
import io
import json
import os
import shutil
import subprocess
import tarfile
import time

from . import control, sites
from .common import DeployError, backup_root, clean_env, log, now_utc, tenant
from .pg import Pg
from .switch import dump_tenant, restore_tenant, site_tenants

KEEP_DAYS = 14


def backup(site, force=False, keep_days=KEEP_DAYS):
    pg = Pg(site)
    lk = control.get_lock(pg)
    if not force and (lk is None or lk["state"] != "active"):
        log("backup: %s is %s, not active -- nothing to back up here (the active site holds the data)"
            % (site, lk["state"] if lk else "unlocked"))
        return None
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out = os.path.join(backup_root(), site, "daily-" + stamp)
    os.makedirs(out, exist_ok=True)
    manifest = {"site": site, "taken_at": now_utc(), "epoch": lk["epoch"] if lk else 0, "kind": "daily",
                "tenants": {}}
    for tid in site_tenants(site, pg):
        manifest["tenants"][tid] = dump_tenant(site, tid, out, pg)
    size = pg.dump(control.CONTROL_DB, os.path.join(out, control.CONTROL_DB + ".dump"))
    manifest["control"] = {"file": control.CONTROL_DB + ".dump", "bytes": size}
    with io.open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    removed = prune(os.path.join(backup_root(), site), keep_days)
    log("backup of %s: %d tenant(s) -> %s; %d old backup(s) pruned" % (site, len(manifest["tenants"]), out,
                                                                      len(removed)))
    return out


def _taken(d):
    try:
        with io.open(os.path.join(d, "manifest.json"), encoding="utf-8") as fh:
            ts = json.load(fh)["taken_at"]
        return calendar.timegm(time.strptime(ts, "%Y-%m-%dT%H:%M:%SZ"))
    except (OSError, ValueError, KeyError):
        return os.path.getmtime(d)


def prune(root, keep_days=KEEP_DAYS, now=None):
    """Remove backup directories older than keep_days. Only directories this module or a switch wrote."""
    now = now or time.time()
    removed = []
    if not os.path.isdir(root):
        return removed
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if os.path.isdir(d) and name.startswith(("daily-", "switch-")) and now - _taken(d) > keep_days * 86400:
            shutil.rmtree(d)
            removed.append(name)
    return removed


def verify_restore(site, backup_dir, tid=None):
    """Restore every database of a backup into fresh scratch databases (<db>__verify) and compare each table's
    row count with the manifest's; drop them afterwards. Touches no live database. Returns {db: tables}."""
    pg = Pg(site)
    with io.open(os.path.join(backup_dir, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    out = {}
    for t, dumps in sorted(manifest["tenants"].items()):
        if tid and t != tid:
            continue
        names = tenant.db_names(t)
        for db, d in sorted(dumps.items()):
            scratch = db + "__verify"
            pg.drop_db(scratch)
            pg.ensure_db(scratch, names["owner"])
            try:
                pg.restore(os.path.join(backup_dir, d["file"]), scratch)
                got = pg.table_counts(scratch)
            finally:
                pg.drop_db(scratch)
            if got != d["counts"]:
                bad = sorted(k for k in set(got) | set(d["counts"]) if got.get(k) != d["counts"].get(k))
                raise DeployError("restore of %s: counts differ in %s" % (db, ", ".join(bad[:10])))
            out[db] = len(got)
    return out


def restore(site, backup_dir, tid, yes=False):
    """Put a backup back as tenant `tid`'s live databases on `site` (old ones kept as <db>__prev). Refuses on
    an active site without --yes: newer data there is replaced."""
    pg = Pg(site)
    lk = control.get_lock(pg)
    if lk and lk["state"] == "active" and not yes:
        raise DeployError("%s is active: restoring replaces tenant %s's newer data. Re-run with --yes" % (site, tid))
    with io.open(os.path.join(backup_dir, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    if tid not in manifest["tenants"]:
        raise DeployError("backup %s has no tenant %s" % (backup_dir, tid))
    restore_tenant(site, tid, manifest["tenants"][tid], backup_dir, pg)
    log("restored %s on %s from %s (taken %s)" % (tid, site, backup_dir, manifest["taken_at"]))


def pull(remote_site="cloud", keep_days=KEEP_DAYS):
    """PC side, scheduled (deploy/README.md: Task Scheduler): copy every backup directory the cloud has and this
    PC does not, over SSH (the WireGuard address in deploy/secrets/sites.json), then prune to 14 days.
    Nothing happens when the server cannot be reached -- the PC simply tries again next time."""
    ep = sites.endpoint(remote_site)
    if not ep.get("ssh"):
        log("pull-backups: no ssh endpoint for %s in deploy/secrets/sites.json -- nothing to pull" % remote_site)
        return []
    remote_root = ep.get("backup_dir", "/home/deploy/scout-backups") + "/" + remote_site
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", ep["ssh"]]
    p = subprocess.run(ssh + ["ls", "-1", remote_root], capture_output=True, text=True, env=clean_env())
    if p.returncode != 0:
        log("pull-backups: %s unreachable or no backups (%s)" % (remote_site, p.stderr.strip()[-200:]))
        return []
    local_root = os.path.join(backup_root(), remote_site)
    os.makedirs(local_root, exist_ok=True)
    got = []
    for name in sorted(x for x in p.stdout.split() if x.startswith(("daily-", "switch-"))):
        if os.path.isfile(os.path.join(local_root, name, "manifest.json")):
            continue
        q = subprocess.run(ssh + ["tar", "-C", remote_root, "-cf", "-", name], capture_output=True, env=clean_env())
        if q.returncode != 0:
            log("pull-backups: could not read %s: %s" % (name, q.stderr.decode("utf-8", "replace")[-200:]))
            continue
        tmp = os.path.join(local_root, name + ".partial")
        shutil.rmtree(tmp, ignore_errors=True)
        with tarfile.open(fileobj=io.BytesIO(q.stdout)) as tf:
            for m in tf.getmembers():
                if not (m.isfile() or m.isdir()) or m.name.startswith(("/", "..")) or ".." in m.name.split("/"):
                    raise DeployError("refusing tar member %r from %s" % (m.name, remote_site))
            tf.extractall(tmp)
        os.replace(os.path.join(tmp, name), os.path.join(local_root, name))
        shutil.rmtree(tmp, ignore_errors=True)
        got.append(name)
    removed = prune(local_root, keep_days)
    log("pull-backups: %d new from %s, %d pruned, kept in %s" % (len(got), remote_site, len(removed), local_root))
    return got
