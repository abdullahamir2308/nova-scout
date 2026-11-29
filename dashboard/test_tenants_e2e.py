"""End to end: the multi-tenant dashboard against a real Postgres with two dry tenants (CLOUD_PLAN W5).

    python dashboard/test_tenants_e2e.py

Starts its own throw-away Postgres -- container `w5t-pg-e2e`, the image pinned in docker-compose.yml, published
on 127.0.0.1:25432, data on tmpfs (no volume) -- and removes it at the end. It never touches the live stack.
Skipped when Docker is not available.

In that server:
  * db_drya and db_dryb, each with tenant migrations 001-033 applied (so the real `metrics` views) and seed rows
    that differ (3 leads and a reply from "Alpha Clinics Ltd" in A, 7 leads and one from "Bravo Secret Ltd" in
    B); roles t_drya_dash / t_dryb_dash, each with CONNECT on its own database only and the grants 033 gives
    nova_dashboard (W2's migrate.py does this for real; nova_dashboard loses CONNECT on both here);
  * scout_control with a stand-in site_lock (docs/tenancy.md section 6's shape; W1 owns the real one, 001-009)
    and the control migration 010 of this workstream; logins made by dashboard/manage_users.py.
Then the real server (tenants mode, PgControl) is run in-process on 127.0.0.1:25080 and driven over HTTP:
dashboard/web/test_tenants.py's IsolationVectors, unchanged, plus what only a real database can show -- the
roles' isolation, the rate limit persisted in login_attempts (it holds across a server restart), the trigger
that refuses a client session on another tenant, the standby banner from site_lock, the users CLI.
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "web"))
import auth  # noqa: E402
import manage_users as M  # noqa: E402
import pgmini  # noqa: E402
import server as S  # noqa: E402
import test_tenants as T  # noqa: E402

CONTAINER = "w5t-pg-e2e"
PG_PORT = 25432
HTTP_PORT = 25080
IMAGE = "postgres:16.15@sha256:9e2cf6287f25c3151f4c9421ccce2b17f3e60061c111a29165e0d2cdd9ff0a97"
SUPER = "novascout"
PW = {"super": secrets.token_urlsafe(24), "control": secrets.token_urlsafe(24), "auth": secrets.token_urlsafe(24),
      "drya": T.PASSWORDS["drya"], "dryb": T.PASSWORDS["dryb"]}
MIGRATIONS = os.path.join(ROOT, "postgres", "migrations")
CONTROL_010 = os.path.join(ROOT, "postgres", "control", "010_dashboard_auth.sql")

STATE = {}


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def docker(*args, input_=None, check=True):
    r = subprocess.run(["docker"] + list(args), input=input_, capture_output=True)
    if check and r.returncode != 0:
        raise RuntimeError("docker %s: %s" % (" ".join(args[:3]), (r.stderr or r.stdout).decode("utf-8", "replace")[-2000:]))
    return r


def psql(db, sql):
    return docker("exec", "-i", CONTAINER, "psql", "-v", "ON_ERROR_STOP=1", "-q", "-At", "-U", SUPER, "-d", db, "-f", "-",
                  input_=sql.encode("utf-8")).stdout.decode("utf-8").strip()


def connect(user, password, db):
    return pgmini.Connection("127.0.0.1", PG_PORT, user, password, db, timeout=10)


def tenant_sql(t, leads, company):
    rows = ",\n".join("('%s%d.dryrun.invalid', '%s', 'X', 'csv', 'scored')" % (t, i, company if i == 0 else "Lead %d" % i)
                      for i in range(leads))
    return """
INSERT INTO leads (domain, company_name, country, source, status) VALUES
%s;
INSERT INTO inbound_messages (message_id, received_at, subject, lead_id, classification, body_excerpt)
SELECT '<%s-1@dryrun.invalid>', now() - interval '1 hour', 'Re: hello', id, 'reply', 'Interested, tell me more'
  FROM leads WHERE company_name = '%s';
""" % (rows, t, company)


def dash_role_sql(t):
    return """
CREATE ROLE t_{t}_dash LOGIN PASSWORD '{pw}' NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT CONNECTION LIMIT 5;
ALTER ROLE t_{t}_dash SET default_transaction_read_only = on;
ALTER ROLE t_{t}_dash SET statement_timeout = '15s';
ALTER ROLE t_{t}_dash SET search_path = metrics;
GRANT CONNECT ON DATABASE db_{t} TO t_{t}_dash;
""".format(t=t, pw=PW[t])


def dash_grants_sql(t):
    return """
GRANT USAGE ON SCHEMA metrics TO t_{t}_dash;
GRANT SELECT ON ALL TABLES IN SCHEMA metrics TO t_{t}_dash;
GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA metrics_private TO t_{t}_dash;
""".format(t=t)


SITE_LOCK_STANDIN = """
-- Stand-in for W1's control migration (docs/tenancy.md section 6 shape), for this test only.
CREATE TABLE site_lock (site text PRIMARY KEY, state text CHECK (state IN ('active','standby','paused')),
  epoch bigint, peer text, changed_at timestamptz, changed_by text, note text);
INSERT INTO site_lock VALUES ('pc', 'active', 1, 'cloud', now(), 'w5 e2e', NULL);
"""


def setUpModule():
    if not shutil.which("docker") or docker("version", check=False).returncode != 0:
        raise unittest.SkipTest("docker not available")
    if docker("image", "inspect", IMAGE, check=False).returncode != 0:
        raise unittest.SkipTest("the pinned postgres image is not on this machine")
    docker("rm", "-f", CONTAINER, check=False)
    docker("run", "-d", "--rm", "--name", CONTAINER, "-p", "127.0.0.1:%d:5432" % PG_PORT,
           "--tmpfs", "/var/lib/postgresql/data", "-e", "POSTGRES_USER=" + SUPER, "-e", "POSTGRES_PASSWORD=" + PW["super"],
           "-e", "POSTGRES_DB=postgres", IMAGE)
    deadline = time.time() + 60
    while True:
        r = docker("exec", CONTAINER, "psql", "-U", SUPER, "-d", "postgres", "-Atc", "SELECT 1", check=False)
        if r.returncode == 0 and r.stdout.strip() == b"1":
            # the image restarts the server once after init; wait for the TCP listener as well
            try:
                connect(SUPER, PW["super"], "postgres").close()
                break
            except (pgmini.PGError, OSError):
                pass
        if time.time() > deadline:
            raise RuntimeError("sandbox postgres did not come up")
        time.sleep(0.5)
    migrations = "".join(read(os.path.join(MIGRATIONS, f)) + "\n"
                         for f in sorted(os.listdir(MIGRATIONS)) if f.endswith(".sql") and f[:3] <= "033")
    # the control database is owned by its role, as docs/tenancy.md section 7 names them (W1 creates both)
    psql("postgres", "CREATE ROLE scout_control LOGIN PASSWORD '%s';" % PW["control"])
    psql("postgres", "CREATE DATABASE db_drya; CREATE DATABASE db_dryb; CREATE DATABASE scout_control OWNER scout_control;")
    for t, n, company in (("drya", 3, T.MARKER["drya"]), ("dryb", 7, T.MARKER["dryb"])):
        psql("db_" + t, migrations)
        psql("db_" + t, tenant_sql(t, n, company))
    psql("postgres", "REVOKE CONNECT ON DATABASE db_drya, db_dryb FROM nova_dashboard;"
                     + dash_role_sql("drya") + dash_role_sql("dryb"))
    psql("db_drya", dash_grants_sql("drya"))
    psql("db_dryb", dash_grants_sql("dryb"))
    psql("scout_control", SITE_LOCK_STANDIN)
    psql("scout_control", read(CONTROL_010))
    psql("scout_control", "ALTER ROLE scout_dash_auth PASSWORD '%s';" % PW["auth"])
    STATE["ready"] = True


def tearDownModule():
    docker("rm", "-f", CONTAINER, check=False)


def control_owner():
    return M.connect("127.0.0.1", PG_PORT, password=PW["control"])


class Recorder:
    """Wraps server._connect: every (role, database) the server opens."""

    def __init__(self):
        self.seen = []
        self.lock = threading.Lock()

    def __call__(self, host, port, user, password, database):
        with self.lock:
            self.seen.append((user, database))
        return S._connect(host, port, user, password, database)


def make_app(tmp_secrets):
    env = {"SCOUT_DASHBOARD_MODE": "tenants", "SCOUT_SITE": "pc", "SCOUT_DASHBOARD_DB_HOST": "127.0.0.1",
           "SCOUT_DASHBOARD_DB_PORT": str(PG_PORT), "SCOUT_DASH_SECRETS_FILE": tmp_secrets}
    cfg = S.Config(env)
    cfg.check_secrets()
    return S.App(cfg, connect=Recorder())


class E2E(T.IsolationVectors, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import tempfile
        cls.dir = tempfile.mkdtemp(prefix="w5t-")
        cls.secrets_file = os.path.join(cls.dir, "dashboard.env")
        with open(cls.secrets_file, "w") as fh:
            fh.write("SCOUT_DASH_AUTH_PASSWORD=%s\nSCOUT_DASHBOARD_SESSION_KEY=%s\n"
                     "TENANT_DRYA_DB_DASH_PASSWORD=%s\nTENANT_DRYB_DB_DASH_PASSWORD=%s\n"
                     % (PW["auth"], secrets.token_urlsafe(32), PW["drya"], PW["dryb"]))
        cls.app = make_app(cls.secrets_file)
        cls.app.login_max_per_ip = 1000
        cls.httpd = S.make_server(cls.app, ("127.0.0.1", HTTP_PORT))
        host = "127.0.0.1:%d" % HTTP_PORT
        cls.app.cfg.allowed_hosts = {host}
        cls.client = T.Client(HTTP_PORT, host)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        conn = control_owner()
        try:
            cls.users = {"a": ("a@dryrun.invalid", M.add(conn, "a@dryrun.invalid", "drya")),
                         "b": ("b@dryrun.invalid", M.add(conn, "B@DryRun.invalid", "dryb")),
                         "op": ("op@dryrun.invalid", M.add(conn, "op@dryrun.invalid", None)),
                         "disabled": ("off@dryrun.invalid", M.add(conn, "off@dryrun.invalid", "drya")),
                         "r": ("r@dryrun.invalid", M.add(conn, "r@dryrun.invalid", "drya"))}
            M.set_disabled(conn, "off@dryrun.invalid", True)
        finally:
            conn.close()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    def leads(self, d):
        return d["funnel"]["leads"]

    # -- what only the real database shows -----------------------------------------------------------------
    def test_the_real_views_give_each_tenant_its_own_numbers(self):
        a, b = self.login("a"), self.login("b")
        da, db = json.loads(self.data(a)[1]), json.loads(self.data(b)[1])
        self.assertEqual((da["funnel"]["leads"], db["funnel"]["leads"]), (3, 7))
        self.assertEqual([r["company_name"] for r in da["latest"]], [T.MARKER["drya"]])
        self.assertEqual([r["company_name"] for r in db["latest"]], [T.MARKER["dryb"]])
        self.assertEqual(da["site"], {"site": "pc", "state": "active", "standby": False, "text": ""})
        print("\n  tenant A sees leads=%d latest=%s; tenant B sees leads=%d latest=%s"
              % (da["funnel"]["leads"], [r["company_name"] for r in da["latest"]],
                 db["funnel"]["leads"], [r["company_name"] for r in db["latest"]]))

    def test_a_clients_requests_open_only_its_tenants_role(self):
        a = self.login("a")
        self.app.connect.seen.clear()
        for path in ("/api/data", "/api/data?tenant=dryb", "/api/data?niche=cro", "/"):
            self.data(a, path, headers=[("X-Tenant", "dryb")])
        tenant_conns = {c for c in self.app.connect.seen if c[0] != "scout_dash_auth"}
        self.assertEqual(tenant_conns, {("t_drya_dash", "db_drya")})

    def test_the_dash_roles_cannot_cross(self):
        for role, other in (("drya", "dryb"), ("dryb", "drya")):
            for db in ("db_" + other, "scout_control", "postgres", "novascout"):
                with self.assertRaises(pgmini.PGError, msg=(role, db)):
                    connect("t_%s_dash" % role, PW[role], db).close()
        conn = connect("t_drya_dash", PW["drya"], "db_drya")
        try:
            for sql in ("SELECT count(*) FROM public.leads", "SELECT * FROM metrics_private.constants",
                        "BEGIN READ WRITE; INSERT INTO leads (domain, status) VALUES ('x.invalid', 'x')"):
                with self.assertRaises(pgmini.PGError, msg=sql):
                    conn.query(sql)
                conn.query("ROLLBACK")
            self.assertEqual(conn.query("SELECT sum(leads)::int AS n FROM metrics.funnel")[0]["n"], 3)
        finally:
            conn.close()

    def test_the_control_role_can_do_only_its_job(self):
        conn = connect("scout_dash_auth", PW["auth"], "scout_control")
        try:
            for sql in ("UPDATE dashboard_users SET tenant_id = 'dryb'", "UPDATE dashboard_users SET disabled = false",
                        "INSERT INTO dashboard_users (email, password_hash) VALUES ('x@y.z', 'scrypt$1$1$1$a$b')",
                        "UPDATE site_lock SET state = 'active'", "DELETE FROM site_lock", "UPDATE login_attempts SET ok = true",
                        "CREATE TABLE x (a int)", "SELECT * FROM pg_authid"):
                with self.assertRaises(pgmini.PGError, msg=sql):
                    conn.query(sql)
        finally:
            conn.close()
        with self.assertRaises(pgmini.PGError):
            connect("scout_dash_auth", PW["auth"], "db_drya").close()

    def test_the_trigger_refuses_a_client_session_on_another_tenant(self):
        a = self.login("a")
        h = auth.token_hash(self.app.cfg.secrets()["session_key"], a)
        conn = connect("scout_dash_auth", PW["auth"], "scout_control")
        try:
            with self.assertRaises(pgmini.PGError) as ctx:
                conn.query("UPDATE dashboard_sessions SET tenant_id = $2 WHERE token_hash = $1", [h, "dryb"])
            self.assertEqual(ctx.exception.sqlstate, "42501")
            self.assertEqual(conn.query("SELECT tenant_id FROM dashboard_sessions WHERE token_hash = $1", [h]),
                             [{"tenant_id": "drya"}])
            self.assertFalse(self.app.store.set_session_tenant(h, "dryb"))     # the selector's own statement
        finally:
            conn.close()
        self.assertEqual(json.loads(self.data(a)[1])["funnel"]["leads"], 3)

    def test_only_hashes_are_stored(self):
        a = self.login("a")
        dump = psql("scout_control", "SELECT string_agg(token_hash || password_hash, ',') FROM dashboard_sessions s "
                                     "JOIN dashboard_users u ON u.id = s.user_id")
        self.assertNotIn(a, dump)
        self.assertNotIn(self.users["a"][1], dump)
        self.assertRegex(psql("scout_control", "SELECT password_hash FROM dashboard_users WHERE email = 'a@dryrun.invalid'"),
                         r"^scrypt\$16384\$8\$5\$")

    def test_rate_limit_is_persisted(self):
        email, pw = self.users["r"]
        self.app.login_max_per_account = 3
        try:
            for _ in range(3):
                self.assertEqual(self.client.call("/login", "POST", body={"email": email, "password": "wrong"})[1]["Location"],
                                 "/login?e=bad")
            self.assertEqual(self.client.call("/login", "POST", body={"email": email, "password": pw})[1]["Location"],
                             "/login?e=wait")
            self.assertEqual(psql("scout_control", "SELECT count(*) FILTER (WHERE NOT ok) || '/' || count(*) "
                                                   "FROM login_attempts WHERE email = 'r@dryrun.invalid'"), "3/3")
            # a fresh server process (no memory of its own) still refuses: the count is in the database
            fresh = make_app(self.secrets_file)
            fresh.login_max_per_account = 3
            self.assertEqual(fresh.login("127.0.0.1", email, pw), ("wait", None))
            fresh.login_max_per_account = 4                                    # the window still counts 3
            self.assertEqual(fresh.login("127.0.0.1", email, pw)[0], "ok")
        finally:
            self.app.login_max_per_account = S.LOGIN_MAX_PER_ACCOUNT

    def test_the_standby_banner_follows_site_lock(self):
        a = self.login("a")
        try:
            for state in ("standby", "paused"):
                psql("scout_control", "UPDATE site_lock SET state = '%s' WHERE site = 'pc'" % state)
                site = json.loads(self.data(a)[1])["site"]
                self.assertEqual((site["state"], site["standby"], site["text"]), (state, True, S.STANDBY_TEXT))
            psql("scout_control", "DELETE FROM site_lock")
            self.assertEqual(json.loads(self.data(a)[1])["site"]["state"], "unknown")
        finally:
            psql("scout_control", "DELETE FROM site_lock; INSERT INTO site_lock VALUES ('pc', 'active', 1, 'cloud', "
                                  "now(), 'w5 e2e', NULL)")
        self.assertFalse(json.loads(self.data(a)[1])["site"]["standby"])

    def test_users_cli(self):
        conn = control_owner()
        try:
            pw1 = M.add(conn, "cli@dryrun.invalid", "dryb")
            with self.assertRaises(M.UsageError):
                M.add(conn, "CLI@dryrun.invalid", "dryb")
            with self.assertRaises(ValueError):
                M.add(conn, "x@dryrun.invalid", "admin")
            self.users["cli"] = ("cli@dryrun.invalid", pw1)
            t1 = self.login("cli")
            pw2 = M.reset(conn, "cli@dryrun.invalid")
            self.assertNotEqual(pw1, pw2)
            self.assertEqual(self.client.call("/api/data", cookie=self.cookie(t1))[0], 401)     # sessions ended
            code, h, _ = self.client.call("/login", "POST", body={"email": "cli@dryrun.invalid", "password": pw1})
            self.assertEqual(h["Location"], "/login?e=bad")
            self.users["cli"] = ("cli@dryrun.invalid", pw2)
            t2 = self.login("cli")
            M.set_disabled(conn, "cli@dryrun.invalid", True)
            self.assertEqual(self.client.call("/api/data", cookie=self.cookie(t2))[0], 401)
            M.set_disabled(conn, "cli@dryrun.invalid", False)
            self.assertEqual(json.loads(self.data(self.login("cli"))[1])["me"]["tenant"], "dryb")
        finally:
            conn.close()
        env = dict(os.environ, SCOUT_CONTROL_DB_PASSWORD=PW["control"])
        r = subprocess.run([sys.executable, os.path.join(HERE, "manage_users.py"), "--port", str(PG_PORT), "list"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("op@dryrun.invalid", r.stdout)
        self.assertIn("(operator)", r.stdout)
        self.assertRegex(r.stdout, r"off@dryrun\.invalid\s+drya\s+DISABLED")
        r = subprocess.run([sys.executable, os.path.join(HERE, "manage_users.py"), "--port", str(PG_PORT), "add",
                            "new@dryrun.invalid", "--tenant", "drya"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        line = [ln for ln in r.stdout.splitlines() if ln.startswith("one-time password")][0]
        self.users["new"] = ("new@dryrun.invalid", line.rsplit(" ", 1)[1])
        self.assertEqual(json.loads(self.data(self.login("new"))[1])["funnel"]["leads"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
