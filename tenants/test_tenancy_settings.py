"""The W2 additions to tenants/tenant.py and the per-tenant settings sync, without a database.

    python tenants/test_tenancy_settings.py
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "n8n", "sendtrack"))
from tenants import tenant as T  # noqa: E402
import sync_settings as S  # noqa: E402


def amitrix():
    return T.load_for_build("amitrix")


class Tmp:
    """A temp tenants dir with amitrix (committed file) and drytest, and a temp root .env."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="w2-tenancy-settings-")
        self.patch = mock.patch.dict(os.environ, {"SCOUT_TENANTS_DIR": self.dir,
                                                  "NOVASCOUT_ENV_FILE": os.path.join(self.dir, "root.env")})
        self.patch.start()
        shutil.copytree(os.path.join(HERE, "amitrix"), os.path.join(self.dir, "amitrix"),
                        ignore=shutil.ignore_patterns("secrets.env"))
        with io.open(os.path.join(HERE, "amitrix", "tenant.json"), encoding="utf-8") as fh:
            d = json.load(fh)
        d.update({"id": "drytest", "kind": "client", "display_name": "Drytest Ltd", "slot": 7, "sites": ["pc"]})
        d["sender"] = {"name": "Dana Tester", "title": "Head of Testing, Drytest Ltd"}
        d["mailbox"] = {"address": "dana@drytest.example", "zoho_region": "eu"}
        d["opt_out"] = {"enabled": True}
        d["sending"] = {"daily_cap": 20, "warmup_start": None}
        d["approval"] = {"auto_approve_email": False}
        os.makedirs(os.path.join(self.dir, "drytest"))
        with io.open(os.path.join(self.dir, "drytest", "tenant.json"), "w", encoding="utf-8") as fh:
            json.dump(d, fh)
        return self

    def write(self, rel, text):
        with io.open(os.path.join(self.dir, rel), "w", encoding="utf-8") as fh:
            fh.write(text)

    def __exit__(self, *a):
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


class Helpers(unittest.TestCase):
    def test_legacy_env_only_for_amitrix(self):
        with mock.patch.dict(os.environ, {"NOVASCOUT_X": "leak"}):
            self.assertEqual(T.legacy_env("NOVASCOUT_X", "d", "amitrix"), "leak")
            self.assertEqual(T.legacy_env("NOVASCOUT_X", "d", "drytest"), "d")
        with mock.patch.dict(os.environ, {"NOVASCOUT_X": " "}):
            self.assertEqual(T.legacy_env("NOVASCOUT_X", "d", "amitrix"), "d")

    def test_out_dirs(self):
        with mock.patch.dict(os.environ, {"SCOUT_BUILD_OUT": ""}):
            self.assertEqual(os.path.abspath(T.build_out_dir("amitrix", "pc")), os.path.abspath(T.repo_workflows_dir()))
            for tid, site in (("drytest", "pc"), ("amitrix", "cloud"), ("amitrix", "sim")):
                with self.assertRaises(SystemExit):
                    T.build_out_dir(tid, site)
        with mock.patch.dict(os.environ, {"SCOUT_BUILD_OUT": T.repo_workflows_dir()}):
            with self.assertRaises(SystemExit):
                T.build_out_dir("drytest", "pc")

    def test_ollama_by_site(self):
        self.assertEqual(T.ollama_base_url("pc"), "http://host.docker.internal:11434")
        self.assertEqual(T.ollama_base_url("cloud"), "http://10.77.0.2:11434")

    def test_personalise(self):
        with Tmp():
            d = T.load_for_build("drytest")
            text = ("We have yet to be properly introduced, but I'm Abdullah Amir and I'm the Founder of Amitrix "
                    "Labs.\nCheers!\nAbdullah Amir\nFounder, Amitrix Labs\nHi Abdullah, abdullah@amitrixlabs.com "
                    "<x@amitrixlabs.com> +923178485713 abdullahamir2308")
            got = T.personalise(text, d)
            self.assertEqual(got, "We have yet to be properly introduced, but I'm Dana Tester and I'm the Head of "
                                  "Testing of Drytest Ltd.\nCheers!\nDana Tester\nHead of Testing, Drytest Ltd\n"
                                  "Hi Dana, dana@drytest.example <x@drytest.example>  abdullahamir2308")
            self.assertEqual(T.foreign_identity(got, d), [])
            self.assertEqual(sorted(T.foreign_identity(text, d)),
                             sorted(["Abdullah Amir", "abdullah@amitrixlabs.com", "amitrixlabs.com", "Amitrix Labs",
                                     "+923178485713", "Abdullah"]))


class Settings(unittest.TestCase):
    def test_amitrix_values_are_todays(self):
        v = T.db_settings(amitrix(), {"OPERATOR_EMAIL": "Ops@Example.org"})
        self.assertEqual(v, {"tenant_id": "amitrix", "tenant_kind": "operator",
                             "mailbox_address": "abdullah@amitrixlabs.com", "operator_email": "ops@example.org",
                             "auto_approve_email": "true", "opt_out_enabled": "false",
                             "opt_out_text": "If this isn't relevant, reply 'no' and I won't email again.",
                             "daily_cap": "50", "warmup_start": "2026-09-15", "model_source": "local",
                             "gpu_backlog_threshold": "200", "gpu_backlog_max_age_days": "3",
                             "gpu_probe_timeout_s": "3"})
        self.assertNotIn("site_state", v)
        self.assertNotIn("site_lookup_monthly_cap_usd", v)

    def test_operator_rules(self):
        with self.assertRaises(ValueError):
            T.db_settings(amitrix(), {"OPERATOR_EMAIL": "abdullah@amitrixlabs.com"})
        with self.assertRaises(ValueError):
            T.db_settings(amitrix(), {"OPERATOR_EMAIL": "a@b.c, d@e.f"})
        self.assertIsNone(T.db_settings(amitrix(), {})["operator_email"])

    def test_sync_amitrix_leaves_auto_approve_unless_env_file_sets_it(self):
        with Tmp() as t:
            t.write("root.env", "NOVASCOUT_OPERATOR_EMAIL=ops@example.org\n")
            vals, _ = S.desired("amitrix")
            self.assertIs(vals["auto_approve_email"], S.LEAVE)
            self.assertEqual(vals["operator_email"], "ops@example.org")
            t.write("root.env", "NOVASCOUT_AUTO_APPROVE_EMAIL=false\n")
            self.assertEqual(S.desired("amitrix")[0]["auto_approve_email"], "false")
            self.assertEqual(S.target("amitrix", "pc", None, None)[:2], ("nova-scout-postgres-1", "novascout"))

    def test_sync_client_reads_its_files_only(self):
        with Tmp() as t:
            t.write("root.env", "NOVASCOUT_OPERATOR_EMAIL=leak@leak.example\nNOVASCOUT_AUTO_APPROVE_EMAIL=true\n")
            t.write(os.path.join("drytest", "secrets.env"), "TENANT_DRYTEST_OPERATOR_EMAIL=ops@dryrun.invalid\n")
            with mock.patch.dict(os.environ, {"NOVASCOUT_PG_CONTAINER": "leak", "NOVASCOUT_DB": "leak",
                                              "SCOUT_PG_CONTAINER": ""}):
                vals, doc = S.desired("drytest")
                self.assertEqual(vals["operator_email"], "ops@dryrun.invalid")
                self.assertEqual(vals["auto_approve_email"], "false")
                self.assertNotIn("site_state", vals)
                self.assertEqual(S.target("drytest", "pc", None, None), ("scout-base-postgres-1", "db_drytest",
                                                                         "novascout"))
            self.assertEqual(S.niche_identities(doc), [
                ("cro", "Dana Tester", "Head of Testing, Drytest Ltd"),
                ("research_site", "Dana Tester", "Software Engineer, Drytest Ltd")])
            sql, variables = S.sql_for(vals, T.SYNC_SETTING_KEYS, [], [])
            self.assertNotIn("UPDATE niches SET active = false", sql)
            b2b_sql, _ = S.sql_for(vals, T.SYNC_SETTING_KEYS, [], [], retire_clinical=True)
            self.assertIn("UPDATE niches SET active = false WHERE code IN ('cro', 'research_site') AND active;", b2b_sql)
            self.assertNotIn("site_state", sql)
            self.assertIn("DELETE FROM settings WHERE key = 'warmup_start';", sql)
            self.assertNotIn("ops@dryrun.invalid", sql)   # values are psql variables, never SQL text
            self.assertIn("ops@dryrun.invalid", variables.values())

    def test_sync_refuses_live_container_for_a_client(self):
        with Tmp():
            with self.assertRaises(SystemExit) as e:
                S.main(["--tenant", "drytest", "--container", "nova-scout-postgres-1"])
            self.assertIn("pre-tenancy live stack", str(e.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
