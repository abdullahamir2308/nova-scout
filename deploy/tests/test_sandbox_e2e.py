"""End-to-end proof of deploy/ on a Docker sandbox of its own (deploy/tests/sandbox.py: prefix w1t, ports
127.0.0.1:21000-21999, a dry tenant, stub workflows, the SMTP sink). Nothing here can reach the live stack, a
real mailbox or a real server, and everything it creates is removed at the end.

    python deploy/tests/test_sandbox_e2e.py          (or: python run_tests.py -k deploy)
    SCOUT_DEPLOY_E2E=0 skips it; KEEP=1 leaves the sandbox up for a look.

What it proves, in order:
  1. new-tenant on site pc (w1t-a): base + dry tenant stack from the generator; the published set is exactly
     tenant.workflows.published and a published Schedule Trigger really fires (mode=trigger); 1c the dashboard
     (W5's tenants mode, its one secrets file) signs a client login in over HTTP and serves its tenant;
  2. new-tenant is idempotent: a further run changes nothing (no container, role password, workflow version,
     credential, state file or secret differs);
  3. backup + restore: daily dump of the active site, restored into fresh databases, every table's count equal;
  4. monitoring: a stopped tenant container -> one alert in the SMTP sink, nothing more while it lasts, one
     all-clear when it is back; mail went to 127.0.0.1 only;
  5. cloud-up rehearsal against sim (w1t-b): no SSH executed, sim up STANDBY with the PC's backup restored;
  6. switch_to_cloud (pc -> sim), a failed switch (sim -> pc, reconcile fails: both paused), resume,
     switch_to_pc (sim -> pc), take_over_pc --force -- with a watcher sampling both sites throughout:
     never both active (lock), never sending workflows published on both; every transition is printed with
     its UTC time, and both sites' site_lock_history are replayed in time order (never both active); the old
     site's dashboard shows the standby banner and the login followed the data to the new one;
  7. remove-tenant removes the dry tenant and refuses a non-dry id.
"""
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sandbox  # noqa: E402  (blanks every credential variable before anything else is imported)

PASSED = []


def ok(msg):
    PASSED.append(msg)
    print("PASS " + msg, flush=True)


def docker_ok():
    try:
        return subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True,
                              timeout=20).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def http_call(port, path, method="GET", form=None, cookie=None):
    """One request to a sandbox dashboard, as a browser on 127.0.0.1 would send it (Host, and for a POST the
    page's own Origin). -> (status, {lower-case header: value}, body text)."""
    import http.client
    from urllib.parse import urlencode
    host = "127.0.0.1:%d" % port
    hdr = {"Host": host}
    body = None
    if method == "POST":
        body = urlencode(form or {})
        hdr.update({"Origin": "http://" + host, "Content-Type": "application/x-www-form-urlencoded"})
    if cookie:
        hdr["Cookie"] = cookie
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        c.request(method, path, body=body, headers=hdr)
        r = c.getresponse()
        out = (r.status, {k.lower(): v for k, v in r.getheaders()}, r.read().decode("utf-8", "replace"))
        c.close()
        return out
    except OSError as e:
        return (0, {}, str(e))


def main():
    if os.environ.get("SCOUT_DEPLOY_E2E") == "0":
        print("SKIPPED (SCOUT_DEPLOY_E2E=0)")
        return 0
    if not docker_ok():
        print("SKIPPED: Docker is not running")
        return 0
    sandbox.teardown()
    root = sandbox.setup()
    os.environ["SCOUT_DEPLOY_QUIET"] = os.environ.get("VERBOSE_DEPLOY", "") and "" or "1"
    from scoutdeploy import backup, common, control, monitor, sites, switch, tenantops, cloudup
    common.VERBOSE = bool(os.environ.get("VERBOSE_DEPLOY"))
    from scoutdeploy.n8n import N8n
    from scoutdeploy.pg import Pg
    T = sandbox.DRY
    wd = sandbox.stub_workflows(root)
    os.environ["SCOUT_WORKFLOWS_DIR"] = wd
    try:
        # ---------------------------------------------------------------- 1. new tenant on pc
        t0 = time.time()
        tenantops.new_tenant("pc", T, workflows_dir=wd)
        pa = Pg("pc")
        sandbox.settings_table(pa)
        tenantops.new_tenant("pc", T, workflows_dir=wd)          # writes site_state into the new table
        lk = control.get_lock(pa)
        assert lk["state"] == "active" and lk["epoch"] == 0, lk
        na = N8n("pc", T, pg=pa)
        assert na.published() == sorted(sandbox.DRY_PUBLISHED), na.published()
        assert tenantops.read_site_state(pa, T) == "active"
        names = [ln for ln in subprocess.run(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
                                             capture_output=True, text=True).stdout.splitlines() if ln.startswith("w1ta")]
        for ln in names:
            n, _, p = ln.partition("\t")
            for part in [x.strip() for x in p.split(",") if "->" in x]:
                assert part.startswith("127.0.0.1:21"), (n, part)
            if "imap-health" in n or "smtp-send" in n:
                assert "->" not in p, ln
        ok("1a new-tenant %s on pc in %.0fs: lock active, published = tenant.workflows.published (%d), "
           "every published port 127.0.0.1:21xxx, sidecars none (%d containers)"
           % (T, time.time() - t0, len(sandbox.DRY_PUBLISHED), len(names)))

        def trigger_runs(pg, since=None, wf="send0001"):
            sql = "SELECT count(*) FROM execution_entity WHERE \"workflowId\" = '%s' AND mode = 'trigger'" % wf
            if since:
                sql += " AND \"startedAt\" > '%s'" % since
            return int(pg.scalar(sql + ";", db="n8n_" + T))
        common.wait_for(lambda: trigger_runs(pa) > 0, 150, interval=5, what="a send0001 trigger execution")
        ok("1b published Schedule Trigger fired: %d mode=trigger execution(s) of send0001" % trigger_runs(pa))

        # ---------------------------------------------------------------- 1c. the dashboard signs in (HTTP)
        dash_port = sandbox.PORTS["pc"]["dashboard"]
        from scoutdeploy.generate import base_secrets
        sys.path.insert(0, os.path.join(sandbox.REPO, "dashboard"))
        import manage_users as M
        conn = M.connect("127.0.0.1", sandbox.PORTS["pc"]["postgres"],
                         password=base_secrets("pc")["SCOUT_CONTROL_DB_PASSWORD"])
        try:
            dash_pw = M.add(conn, "client@dryrun.invalid", T)
        finally:
            conn.close()
        common.wait_for(lambda: http_call(dash_port, "/healthz")[0] == 200, 90, what="the dashboard's /healthz")
        code, hdr, _ = http_call(dash_port, "/login", "POST", {"email": "client@dryrun.invalid", "password": "wrong"})
        assert (code, hdr.get("location")) == (303, "/login?e=bad"), (code, hdr)
        code, hdr, _ = http_call(dash_port, "/login", "POST", {"email": "client@dryrun.invalid", "password": dash_pw})
        cookie = (hdr.get("set-cookie") or "").split(";")[0]
        assert code == 303 and hdr.get("location") == "/" and cookie.startswith("scout_session="), (code, hdr)
        code, _, body = http_call(dash_port, "/api/data", cookie=cookie)
        site_a = json.loads(body)["site"]
        assert code == 200 and site_a == {"site": "pc", "state": "active", "standby": False, "text": ""}, \
            (code, body[:300])
        assert http_call(dash_port, "/api/data")[0] == 401
        ok("1c dashboard (tenants mode, secrets file) on 127.0.0.1:%d: wrong password -> /login?e=bad; right one -> "
           "303 / + %s; /api/data as tenant %s -> %d, site %r; no cookie -> 401"
           % (dash_port, cookie.split("=")[0], T, code, site_a))

        # ---------------------------------------------------------------- 2. idempotency
        def snapshot():
            st = common.state_dir("pc")
            files = {}
            for dp, _, fs in os.walk(st):
                for f in sorted(fs):
                    if f != "monitor.json":
                        p = os.path.join(dp, f)
                        files[os.path.relpath(p, st)] = (hashlib.sha256(open(p, "rb").read()).hexdigest(),
                                                         os.path.getmtime(p))
            sec = os.path.join(os.environ["SCOUT_TENANTS_DIR"], T, "secrets.env")
            return {
                "containers": subprocess.run(["docker", "ps", "-a", "--filter", "name=^w1ta", "--format",
                                              "{{.Names}} {{.ID}} {{.CreatedAt}}"], capture_output=True,
                                             text=True).stdout.split("\n"),
                "roles": pa.rows("SELECT rolname, rolpassword FROM pg_authid WHERE rolname LIKE 't\\_%' OR rolname "
                                 "LIKE 'scout\\_%' ORDER BY 1;"),
                "dbs": pa.rows("SELECT datname, datacl::text FROM pg_database ORDER BY 1;"),
                "workflows": pa.rows("SELECT id, \"versionId\", active, coalesce(\"activeVersionId\",''), "
                                     "\"updatedAt\" FROM workflow_entity ORDER BY id;", db="n8n_" + T),
                "credentials": pa.rows("SELECT id, \"updatedAt\" FROM credentials_entity ORDER BY id;", db="n8n_" + T),
                "settings": pa.rows("SELECT key, value, updated_at FROM settings ORDER BY key;", db="db_" + T),
                "registry": pa.rows("SELECT * FROM tenants;", db="scout_control"),
                "lock": pa.rows("SELECT * FROM site_lock;", db="scout_control"),
                "files": files, "secrets": hashlib.sha256(open(sec, "rb").read()).hexdigest(),
            }
        before = snapshot()
        changes = tenantops.new_tenant("pc", T, workflows_dir=wd)
        after = snapshot()
        assert changes == [], changes
        diff = [k for k in before if before[k] != after[k]]
        assert not diff, ("idempotency", diff, [(before[k], after[k]) for k in diff])
        ok("2 new-tenant re-run: 0 changes; containers, %d roles, databases+ACLs, %d workflow versions, %d "
           "credentials, settings, registry, lock, %d state files and secrets.env byte-identical"
           % (len(before["roles"]), len(before["workflows"]), len(before["credentials"]), len(before["files"])))

        # ---------------------------------------------------------------- 3. backup + restore
        pa.psql("CREATE TABLE IF NOT EXISTS w1t_marker (id serial PRIMARY KEY, note text); ALTER TABLE w1t_marker "
                "OWNER TO t_%s_owner; INSERT INTO w1t_marker (note) SELECT 'row ' || g FROM generate_series(1, 37) g;"
                % T, db="db_" + T)
        bdir = backup.backup("pc")
        man = json.load(open(os.path.join(bdir, "manifest.json")))
        verified = backup.verify_restore("pc", bdir)
        counts = man["tenants"][T]["db_" + T]["counts"]
        assert counts["public.w1t_marker"] == 37, counts
        assert not [d for d in pa.rows("SELECT datname FROM pg_database;") if d[0].endswith("__verify")]
        assert not bdir.startswith(sandbox.REPO)
        ok("3 backup of pc -> %s (%d dumps + control); restored into fresh DBs, row counts equal in %s "
           "(w1t_marker 37 rows; n8n_%s %d tables)" % (os.path.basename(bdir), len(man["tenants"][T]),
                                                       ", ".join("%s: %d tables" % kv for kv in verified.items()), T,
                                                       len(man["tenants"][T]["n8n_" + T]["counts"])))

        # ---------------------------------------------------------------- 4. monitoring into the sink
        from scoutdeploy.generate import base_secrets_path
        sink_port = sandbox.PORTS["pc"]["sink"]
        with open(base_secrets_path("pc"), "a", encoding="utf-8") as fh:
            fh.write("SCOUT_ALERT_TO=operator@dryrun.invalid\nSCOUT_ALERT_FROM=scout-monitor@dryrun.invalid\n"
                     "SCOUT_ALERT_SMTP_HOST=127.0.0.1\nSCOUT_ALERT_SMTP_PORT=%d\nSCOUT_ALERT_TLS=none\n" % sink_port)
        sink_c = "w1ta-base-smtp-sink-1"

        def sink_log():
            p = subprocess.run(["docker", "exec", sink_c, "cat", "/sink/log.jsonl"], capture_output=True, text=True,
                               env=dict(os.environ, MSYS_NO_PATHCONV="1"))
            return [json.loads(x) for x in p.stdout.splitlines() if x.strip()]
        n0 = len(sink_log())
        ign = []       # every base and tenant container is watched, the dashboard included
        # The host's own disk/memory are not under test here (the PC's D: was 88% full on 2026-12-25 and the
        # monitor rightly alerted on it); only the containers are. Thresholds the host can never trip:
        host_ok = {"disk_pct": 101, "mem_avail_pct": -1}
        r = monitor.run_once("pc", confirm_after=1, ignore=ign, cfg_over=host_ok)
        assert r["checked"] and not r["problems"] and r["alert"] is None, r
        victim = "w1ta-t-%s-imap-health-1" % T
        subprocess.run(["docker", "stop", victim], capture_output=True)
        r1 = monitor.run_once("pc", confirm_after=1, ignore=ign, cfg_over=host_ok)
        r2 = monitor.run_once("pc", confirm_after=1, ignore=ign, cfg_over=host_ok)
        subprocess.run(["docker", "start", victim], capture_output=True)
        common.wait_for(lambda: monitor.container_problem("pc", victim) is None, 60, what="imap-health back")
        r3 = monitor.run_once("pc", confirm_after=1, ignore=ign, cfg_over=host_ok)
        r4 = monitor.run_once("pc", confirm_after=1, ignore=ign, cfg_over=host_ok)
        assert r1["alert"] == "problem" and r1["sent"], r1
        assert r2["alert"] is None, r2
        assert r3["alert"] == "recovered" and r3["sent"], r3
        assert r4["alert"] is None, r4
        mails = sink_log()[n0:]
        assert len(mails) == 2, mails
        assert all([r.strip("<>") for r in m["rcpt_to"]] == ["operator@dryrun.invalid"] for m in mails), mails
        subj = []
        for m in mails:
            raw = subprocess.run(["docker", "exec", sink_c, "cat", m["file"]], capture_output=True, text=True,
                                 env=dict(os.environ, MSYS_NO_PATHCONV="1")).stdout
            import email
            from email import policy
            subj.append("Subject: " + str(email.message_from_string(raw, policy=policy.default)["Subject"]))
        assert "imap-health of tenant drytest is exited" in subj[0], subj
        assert subj[1].endswith("OK again"), subj
        ok("4 monitor: healthy -> stop %s -> 1 alert, a 2nd check sends none, restart -> 1 all-clear; the sink "
           "(127.0.0.1:%d) holds exactly 2 messages to operator@dryrun.invalid: %r / %r"
           % (victim, sink_port, subj[0][:110], subj[1]))

        # ---------------------------------------------------------------- 5. cloud-up rehearsal on sim
        t0 = time.time()
        res = cloudup.cloud_up(site="sim", dry_run=True)
        assert res["executed"] == [] and len(res["printed"]) >= 8, res
        pb = Pg("sim")
        lb = control.get_lock(pb)
        nb = N8n("sim", T, pg=pb)
        assert lb["state"] == "standby", lb
        assert nb.published() == ["imaphealth0001"], nb.published()
        assert pb.scalar("SELECT count(*) FROM w1t_marker;", db="db_" + T) == "37"
        assert sites.config("sim")["exists"] is True
        ok("5 cloud-up --site sim --dry-run in %.0fs: %d remote steps printed, 0 executed (no SSH); sim up "
           "standby, published only imaphealth0001, the PC's backup restored (w1t_marker 37 rows)"
           % (time.time() - t0, len(res["printed"])))

        # ---------------------------------------------------------------- 6. switching, watched
        samples, stop = [], threading.Event()
        sending = "','".join(sandbox.DRY_PUBLISHED[:-1])

        def sample(pg):
            try:
                st = pg.scalar("SELECT state FROM site_lock;", db="scout_control")
            except Exception:  # noqa: BLE001
                st = "?"
            try:
                act = int(pg.scalar("SELECT count(*) FROM workflow_entity WHERE active AND id IN ('%s');" % sending,
                                    db="n8n_" + T) or 0)
            except Exception:  # noqa: BLE001
                act = -1
            return st, act

        def watch():
            while not stop.is_set():
                a, b = sample(Pg("pc")), sample(Pg("sim"))
                samples.append((time.time(), a, b))
                time.sleep(0.2)
        th = threading.Thread(target=watch, daemon=True)
        th.start()
        rlog = os.path.join(root, "reconcile.jsonl")
        os.environ.update(SCOUT_RECONCILE_CMD=json.dumps([sys.executable, os.path.join(HERE, "reconcile_stub.py")]),
                          W1T_RECONCILE_LOG=rlog, W1T_RECONCILE_EXIT="0")

        pa.psql("INSERT INTO w1t_marker (note) VALUES ('written on pc before switch_to_cloud');", db="db_" + T)
        r = switch.switch("pc", "sim")
        t_switch = pa.scalar("SELECT now();")
        la, lb = control.get_lock(pa), control.get_lock(pb)
        assert (la["state"], lb["state"], la["epoch"], lb["epoch"]) == ("standby", "active", 1, 1), (la, lb)
        assert nb.published() == sorted(sandbox.DRY_PUBLISHED) and na.published() == ["imaphealth0001"]
        assert tenantops.read_site_state(pb, T) == "active" and tenantops.read_site_state(pa, T) == "standby"
        assert pb.scalar("SELECT count(*) FROM w1t_marker;", db="db_" + T) == "38"
        call = json.loads(open(rlog).read().splitlines()[-1])
        assert call["env"]["NOVASCOUT_PG_CONTAINER"] == "w1tb-base-postgres-1" and \
            call["env"]["NOVASCOUT_RECONCILE_DB"] == "db_" + T and call["argv"] == ["--apply"], call
        assert call.get("env_file_password_empty") is True, call
        code, _, body = http_call(dash_port, "/api/data", cookie=cookie)
        site_a = json.loads(body)["site"]
        assert site_a["state"] == "standby" and site_a["standby"] is True and "standby" in site_a["text"], site_a
        sim_port = sandbox.PORTS["sim"]["dashboard"]
        code, hdr, _ = http_call(sim_port, "/login", "POST", {"email": "client@dryrun.invalid", "password": dash_pw})
        cookie_b = (hdr.get("set-cookie") or "").split(";")[0]
        assert code == 303 and hdr.get("location") == "/" and cookie_b.startswith("scout_session="), (code, hdr)
        code, _, body = http_call(sim_port, "/api/data", cookie=cookie_b)
        site_b = json.loads(body)["site"]
        assert code == 200 and site_b["state"] == "active" and site_b["standby"] is False, (code, body[:300])
        ok("6a' dashboards after the switch: pc (same session) says %r; the login followed the data to sim "
           "(127.0.0.1:%d): signed in, /api/data %d, site %s %s" % (site_a["text"], sim_port, code, site_b["site"],
                                                                     site_b["state"]))
        ok("6a switch_to_cloud pc -> sim in %ss: sim active / pc standby at epoch 1, sim publishes all %d, pc only "
           "imaphealth0001, site_state active/standby, the row written on pc just before is on sim (38), reconcile "
           "called with NOVASCOUT_PG_CONTAINER=w1tb-base-postgres-1 NOVASCOUT_RECONCILE_DB=db_%s --apply"
           % (r["seconds"], len(sandbox.DRY_PUBLISHED), T))

        bsim = backup.backup("sim")
        assert backup.backup("pc") is None     # standby: nothing to back up
        ok("6b daily backup runs on the active site only: sim -> %s, pc (standby) skipped"
           % os.path.basename(bsim))
        common.wait_for(lambda: trigger_runs(pb, since=t_switch) > 0, 150, interval=5,
                        what="a send0001 trigger run on sim after the switch")
        runs_b, runs_a = trigger_runs(pb, since=t_switch), trigger_runs(pa, since=t_switch)
        assert runs_a == 0, runs_a
        ok("6b' the triggers followed the lock: since switch_to_cloud send0001 ran %d time(s) on sim (mode=trigger) "
           "and 0 times on pc" % runs_b)

        os.environ["W1T_RECONCILE_EXIT"] = "1"
        try:
            switch.switch("sim", "pc")
            raise AssertionError("a failing reconcile must fail the switch")
        except common.DeployError as e:
            assert "BOTH SITES ARE PAUSED" in str(e), e
        la, lb = control.get_lock(pa), control.get_lock(pb)
        assert la["state"] == "paused" and lb["state"] == "paused", (la, lb)
        assert not [w for w in na.published() + nb.published() if w in switch.OFF], (na.published(), nb.published())
        assert tenantops.read_site_state(pa, T) == "standby" and tenantops.read_site_state(pb, T) == "standby"
        ok("6c switch sim -> pc with a failing reconcile: refused, BOTH paused, no sending/pipeline workflow "
           "published on either, site_state standby on both")

        os.environ["W1T_RECONCILE_EXIT"] = "0"
        switch.resume("sim")
        lb = control.get_lock(pb)
        assert lb["state"] == "active" and control.get_lock(pa)["state"] == "standby", lb
        ok("6d resume sim: sim active (epoch %d), pc standby" % lb["epoch"])

        pb.psql("INSERT INTO w1t_marker (note) VALUES ('written on sim before switch_to_pc');", db="db_" + T)
        r = switch.switch("sim", "pc")
        la, lb = control.get_lock(pa), control.get_lock(pb)
        assert la["state"] == "active" and lb["state"] == "standby" and la["epoch"] == lb["epoch"], (la, lb)
        assert na.published() == sorted(sandbox.DRY_PUBLISHED) and nb.published() == ["imaphealth0001"]
        assert pa.scalar("SELECT count(*) FROM w1t_marker;", db="db_" + T) == "39"
        ok("6e switch_to_pc sim -> pc in %ss: pc active / sim standby at epoch %d, data followed (39 rows)"
           % (r["seconds"], la["epoch"]))

        try:
            switch.take_over_pc(force=False)
            raise AssertionError("take_over_pc without --force must refuse")
        except common.DeployError:
            pass
        r = switch.take_over_pc(force=True, source_dir=bsim)
        la, lb = control.get_lock(pa), control.get_lock(pb)
        assert la["state"] == "active" and lb["state"] == "standby" and la["epoch"] >= lb["epoch"], (la, lb)
        assert pa.scalar("SELECT count(*) FROM w1t_marker;", db="db_" + T) == "38"   # the backup's, newer lost
        assert na.published() == sorted(sandbox.DRY_PUBLISHED) and nb.published() == ["imaphealth0001"]
        ok("6f take_over_pc: refused without --force; with it, sim's backup (taken %s) restored on pc, pc active "
           "epoch %d, sim standby, the row written after that backup is gone (38) as warned"
           % (r["taken_at"], la["epoch"]))

        stop.set()
        th.join(5)
        both_lock = [s for s in samples if s[1][0] == "active" and s[2][0] == "active"]
        both_send = [s for s in samples if s[1][1] > 0 and s[2][1] > 0]
        assert len(samples) > 50, len(samples)
        assert not both_lock and not both_send, (both_lock[:3], both_send[:3])
        hist = control.history(pa) + control.history(pb)
        states_seen = sorted(set((s[1][0], s[2][0]) for s in samples))
        # Every state transition the watcher saw, with its time; then the audit trail (site_lock_history, written
        # by a trigger inside the same transaction as each change) replayed in time order: never both active.
        prev = None
        print("     watcher transitions (UTC, pc lock/sending-published, sim lock/sending-published):")
        for ts, a, b in samples:
            if (a, b) != prev:
                print("       %s.%03d  pc %-7s %d   sim %-7s %d" % (time.strftime("%H:%M:%S", time.gmtime(ts)),
                                                                  int(ts * 1000) % 1000, a[0], a[1], b[0], b[1]))
                prev = (a, b)
        rows = pa.rows("SELECT site, state, epoch, to_char(logged_at, 'HH24:MI:SS.MS'), extract(epoch FROM "
                       "logged_at)::text, coalesce(changed_by, '') FROM site_lock_history ORDER BY id;",
                       db="scout_control") +             pb.rows("SELECT site, state, epoch, to_char(logged_at, 'HH24:MI:SS.MS'), extract(epoch FROM "
                    "logged_at)::text, coalesce(changed_by, '') FROM site_lock_history ORDER BY id;",
                    db="scout_control")
        rows = sorted(set(tuple(r) for r in rows), key=lambda r: float(r[4]))
        cur = {}
        print("     site_lock_history (logged_at UTC), both sites, in time order:")
        for site_, st, ep, hhmmss, _, by in rows:
            cur[site_] = st
            both = cur.get("pc") == "active" and cur.get("sim") == "active"
            print("       %s  %-3s -> %-7s epoch %s  (%s)%s" % (hhmmss, site_, st, ep, by, "  BOTH ACTIVE" if both else ""))
            assert not both, ("both active in the lock history", site_, st, hhmmss)
        ok("6g watcher: %d samples over the switches, 0 with both locks active, 0 with sending workflows "
           "published on both; (pc, sim) states seen: %s; %d lock-history rows"
           % (len(samples), states_seen, len(hist)))

        # ---------------------------------------------------------------- 7. remove
        try:
            tenantops.remove_tenant("sim", "acmeco")
            raise AssertionError("remove-tenant must refuse a non-dry id")
        except common.DeployError:
            pass
        tenantops.remove_tenant("sim", T, keep_files=True)
        dbs_left = [d[0] for d in pb.rows("SELECT datname FROM pg_database;")]
        assert not [d for d in dbs_left if T in d], dbs_left      # the restores' __prev copies included
        assert pb.scalar("SELECT count(*) FROM pg_roles WHERE rolname LIKE 't\\_%s\\_%%';" % T) == "0"
        left = subprocess.run(["docker", "ps", "-a", "--filter", "name=w1tb-t-", "--format", "{{.Names}}"],
                              capture_output=True, text=True).stdout.split()
        assert left == [], left
        ok("7 remove-tenant: refused 'acmeco' (not dry); removed %s from sim: containers, volumes, network, "
           "databases (with the restores' __prev copies), roles, registry row" % T)
    except Exception:
        traceback.print_exc()
        print("\nFAILED after %d passing step(s)" % len(PASSED))
        return 1
    finally:
        if os.environ.get("KEEP") != "1":
            sandbox.teardown(root)
            rest = [x for x in subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True,
                                              text=True).stdout.split() if x.startswith("w1t")]
            vols = [x for x in subprocess.run(["docker", "volume", "ls", "--format", "{{.Name}}"],
                                              capture_output=True, text=True).stdout.split() if x.startswith("w1t")]
            print("teardown: %d w1t container(s), %d w1t volume(s) left" % (len(rest), len(vols)))
    print("\n%d/%d e2e checks passed" % (len(PASSED), len(PASSED)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
