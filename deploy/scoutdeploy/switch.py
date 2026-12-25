"""The active-site lock in action: switch, take-over, resume, and what a site does on start
(docs/CLOUD_PLAN.md section 4a, docs/tenancy.md section 6).

INVARIANT: at no moment are two sites active. A switch therefore pauses the active site BEFORE anything else,
and the new site becomes active only after everything else succeeded; the old site goes from paused to standby
after that, never through active. On any failure after the pause both sites are left paused (sending
unpublished, settings.site_state = 'standby') and the error says what happened -- `scout.py resume` is the way
out, once a person has looked.

Sequence of switch(A -> B), exactly as the plan's section 4a:
  1. preflight: both sites reachable, A active, B not active, every tenant of A allowed on B;
  2. pause: A's and B's lock -> paused; every tenant DB on both -> settings.site_state = standby; SENDING_SET
     and PIPELINE_SET unpublished on both; wait for A's running executions of those workflows to finish;
  3. dump A: pg_dump -Fc of db_<id> and n8n_<id> per tenant (kept under the backup dir as a switch backup);
  4. restore on B: tenant provisioned on B if missing; B's n8n stopped; each dump restored into a fresh
     database that then takes the real name (the old one kept as <name>__prev until the next switch); row
     counts compared table by table; n8n started;
  5. the Sent-mirror reconcile on B (n8n/sendtrack/reconcile_sent_mirror.py --apply, parameterised by env);
  6. B: settings.site_state = active, tenant.workflows.published published; B's lock -> active, epoch + 1;
  7. A's lock -> standby with the same epoch (it was paused throughout).
"""
import io
import json
import os
import sys
import tempfile
import time

from . import control, sites, stack
from .common import REPO, DeployError, backup_root, clean_env, log, now_utc, run, tenant, wait_for, write_private
from .generate import mailbox
from .n8n import N8n
from .pg import Pg
from .tenantops import desired_published, new_tenant, read_site_state, write_site_state

OFF = list(tenant.SENDING_SET) + list(tenant.PIPELINE_SET)
RECONCILE = os.path.join(REPO, "n8n", "sendtrack", "reconcile_sent_mirror.py")


def site_tenants(site, pg):
    reg = set(control.registered(pg)) if pg.db_exists(control.CONTROL_DB) else set()
    return [t for t in tenant.list_tenants(site) if t in reg]


def lock_of(site):
    try:
        if not sites.reachable(site):
            return None
        pg = Pg(site)
        if not pg.ready() or not pg.db_exists(control.CONTROL_DB):
            return None
        lk = control.get_lock(pg)
        # W7: only the peer's own row counts. On the server the PC's endpoint is unknown, its Postgres container
        # has the cloud's name, and the lookup lands on the cloud's OWN lock -- which then read as "the PC is
        # active" and put the cloud on standby at every start. A row for another site means: not reached.
        if lk is None or lk["site"] != site:
            return None
        return lk
    except Exception:  # noqa: BLE001 -- unreachable is an answer
        return None


# ---------------------------------------------------------------------------------------------------------
# applying a state to every tenant of a site
# ---------------------------------------------------------------------------------------------------------
def pause_site(site, note, by):
    """Lock paused, every tenant standby and SENDING/PIPELINE unpublished. Returns tenants touched."""
    pg = Pg(site)
    lk = control.get_lock(pg)
    if lk is None:
        raise DeployError("site %s has no lock row" % site)
    control.set_lock(pg, "paused", by=by, note=note)
    tids = site_tenants(site, pg)
    for tid in tids:
        write_site_state(pg, tid, "paused")
        n = N8n(site, tid, pg=pg)
        if n.running():
            n.unpublish(OFF)
        elif any(w in OFF for w in n.published()):
            raise DeployError("n8n of %s on %s is not running but its database has sending workflows published"
                              % (tid, site))
    return tids


def enforce(site, state):
    """Make every tenant of the site match `state` (active / standby / paused): settings and published sets."""
    pg = Pg(site)
    changed = []
    for tid in site_tenants(site, pg):
        t = tenant.load(tid, site=site)
        n = N8n(site, tid, pg=pg)
        if state != "active":
            changed += write_site_state(pg, tid, state)
        if n.running():
            n.wait_healthy()
            ch, missing = n.apply_published(desired_published(t, state))
            changed += ch
        if state == "active":
            changed += write_site_state(pg, tid, state)
    return changed


def assert_not_active(site):
    lk = lock_of(site)
    if lk and lk["state"] == "active":
        raise DeployError("site %s is active (epoch %d) -- refusing" % (site, lk["epoch"]))
    return lk


# ---------------------------------------------------------------------------------------------------------
# dump / restore
# ---------------------------------------------------------------------------------------------------------
def dump_tenant(site, tid, outdir, pg=None):
    pg = pg or Pg(site)
    names = tenant.db_names(tid)
    out = {}
    for kind in ("data", "n8n"):
        db = names[kind]
        path = os.path.join(outdir, db + ".dump")
        size, counts = pg.dump_with_counts(db, path)       # the counts are the dump's own (one snapshot)
        out[db] = {"file": os.path.basename(path), "bytes": size, "counts": counts}
    return out


def restore_db(pg, path, db, owner, connect, expect_counts=None):
    """Restore a dump into a fresh database that then takes the name `db` (the old one -> <db>__prev)."""
    incoming, prev = db + "__incoming", db + "__prev"
    pg.drop_db(incoming)
    pg.ensure_db(incoming, owner, connect=connect)
    pg.restore(path, incoming)
    got = pg.table_counts(incoming)
    if expect_counts is not None and got != expect_counts:
        diff = sorted(k for k in set(got) | set(expect_counts) if got.get(k) != expect_counts.get(k))
        pg.drop_db(incoming)
        raise DeployError("restore of %s: row counts differ from the source in %s" % (db, ", ".join(diff[:10])))
    pg.drop_db(prev)
    if pg.db_exists(db):
        pg.terminate(db)
        pg.psql("ALTER DATABASE %s RENAME TO %s;" % (db, prev))
    pg.terminate(incoming)
    pg.psql("ALTER DATABASE %s RENAME TO %s;" % (incoming, db))
    pg.ensure_db(db, owner, connect=connect)
    return got


def restore_tenant(site, tid, dumps, srcdir, pg=None):
    pg = pg or Pg(site)
    names = tenant.db_names(tid)
    cfg = sites.config(site)
    n8n_c = sites.n8n_container(cfg, tid)
    stack.stop_container(site, n8n_c)
    try:
        restore_db(pg, os.path.join(srcdir, dumps[names["data"]]["file"]), names["data"], names["owner"],
                   (names["dash"],), dumps[names["data"]].get("counts"))
        restore_db(pg, os.path.join(srcdir, dumps[names["n8n"]]["file"]), names["n8n"], names["owner"], (),
                   dumps[names["n8n"]].get("counts"))
        # A restored n8n database says which workflows were published where it came from (a daily backup of an
        # active site: all of them). n8n activates those on start, so before it starts here -- on a site that
        # is paused or standby at this moment, always -- SENDING_SET and PIPELINE_SET are unpublished in the
        # database itself, the same two columns n8n's own unpublish clears. The caller publishes them only
        # once this site is the active one.
        pg.psql("UPDATE workflow_entity SET active = false, \"activeVersionId\" = NULL WHERE id IN (%s) AND "
                "(active OR \"activeVersionId\" IS NOT NULL);" % ",".join("'%s'" % w for w in OFF), db=names["n8n"])
    finally:
        stack.start_container(site, n8n_c)
    N8n(site, tid, cfg, pg).wait_healthy()


LOGIN_COLS = "email, password_hash, tenant_id, disabled, created_at, password_set_at, note"


def copy_logins(src_pg, dst_pg, src_db=control.CONTROL_DB):
    """The dashboard's logins follow the data (dashboard/README.md: a login made on the active site follows
    it): scout_control.dashboard_users of the source replaces the destination's, in one transaction; the
    destination's sessions end (sign in again there). Nothing else of the control DB moves -- the lock and the
    registry are each site's own. Returns the number of logins copied (None when a side has no table yet)."""
    has = "SELECT to_regclass('public.dashboard_users') IS NOT NULL;"
    if src_pg.scalar(has, db=src_db) != "t" or dst_pg.scalar(has, db=control.CONTROL_DB) != "t":
        log("  dashboard logins: not copied (control migration 010 not applied on both sides)")
        return None
    data = src_pg.psql("COPY (SELECT %s FROM dashboard_users ORDER BY id) TO STDOUT;" % LOGIN_COLS,
                       db=src_db).stdout
    if data and not data.endswith("\n"):
        data += "\n"
    dst_pg.psql("BEGIN;\nDELETE FROM dashboard_sessions;\nDELETE FROM dashboard_users;\n"
                "COPY dashboard_users (%s) FROM STDIN;\n%s\\.\nCOMMIT;\n" % (LOGIN_COLS, data), db=control.CONTROL_DB)
    n = len([ln for ln in data.splitlines() if ln])
    log("  dashboard logins: %d copied" % n)
    return n


# ---------------------------------------------------------------------------------------------------------
# the Sent-mirror reconcile
# ---------------------------------------------------------------------------------------------------------
def pgsuper(site):
    from .generate import base_secrets
    return base_secrets(site)["SCOUT_PG_SUPERUSER"]


def reconcile(site, tid):
    """n8n/sendtrack/reconcile_sent_mirror.py --apply against this tenant's database on `site` (called, never
    edited). Its parameters are env: NOVASCOUT_PG_CONTAINER, NOVASCOUT_RECONCILE_DB, NOVASCOUT_ENV_FILE (a
    private temp file holding only this tenant's mailbox), DOCKER_HOST for a remote site. A dry tenant has no
    mailbox, so it is skipped -- unless SCOUT_RECONCILE_CMD names a stand-in (the tests' stub)."""
    cfg = sites.config(site)
    t = tenant.load(tid, site=site)
    cmd = os.environ.get("SCOUT_RECONCILE_CMD")
    if tenant.is_dry(tid) and not cmd:
        log("  reconcile %s: skipped (dry tenant, no mailbox)" % tid)
        return "skipped"
    sec = tenant.secrets(tid)
    mb = mailbox(t)
    d = tempfile.mkdtemp(prefix="scout-reconcile-")
    envf = os.path.join(d, "mailbox.env")
    write_private(envf, "".join("%s=%s\n" % kv for kv in [
        ("NOVASCOUT_MAILBOX_ADDRESS", mb["address"]),
        ("NOVASCOUT_MAILBOX_PASSWORD", "" if tenant.is_dry(tid) else sec.get("MAILBOX_PASSWORD", "")),
        ("NOVASCOUT_IMAP_HOST", "" if tenant.is_dry(tid) else mb["imap_host"]),
        ("NOVASCOUT_IMAP_PORT", str(mb["imap_port"])),
        ("NOVASCOUT_OPERATOR_EMAIL", t.get("operator_email", ""))]))
    try:
        env = clean_env({"NOVASCOUT_PG_CONTAINER": sites.pg_container(cfg),
                         "NOVASCOUT_RECONCILE_DB": tenant.db_names(tid)["data"], "NOVASCOUT_ENV_FILE": envf,
                         "SCOUT_TENANT": tid, "SCOUT_SITE": site}, docker_host=sites.docker_host(site))
        if cmd:
            argv = json.loads(cmd) if cmd.lstrip().startswith("[") else cmd.split()
        else:
            if pgsuper(site) != "novascout":
                raise DeployError("reconcile_sent_mirror.py runs psql as -U novascout; site %s's superuser is %r"
                                  % (site, pgsuper(site)))
            argv = [sys.executable, RECONCILE]
        argv = argv + ["--apply"]
        p = run(argv, env=env, check=False, timeout=900)
    finally:
        try:
            os.remove(envf)
            os.rmdir(d)
        except OSError:
            pass
    tail = (p.stdout + p.stderr).strip().splitlines()[-3:]
    if p.returncode != 0:
        raise DeployError("Sent-mirror reconcile of %s on %s failed (%d): %s" % (tid, site, p.returncode,
                                                                                " | ".join(tail)))
    log("  reconcile %s on %s: %s" % (tid, site, tail[-1] if tail else "ok"))
    return "ok"


# ---------------------------------------------------------------------------------------------------------
# switch
# ---------------------------------------------------------------------------------------------------------
def switch(src, dst, by="switch", allow_stranded=False, wait_running_s=180):
    t0 = time.time()
    if src == dst:
        raise DeployError("switch needs two different sites")
    for s in (src, dst):
        if not sites.reachable(s):
            raise DeployError("site %s is not reachable -- nothing was changed" % s)
    pa, pb = Pg(src), Pg(dst)
    la, lb = control.get_lock(pa), control.get_lock(pb)
    if la is None or lb is None:
        raise DeployError("both sites need a lock row (run `scout.py up` on each) -- nothing was changed")
    if la["state"] != "active":
        raise DeployError("%s is %s, not active -- nothing to switch from (nothing was changed)" % (src, la["state"]))
    if lb["state"] == "active":
        raise DeployError("%s is already active -- refusing (nothing was changed)" % dst)
    tids = site_tenants(src, pa)
    stranded = [x for x in tids if dst not in tenant.load(x)["sites"]]
    if stranded and not allow_stranded:
        raise DeployError("tenant(s) %s may not run on %s: they would stop sending. Re-run with --allow-stranded "
                          "to accept that (nothing was changed)" % (", ".join(stranded), dst))
    moving = [x for x in tids if x not in stranded]
    epoch = max(la["epoch"], lb["epoch"]) + 1
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    outdir = os.path.join(backup_root(), src, "switch-%s-to-%s-%s" % (src, dst, stamp))
    os.makedirs(outdir, exist_ok=True)
    report = {"from": src, "to": dst, "epoch": epoch, "tenants": moving, "stranded": stranded, "steps": []}

    def step(name):
        report["steps"].append({"step": name, "at": now_utc()})
        log("[switch %s->%s] %s" % (src, dst, name))

    try:
        step("pause %s and %s" % (src, dst))
        pause_site(src, "switching to %s (epoch %d)" % (dst, epoch), by)
        pause_site(dst, "receiving from %s (epoch %d)" % (src, epoch), by)
        for tid in moving:
            n = N8n(src, tid, pg=pa)
            wait_for(lambda: n.running_executions(OFF) == 0, wait_running_s, interval=2,
                     what="running executions of %s on %s to finish" % (tid, src))

        step("dump %s" % src)
        manifest = {"site": src, "taken_at": now_utc(), "epoch": la["epoch"], "kind": "switch", "tenants": {}}
        for tid in moving:
            manifest["tenants"][tid] = dump_tenant(src, tid, outdir, pa)
        with io.open(os.path.join(outdir, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2)

        step("restore on %s" % dst)
        for tid in moving:
            if tid not in control.registered(pb):
                if sites.is_remote(dst):
                    rc = stack.remote_scout(dst, ["new-tenant", tid, "--site", dst, "--no-workflows", "--no-publish"])
                    if rc:
                        raise DeployError("provisioning %s on %s failed (%d)" % (tid, dst, rc))
                else:
                    new_tenant(dst, tid, import_workflows=False, publish=False)
            restore_tenant(dst, tid, manifest["tenants"][tid], outdir, pb)
            n = N8n(dst, tid, pg=pb)
            n.unpublish(OFF)                       # what the dump held: already off; belt and braces
            write_site_state(pb, tid, "paused")

        step("copy dashboard logins to %s" % dst)
        report["logins"] = copy_logins(pa, pb)

        step("reconcile the Sent mirror on %s" % dst)
        for tid in moving:
            report.setdefault("reconcile", {})[tid] = reconcile(dst, tid)

        step("publish on %s" % dst)
        cur = control.get_lock(pa)
        if cur["state"] != "paused":
            raise DeployError("%s's lock changed to %s during the switch" % (src, cur["state"]))
        enforce(dst, "active")
        control.set_lock(pb, "active", epoch=epoch, peer=src, by=by, note="switched from %s" % src)

        step("%s -> standby" % src)
        control.set_lock(pa, "standby", epoch=epoch, peer=dst, by=by, note="switched to %s" % dst)
        enforce(src, "standby")
    except Exception as e:  # noqa: BLE001 -- every failure leaves both paused
        report["error"] = str(e)
        log("[switch %s->%s] FAILED: %s" % (src, dst, e))
        for s, pg in ((dst, pb), (src, pa)):
            try:
                lk = control.get_lock(pg)
                if lk and lk["state"] != "paused":
                    control.set_lock(pg, "paused", by=by, note="switch %s->%s failed" % (src, dst))
                for tid in site_tenants(s, pg):
                    write_site_state(pg, tid, "paused")
                    n = N8n(s, tid, pg=pg)
                    if n.running():
                        n.unpublish(OFF)
            except Exception as e2:  # noqa: BLE001
                log("  could not confirm %s paused: %s" % (s, e2))
        with io.open(os.path.join(outdir, "switch_report.json"), "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
        raise DeployError("switch %s -> %s failed: %s\nBOTH SITES ARE PAUSED (nothing sends). Dumps and the report "
                          "are in %s. When the cause is fixed: `python deploy/scout.py resume --site <site> --yes` "
                          "for the site that should send." % (src, dst, e, outdir))
    report["seconds"] = round(time.time() - t0, 1)
    with io.open(os.path.join(outdir, "switch_report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2)
    log("[switch %s->%s] done in %.0fs: %s active, %s standby, epoch %d" % (src, dst, report["seconds"], dst, src,
                                                                         epoch))
    return report


# ---------------------------------------------------------------------------------------------------------
# resume, take-over, start-up
# ---------------------------------------------------------------------------------------------------------
def resume(site, by="resume"):
    """Make `site` active again (after a failed switch, or a start that came up standby). Refuses while the
    peer is active or unreachable -- an unreachable peer might be sending; that is take_over_pc's job."""
    peer = sites.role_peer(site)
    pg = Pg(site)
    own = control.get_lock(pg)
    peer_exists = sites.config(peer).get("exists")
    pl = lock_of(peer) if peer_exists else None
    if peer_exists and pl is None:
        raise DeployError("peer %s is unreachable: it may be sending. If it is gone for good, use take_over_pc "
                          "--force" % peer)
    if pl and pl["state"] == "active":
        raise DeployError("peer %s is active (epoch %d) -- switch instead" % (peer, pl["epoch"]))
    epoch = max(own["epoch"], pl["epoch"] if pl else 0) + 1
    if pl:
        control.set_lock(Pg(peer), pl["state"] if pl["state"] != "active" else "standby", epoch=epoch, peer=site,
                         by=by, note="peer %s resumed" % site)
        if pl["state"] == "paused":
            control.set_lock(Pg(peer), "standby", epoch=epoch, peer=site, by=by, note="peer %s resumed" % site)
            enforce(peer, "standby")
    enforce(site, "active")
    return control.set_lock(pg, "active", epoch=epoch, peer=peer, by=by, note="resumed")


def start_decision(site):
    """What a site may be when it starts (docs/tenancy.md section 6). Returns (state, why)."""
    pg = Pg(site)
    own = control.get_lock(pg)
    peer = sites.role_peer(site)
    try:
        peer_exists = bool(sites.config(peer).get("exists"))
    except (OSError, ValueError):
        peer_exists = False
    if own["state"] == "paused":
        return "paused", "the lock says paused (a switch did not finish) -- resume by hand"
    if not peer_exists:
        if site == "pc":
            return "active", "no %s exists" % peer
        return own["state"], "no peer exists"
    pl = lock_of(peer)
    if pl is None:
        if site != "pc":
            # W7: the server cannot normally reach the PC (home NAT); the PC is the side that asks at its own
            # start (docs/tenancy.md section 6). A cloud restart keeps its own lock, or every reboot (unattended
            # security upgrades included) would silently stop sending. A paused lock was handled above.
            return own["state"], "%s is not reachable from here; keeping this site's own lock (%s, epoch %d)" % (
                peer, own["state"], own["epoch"])
        return "standby", "%s is unreachable: never assume we may send" % peer
    if pl["state"] == "active" and pl["epoch"] >= own["epoch"]:
        return "standby", "%s is active (epoch %d)" % (peer, pl["epoch"])
    if pl["epoch"] > own["epoch"]:
        return "standby", "%s is at a newer epoch (%d > %d)" % (peer, pl["epoch"], own["epoch"])
    return own["state"], "lock: %s at epoch %d, %s %s" % (own["state"], own["epoch"], peer, pl["state"])


def on_start(site):
    state, why = start_decision(site)
    pg = Pg(site)
    own = control.get_lock(pg)
    if own["state"] == "active" and state != "active":
        control.set_lock(pg, "standby", by="start", note="came up standby: " + why)
    log("site %s comes up %s: %s" % (site, state, why))
    enforce(site, state)
    return state, why


def take_over_pc(force=False, source_dir=None, by="take_over_pc"):
    """The cloud is gone (plan lapsed, server lost): restore the newest backup the PC holds and make the PC
    active. Anything the cloud did after that backup is lost -- printed, and the reason for --force."""
    if not force:
        raise DeployError("take_over_pc needs --force: it restores the last backup this PC holds and discards "
                          "anything newer the cloud has. If the cloud is reachable, use switch_to_pc instead.")
    cloud = sites.role_peer("pc")
    cl = lock_of(cloud)
    if cl is not None:
        log("WARNING: %s is reachable (state %s). Pausing it first." % (cloud, cl["state"]))
        try:
            pause_site(cloud, "PC took over (take_over_pc --force)", by)
        except Exception as e:  # noqa: BLE001
            log("  could not pause %s: %s -- it may still send; stop it by hand" % (cloud, e))
    src = source_dir or latest_backup(cloud)
    with io.open(os.path.join(src, "manifest.json"), encoding="utf-8") as fh:
        manifest = json.load(fh)
    log("WARNING: restoring %s backup taken %s (epoch %s). Everything %s did after that is LOST."
        % (cloud, manifest["taken_at"], manifest.get("epoch"), cloud))
    pg = Pg("pc")
    own = control.get_lock(pg)
    control.set_lock(pg, "paused", by=by, note="take-over in progress")
    for tid in site_tenants("pc", pg):
        write_site_state(pg, tid, "paused")
        n = N8n("pc", tid, pg=pg)
        if n.running():
            n.unpublish(OFF)
    moved = []
    for tid, dumps in sorted(manifest["tenants"].items()):
        if "pc" not in tenant.load(tid)["sites"]:
            log("  %s may not run on the PC: not restored (its clients stay stopped)" % tid)
            continue
        if tid not in control.registered(pg):
            new_tenant("pc", tid, import_workflows=False, publish=False)
        restore_tenant("pc", tid, dumps, src, pg)
        N8n("pc", tid, pg=pg).unpublish(OFF)
        write_site_state(pg, tid, "paused")
        reconcile("pc", tid)
        moved.append(tid)
    ctl = (manifest.get("control") or {}).get("file")
    if ctl and os.path.isfile(os.path.join(src, ctl)):
        # the backup's dashboard logins (scout_control.dump) replace the PC's, through a scratch database
        scratch = control.CONTROL_DB + "__takeover"
        pg.drop_db(scratch)
        pg.ensure_db(scratch, control.OWNER)
        try:
            pg.restore(os.path.join(src, ctl), scratch)
            copy_logins(pg, pg, src_db=scratch)
        finally:
            pg.drop_db(scratch)
    epoch = max(own["epoch"], int(manifest.get("epoch") or 0), cl["epoch"] if cl else 0) + 1
    enforce("pc", "active")
    lk = control.set_lock(pg, "active", epoch=epoch, peer=cloud, by=by,
                          note="took over from %s backup %s" % (cloud, manifest["taken_at"]))
    if cl is not None:
        try:
            control.set_lock(Pg(cloud), "standby", epoch=epoch, peer="pc", by=by, note="PC took over")
            enforce(cloud, "standby")
        except Exception as e:  # noqa: BLE001
            log("  could not mark %s standby: %s" % (cloud, e))
    return {"restored": moved, "backup": src, "taken_at": manifest["taken_at"], "lock": lk}


def latest_backup(site):
    root = os.path.join(backup_root(), site)
    if not os.path.isdir(root):
        raise DeployError("no backups of %s under %s" % (site, root))
    cands = sorted(d for d in os.listdir(root) if os.path.isfile(os.path.join(root, d, "manifest.json")))
    if not cands:
        raise DeployError("no backup with a manifest under %s" % root)
    best = max(cands, key=lambda d: json.load(io.open(os.path.join(root, d, "manifest.json"),
                                                      encoding="utf-8"))["taken_at"])
    return os.path.join(root, best)
