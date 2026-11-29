"""postgres/migrate.py, migrations 034/035 and the per-tenant settings sync, on a throwaway Postgres.

    python postgres/test_tenancy_migrate.py

Starts its OWN container w2t-pgtest-<pid> (the image pinned in docker-compose.yml, no published port), and
removes it at the end. Nothing here writes to the live stack; the one live read is a `pg_dump --schema-only` of
`novascout` (read-only, the same thing the *_sql.py suites do), skipped when the live container is not running.

  1. two fresh tenant databases from 001..035, as their owners; a re-run applies nothing
  2. no non-superuser role can CONNECT to two tenant databases; nova_dashboard to none; and by real password
     login: t_drya_dash reads db_drya's metrics, cannot connect to db_dryb, cannot read a table or write
  3. migration 034's shape CHECKs
  4. the sync writes the tenant's keys (never site_state), re-signs the niches, refuses another tenant's DB
  5. the live schema restored as db_amitrix: --baseline --adopt, then 034/035 run; nova_dashboard loses
     db_amitrix, t_amitrix_dash replaces it
  6. the same schema as `novascout` (amitrix before cutover, --legacy-superuser): nova_dashboard keeps working
  7. refusals: --baseline on an empty or already-migrated database, 035 without its psql variables, a
     container of the live stack
"""
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
from tenants import tenant as T  # noqa: E402

CONTAINER = "w2t-pgtest-%d" % os.getpid()
LIVE = "nova-scout-postgres-1"
SU = "novascout"


def image():
    with io.open(os.path.join(REPO, "docker-compose.yml"), encoding="utf-8") as fh:
        m = re.search(r"^\s+image:\s*(postgres:[^\s]+@sha256:[0-9a-f]{64})\s*$", fh.read(), re.M)
    assert m, "no pinned postgres image in docker-compose.yml"
    return m.group(1)


def sh(cmd, inp=None, env=None):
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=env)


def psql(db, sql, user=SU):
    return sh(["docker", "exec", "-i", CONTAINER, "psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-U", user,
               "-d", db], sql)


def val(db, sql):
    p = psql(db, sql)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def login(user, password, db, sql):
    """A real password login over TCP inside the container (pg_hba: scram-sha-256 for host connections)."""
    return sh(["docker", "exec", "-i", "-e", "PGPASSWORD=" + password, CONTAINER, "psql", "-X", "-At",
               "-v", "ON_ERROR_STOP=1", "host=127.0.0.1 port=5432 user=%s dbname=%s" % (user, db), "-c", sql])


class Sandbox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("docker") is None or sh(["docker", "info"]).returncode != 0:
            raise unittest.SkipTest("docker is not available")
        cls.tmp = tempfile.mkdtemp(prefix="w2-tenancy-migrate-")
        cls.tenants = os.path.join(cls.tmp, "tenants")
        os.makedirs(cls.tenants)
        cls.pw = {}
        for tid in ("drya", "dryb"):
            d = os.path.join(cls.tenants, tid)
            os.makedirs(d)
            with io.open(os.path.join(REPO, "tenants", "amitrix", "tenant.json"), encoding="utf-8") as fh:
                j = json.load(fh)
            j.update({"id": tid, "kind": "client", "display_name": "Dry %s Ltd" % tid[-1].upper(),
                      "slot": 7 if tid == "drya" else 8, "sites": ["pc", "sim", "cloud"]})
            j["sender"] = {"name": "Dana Tester", "title": "Head of Testing, Dry %s Ltd" % tid[-1].upper()}
            j["mailbox"] = {"address": "dana@%s.example" % tid, "zoho_region": "eu"}
            j["opt_out"] = {"enabled": True}
            j["sending"] = {"daily_cap": 20, "warmup_start": None}
            with io.open(os.path.join(d, "tenant.json"), "w", encoding="utf-8") as fh:
                json.dump(j, fh)
            owner, dash = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            cls.pw[tid] = {"owner": owner, "dash": dash}
            with io.open(os.path.join(d, "secrets.env"), "w", encoding="utf-8") as fh:
                fh.write("TENANT_%s_DB_OWNER_PASSWORD=%s\nTENANT_%s_DB_DASH_PASSWORD=%s\n"
                         "TENANT_%s_OPERATOR_EMAIL=ops-%s@dryrun.invalid\n"
                         % (tid.upper(), owner, tid.upper(), dash, tid.upper(), tid))
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith("SCOUT_")}
        cls.env.update({"SCOUT_PG_CONTAINER": CONTAINER, "SCOUT_TENANTS_DIR": cls.tenants,
                        "PYTHONIOENCODING": "utf-8"})
        p = sh(["docker", "run", "-d", "--rm", "--name", CONTAINER, "-e", "POSTGRES_USER=" + SU,
                "-e", "POSTGRES_PASSWORD=" + secrets.token_urlsafe(24), image()])
        assert p.returncode == 0, p.stderr
        deadline = time.time() + 90
        while time.time() < deadline:   # TCP readiness = the final server, not initdb's socket-only one
            if sh(["docker", "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-U", SU]).returncode == 0:
                break
            time.sleep(1)
        else:
            raise AssertionError("sandbox postgres never came up")

    @classmethod
    def tearDownClass(cls):
        sh(["docker", "rm", "-f", "-v", CONTAINER])
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def migrate(self, *args, ok=True):
        p = sh([sys.executable, os.path.join(HERE, "migrate.py")] + list(args), env=self.env)
        if ok:
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p

    def sync(self, *args):
        return sh([sys.executable, os.path.join(REPO, "n8n", "sendtrack", "sync_settings.py")] + list(args),
                  env=self.env)

    # ------------------------------------------------------------------------------------------------------
    def test_all(self):
        # The order matters (one container), so this is one test in numbered steps.
        self.step1_fresh()
        self.step2_isolation()
        self.step3_checks()
        self.step4_sync()
        self.step5_restored_live_schema()
        self.step6_pre_cutover_novascout()
        self.step7_refusals()

    def step1_fresh(self):
        n = len([f for f in os.listdir(os.path.join(HERE, "migrations")) if f.endswith(".sql")])
        for tid in ("drya", "dryb"):
            p = self.migrate("--tenant", tid, "--create", "--set-passwords")
            self.assertIn("%d applied now, %d in history" % (n, n), p.stdout)
            self.assertIn("applied 033_dashboard_metrics.sql as superuser", p.stdout)
            self.assertIn("applied 001_init_schema.sql as t_%s_owner" % tid, p.stdout)
            self.assertNotIn(self.pw[tid]["dash"], p.stdout + p.stderr)
            self.assertIn("password set (%d characters)" % len(self.pw[tid]["dash"]), p.stdout)
            again = self.migrate("--tenant", tid)
            self.assertIn("0 applied now, %d in history" % n, again.stdout)
            self.assertEqual(val("db_" + tid, "SELECT count(*) FROM schema_migrations WHERE NOT baseline"), str(n))
            self.assertEqual(val("db_" + tid, "SELECT count(*) FROM pg_class WHERE relnamespace::regnamespace::text "
                                              "IN ('public','metrics','metrics_private') AND relkind IN ('r','v') "
                                              "AND pg_get_userbyid(relowner) <> 't_%s_owner'" % tid), "0")
        print("1. db_drya and db_dryb: %d migrations each, as t_<id>_owner (033/035 as superuser); re-run: 0" % n)

    def step2_isolation(self):
        rows = val("postgres", """
SELECT r.rolname || ':' || string_agg(d.datname, ',' ORDER BY d.datname)
  FROM pg_roles r CROSS JOIN pg_database d
 WHERE NOT r.rolsuper AND r.rolname NOT LIKE 'pg\\_%' AND d.datname LIKE 'db\\_%'
   AND has_database_privilege(r.rolname, d.datname, 'CONNECT')
 GROUP BY r.rolname ORDER BY 1;""").splitlines()
        self.assertEqual(rows, ["t_drya_dash:db_drya", "t_drya_owner:db_drya", "t_dryb_dash:db_dryb",
                                "t_dryb_owner:db_dryb"])
        self.assertEqual(val("postgres", "SELECT has_database_privilege('nova_dashboard', 'db_drya', 'CONNECT') OR "
                                         "has_database_privilege('nova_dashboard', 'db_dryb', 'CONNECT')"), "f")
        a = self.pw["drya"]
        ok = login("t_drya_dash", a["dash"], "db_drya", "SELECT count(*) FROM metrics.funnel")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        cross = login("t_drya_dash", a["dash"], "db_dryb", "SELECT 1")
        self.assertNotEqual(cross.returncode, 0)
        self.assertIn("permission denied for database", cross.stderr)
        cross_owner = login("t_drya_owner", a["owner"], "db_dryb", "SELECT 1")
        self.assertIn("permission denied for database", cross_owner.stderr)
        table = login("t_drya_dash", a["dash"], "db_drya", "SELECT count(*) FROM public.leads")
        self.assertIn("permission denied", table.stderr)
        write = login("t_drya_dash", a["dash"], "db_drya", "CREATE TABLE metrics.x (i int)")
        self.assertNotEqual(write.returncode, 0)
        b = self.pw["dryb"]
        self.assertEqual(login("t_dryb_dash", b["dash"], "db_dryb", "SELECT count(*) FROM metrics.sends_daily")
                         .returncode, 0)
        print("2. CONNECT matrix %s; t_drya_dash -> db_dryb: %s" % (rows, cross.stderr.strip().splitlines()[-1]))

    def step3_checks(self):
        good = ("('daily_cap','20'),('warmup_start','2026-12-01'),('site_state','standby'),('tenant_id','drya'),"
                "('opt_out_text','If this isn''t relevant, reply ''no'' and I won''t email again.'),"
                "('gpu_probe_timeout_s','3'),('model_source','api'),('tenant_kind','client'),"
                "('mailbox_address','dana@drya.example'),('opt_out_enabled','true'),"
                "('gpu_backlog_threshold','200'),('gpu_backlog_max_age_days','3')")
        p = psql("db_drya", "BEGIN; SET ROLE t_drya_owner; INSERT INTO settings (key, value) VALUES %s; ROLLBACK;"
                 % good)
        self.assertEqual(p.returncode, 0, p.stderr)
        for k, v in (("daily_cap", "99"), ("daily_cap", "abc"), ("daily_cap", "0"), ("warmup_start", "2026-13-01"),
                     ("site_state", "on"), ("tenant_id", "Dry_A"), ("tenant_kind", "admin"),
                     ("mailbox_address", "Dana@drya.example"), ("opt_out_enabled", "yes"),
                     ("opt_out_text", "short"), ("opt_out_text", "two\nlines here please"), ("model_source", "gpt"),
                     ("gpu_probe_timeout_s", "31"), ("gpu_backlog_threshold", "0"), ("no_such_key", "1")):
            p = psql("db_drya", "INSERT INTO settings (key, value) VALUES ('%s', E'%s');"
                     % (k, v.replace("\n", "\\n")))
            self.assertNotEqual(p.returncode, 0, "settings accepted %s=%r" % (k, v))
            self.assertIn("violates check constraint", p.stderr, (k, v, p.stderr))
        print("3. migration 034: 12 good values accepted, 15 bad ones refused by a CHECK")

    def step4_sync(self):
        p = self.sync("--tenant", "drya")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        got = dict(ln.split("|", 1) for ln in val("db_drya", "SELECT key || '|' || value FROM settings").splitlines())
        want = {"tenant_id": "drya", "tenant_kind": "client", "mailbox_address": "dana@drya.example",
                "operator_email": "ops-drya@dryrun.invalid", "auto_approve_email": "true", "opt_out_enabled": "true",
                "opt_out_text": "If this isn't relevant, reply 'no' and I won't email again.", "daily_cap": "20",
                "model_source": "local", "gpu_backlog_threshold": "200", "gpu_backlog_max_age_days": "3",
                "gpu_probe_timeout_s": "3", "site_lookup_monthly_cap_usd": "20"}
        self.assertEqual(got, want)
        self.assertNotIn("site_state", got)
        self.assertNotIn("ops-drya@dryrun.invalid", p.stdout)
        niches = val("db_drya", "SELECT code || '|' || sender_name || '|' || sender_title || '|' || "
                                "(templates::text ~ '(Abdullah|Amitrix)') FROM niches ORDER BY code").splitlines()
        # `accounts` is W6's b2b niche (migration 052): unconfigured on a clinical tenant, and still carries no
        # amitrix identity.
        self.assertEqual(niches, ["accounts|(not configured)|(not configured)|false",
                                  "cro|Dana Tester|Head of Testing, Dry A Ltd|false",
                                  "research_site|Dana Tester|Software Engineer, Dry A Ltd|false"])
        stamp = val("db_drya", "SELECT max(updated_at) FROM settings")
        self.assertEqual(self.sync("--tenant", "drya").returncode, 0)
        self.assertEqual(val("db_drya", "SELECT max(updated_at) FROM settings"), stamp, "a re-run rewrote rows")
        psql("db_drya", "INSERT INTO settings (key, value) VALUES ('site_state', 'active');")
        self.assertEqual(self.sync("--tenant", "drya").returncode, 0)
        self.assertEqual(val("db_drya", "SELECT value FROM settings WHERE key = 'site_state'"), "active")
        wrong = self.sync("--tenant", "dryb", "--db", "db_drya")
        self.assertNotEqual(wrong.returncode, 0)
        self.assertIn("is not tenant dryb's", wrong.stdout + wrong.stderr)
        live = self.sync("--tenant", "drya", "--container", LIVE)
        self.assertIn("pre-tenancy live stack", live.stdout + live.stderr)
        print("4. sync drya: %d keys, niches re-signed, site_state untouched, re-run idempotent, wrong DB refused"
              % (len(got) - 1))

    def live_schema(self):
        if sh(["docker", "inspect", "-f", "{{.State.Running}}", LIVE]).stdout.strip() != "true":
            self.skipTest("the live postgres is not running: no schema to restore")
        p = sh(["docker", "exec", LIVE, "pg_dump", "-U", SU, "--schema-only", "novascout"])
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("CREATE SCHEMA metrics", p.stdout)
        return p.stdout

    def step5_restored_live_schema(self):
        dump = self.live_schema()
        self.migrate("--tenant", "amitrix", "--create-only")
        r = psql("db_amitrix", dump)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        self.assertEqual(val("db_amitrix", "SELECT has_table_privilege('nova_dashboard', 'metrics.funnel', "
                                           "'SELECT')"), "t")
        p = self.migrate("--tenant", "amitrix", "--baseline", "--adopt")
        self.assertIn("baselined 33 migrations (001..033)", p.stdout)
        self.assertIn("applied 034_tenant_settings.sql as t_amitrix_owner", p.stdout)
        self.assertIn("applied 035_tenant_dashboard_role.sql as superuser", p.stdout)
        self.assertEqual(val("db_amitrix", "SELECT has_database_privilege('nova_dashboard', 'db_amitrix', "
                                           "'CONNECT') OR has_schema_privilege('nova_dashboard', 'metrics', 'USAGE')"),
                         "f")
        self.assertEqual(val("db_amitrix", "SELECT has_table_privilege('t_amitrix_dash', 'metrics.funnel', 'SELECT') "
                                           "AND has_database_privilege('t_amitrix_dash', 'db_amitrix', 'CONNECT') "
                                           "AND NOT has_table_privilege('t_amitrix_dash', 'public.leads', 'SELECT')"),
                         "t")
        self.assertEqual(val("db_amitrix", "SELECT count(*) FROM pg_class WHERE relnamespace::regnamespace::text "
                                           "IN ('public','metrics','metrics_private') AND relkind IN ('r','v','S') "
                                           "AND pg_get_userbyid(relowner) <> 't_amitrix_owner'"), "0")
        pw = secrets.token_urlsafe(32)
        psql("postgres", "ALTER ROLE t_amitrix_dash PASSWORD '%s';" % pw)
        self.assertEqual(login("t_amitrix_dash", pw, "db_amitrix", "SELECT count(*) FROM metrics.held_by_reason")
                         .returncode, 0)
        self.assertIn("permission denied for database", login("t_amitrix_dash", pw, "db_drya", "SELECT 1").stderr)
        print("5. live schema restored as db_amitrix: baselined 001..033, adopted, 034+035 applied; nova_dashboard "
              "has nothing there, t_amitrix_dash reads metrics only")

    def step6_pre_cutover_novascout(self):
        dump = self.live_schema()
        # The image made an empty `novascout` (POSTGRES_DB defaults to POSTGRES_USER); this sandbox's own.
        self.assertEqual(psql("postgres", "DROP DATABASE IF EXISTS novascout;").returncode, 0)
        self.assertEqual(psql("postgres", "CREATE DATABASE novascout;").returncode, 0)
        r = psql("novascout", dump)
        self.assertEqual(r.returncode, 0, r.stderr[-2000:])
        # A one-database dump carries no database-level ACL: the grant 033 made on the live novascout.
        self.assertEqual(psql("postgres", "GRANT CONNECT ON DATABASE novascout TO nova_dashboard;").returncode, 0)
        p = self.migrate("--tenant", "amitrix", "--db", "novascout", "--baseline", "--legacy-superuser")
        self.assertIn("applied 034_tenant_settings.sql as superuser", p.stdout)
        self.assertEqual(val("novascout", "SELECT has_database_privilege('nova_dashboard', 'novascout', 'CONNECT') "
                                          "AND has_table_privilege('nova_dashboard', 'metrics.funnel', 'SELECT') "
                                          "AND has_table_privilege('t_amitrix_dash', 'metrics.funnel', 'SELECT')"),
                         "t")
        self.assertEqual(val("postgres", "SELECT bool_or(has_database_privilege('nova_dashboard', datname, "
                                         "'CONNECT')) FROM pg_database WHERE datname LIKE 'db\\_%'"), "f")
        print("6. pre-cutover novascout: 034+035 as superuser; nova_dashboard still reads it, no db_<id>")

    def step7_refusals(self):
        self.assertEqual(psql("postgres", "CREATE DATABASE db_dryc;").returncode, 0)
        p = self.migrate("--tenant", "dryc", "--baseline", ok=False)
        self.assertIn("refusing --baseline: db_dryc has no leads/settings tables", p.stdout + p.stderr)
        p = self.migrate("--tenant", "drya", "--baseline", ok=False)
        self.assertIn("already has a migration history", p.stdout + p.stderr)
        with io.open(os.path.join(HERE, "migrations", "035_tenant_dashboard_role.sql"), encoding="utf-8") as fh:
            raw = fh.read()
        r = psql("db_drya", raw)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("psql variables tenant_id, owner_role, dash_role are not set", r.stderr)
        p = self.migrate("--tenant", "drya", "--container", LIVE, "--dry-run", ok=False)
        self.assertIn("refusing container nova-scout-postgres-1", p.stdout + p.stderr)
        d = self.migrate("--tenant", "drya", "--dry-run")
        self.assertIn("035_tenant_dashboard_role.sql  applied", d.stdout)
        print("7. refusals: empty-DB baseline, second baseline, 035 without variables, the live container")


if __name__ == "__main__":
    unittest.main(verbosity=2)
