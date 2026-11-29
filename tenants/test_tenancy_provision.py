"""Per-tenant n8n credentials (tenants/provision.py and the --tenant mode of the two provision scripts).

    python tenants/test_tenancy_provision.py

Builds the credential sets in memory, and imports a dry tenant's set into a THROWAWAY n8n (w2t-n8ntest-<pid>,
the image pinned in docker-compose.yml, no published port, removed at the end) to prove the import works and
lands db_<id> / t_<id>_owner / the sink. Never touches the live n8n; never uses a real password.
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
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
from tenants import provision as P  # noqa: E402
from tenants import tenant as T  # noqa: E402

CONTAINER = "w2t-n8ntest-%d" % os.getpid()


def dry_doc(tid="drytest", region="eu"):
    with io.open(os.path.join(HERE, "amitrix", "tenant.json"), encoding="utf-8") as fh:
        d = json.load(fh)
    d.update({"id": tid, "kind": "client", "display_name": "Drytest Ltd", "slot": 7, "sites": ["pc", "sim", "cloud"]})
    d["sender"] = {"name": "Dana Tester", "title": "Head of Testing, Drytest Ltd"}
    d["mailbox"] = {"address": "Dana@drytest.example", "zoho_region": region}
    d["opt_out"] = {"enabled": True}
    return T._fill_defaults(d, T.schema())


def sh(cmd, inp=None, env=None):
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=env)


class Credentials(unittest.TestCase):
    def test_dry_tenant_gets_the_sink_and_its_own_database(self):
        c = {x["id"]: x for x in P.mail_and_pg_credentials(dry_doc(), {"DB_OWNER_PASSWORD": "x" * 30})}
        self.assertEqual(sorted(c), ["novascoutImap01", "novascoutPg01", "novascoutSmtp01"])
        pg = c["novascoutPg01"]["data"]
        self.assertEqual((pg["host"], pg["database"], pg["user"]), ("postgres", "db_drytest", "t_drytest_owner"))
        smtp = c["novascoutSmtp01"]["data"]
        self.assertEqual((smtp["host"], smtp["port"], smtp["password"]), ("127.0.0.1", 2525, "dryrun"))
        self.assertTrue(c["novascoutImap01"]["data"]["host"].endswith(".invalid"))

    def test_dry_tenant_with_a_mailbox_password_is_refused(self):
        with self.assertRaises(SystemExit) as e:
            P.mail_and_pg_credentials(dry_doc(), {"DB_OWNER_PASSWORD": "x" * 30, "MAILBOX_PASSWORD": "y" * 30})
        self.assertIn("never gets a real mailbox", str(e.exception))

    def test_real_mailbox_uses_region_hosts_and_its_own_password(self):
        # A non-dry tenant is never created by a test: the same doc, only is_dry() answered False, in memory.
        with mock.patch.object(T, "is_dry", lambda tid: False):
            for region, imap, smtp in (("eu", "imappro.zoho.eu", "smtppro.zoho.eu"),
                                       ("com", "imappro.zoho.com", "smtppro.zoho.com"),
                                       ("in", "imappro.zoho.in", "smtppro.zoho.in")):
                c = {x["id"]: x["data"] for x in P.mail_and_pg_credentials(
                    dry_doc(region=region), {"DB_OWNER_PASSWORD": "o" * 30, "MAILBOX_PASSWORD": "m" * 30})}
                self.assertEqual((c["novascoutImap01"]["host"], c["novascoutSmtp01"]["host"]), (imap, smtp))
                self.assertEqual(c["novascoutSmtp01"]["port"], 465)
                self.assertTrue(c["novascoutSmtp01"]["secure"])
                self.assertEqual(c["novascoutSmtp01"]["user"], "dana@drytest.example")
                self.assertEqual(c["novascoutSmtp01"]["password"], "m" * 30)
            with self.assertRaises(SystemExit):
                P.mail_and_pg_credentials(dry_doc(), {"DB_OWNER_PASSWORD": "o" * 30})

    def test_amitrix_hosts_are_todays(self):
        with io.open(os.path.join(HERE, "amitrix", "tenant.json"), encoding="utf-8") as fh:
            h = P.mailbox_hosts(json.load(fh))
        self.assertEqual(h, {"imap_host": "imappro.zoho.com", "imap_port": 993, "smtp_host": "smtppro.zoho.com",
                             "smtp_port": 587})

    def test_live_containers_refused(self):
        for c in ("nova-scout-n8n-1", "nova-scout-anything"):
            with self.assertRaises(SystemExit):
                P.n8n_container("drytest", "pc", c)
        with mock.patch.dict(os.environ, {"SCOUT_N8N_CONTAINER": ""}):
            self.assertEqual(P.n8n_container("drytest", "sim", None), "scoutsim-t-drytest-n8n-1")

    def test_describe_never_prints_a_secret(self):
        creds = P.mail_and_pg_credentials(dry_doc(), {"DB_OWNER_PASSWORD": "SECRETSECRETSECRETSECRET"})
        creds += P.anthropic_credentials(dry_doc(), {"ANTHROPIC_API_KEY": "sk-ant-SECRETSECRETSECRET"})
        text = "\n".join(P.describe(creds))
        self.assertNotIn("SECRETSECRET", text)
        self.assertIn("<24 chars>", text)


class ImportIntoSandboxN8n(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if shutil.which("docker") is None or sh(["docker", "info"]).returncode != 0:
            raise unittest.SkipTest("docker is not available")
        with io.open(os.path.join(REPO, "docker-compose.yml"), encoding="utf-8") as fh:
            m = re.search(r"^\s+image:\s*(n8nio/n8n:[^\s]+@sha256:[0-9a-f]{64})\s*$", fh.read(), re.M)
        assert m, "no pinned n8n image in docker-compose.yml"
        p = sh(["docker", "run", "-d", "--rm", "--name", CONTAINER, "-e",
                "N8N_ENCRYPTION_KEY=" + secrets.token_urlsafe(32), "-e", "N8N_DIAGNOSTICS_ENABLED=false", m.group(1)])
        assert p.returncode == 0, p.stderr
        deadline = time.time() + 180
        while time.time() < deadline:
            if "Editor is now accessible" in sh(["docker", "logs", CONTAINER]).stdout:
                break
            time.sleep(2)
        else:
            raise AssertionError("sandbox n8n never came up:\n" + sh(["docker", "logs", CONTAINER]).stdout[-2000:])
        cls.tmp = tempfile.mkdtemp(prefix="w2-tenancy-provision-")

    @classmethod
    def tearDownClass(cls):
        sh(["docker", "rm", "-f", "-v", CONTAINER])
        shutil.rmtree(getattr(cls, "tmp", ""), ignore_errors=True)

    def test_dry_tenant_credentials_import(self):
        tdir = os.path.join(self.tmp, "tenants", "drytest")
        os.makedirs(tdir)
        doc = dry_doc()
        with io.open(os.path.join(tdir, "tenant.json"), "w", encoding="utf-8") as fh:
            json.dump({k: v for k, v in doc.items() if not k.startswith("_")}, fh)
        owner_pw = secrets.token_urlsafe(32)
        with io.open(os.path.join(tdir, "secrets.env"), "w", encoding="utf-8") as fh:
            fh.write("TENANT_DRYTEST_DB_OWNER_PASSWORD=%s\n" % owner_pw)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SCOUT_")}
        env.update({"SCOUT_TENANTS_DIR": os.path.join(self.tmp, "tenants"), "PYTHONIOENCODING": "utf-8"})
        script = os.path.join(REPO, "n8n", "sendtrack", "provision_credentials.py")
        p = sh([sys.executable, script, "--tenant", "drytest", "--n8n-container", CONTAINER], env=env)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn(owner_pw, p.stdout + p.stderr)
        self.assertIn("Successfully imported 3 credentials", p.stdout)
        sh(["docker", "exec", CONTAINER, "n8n", "export:credentials", "--all", "--decrypted",
            "--output=/tmp/w2_export.json"])
        try:
            got = json.loads(sh(["docker", "exec", CONTAINER, "cat", "/tmp/w2_export.json"]).stdout)
        finally:
            sh(["docker", "exec", CONTAINER, "rm", "-f", "/tmp/w2_export.json"])
        by_id = {c["id"]: c["data"] for c in got}
        self.assertEqual(by_id["novascoutPg01"]["database"], "db_drytest")
        self.assertEqual(by_id["novascoutPg01"]["user"], "t_drytest_owner")
        self.assertEqual(by_id["novascoutPg01"]["password"], owner_pw)
        self.assertEqual((by_id["novascoutSmtp01"]["host"], by_id["novascoutSmtp01"]["port"]), ("127.0.0.1", 2525))
        live = sh([sys.executable, script, "--tenant", "drytest", "--n8n-container", "nova-scout-n8n-1"], env=env)
        self.assertNotEqual(live.returncode, 0)
        self.assertIn("refusing n8n container nova-scout-n8n-1", live.stdout + live.stderr)
        print("sandbox n8n: 3 credentials imported for drytest (db_drytest as t_drytest_owner, SMTP sink); "
              "the live container refused")


if __name__ == "__main__":
    unittest.main(verbosity=2)
