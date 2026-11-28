"""Tests for tenants/tenant.py (docs/tenancy.md section 8a).   python tenants/test_tenant.py

Never reads a real secret: every test that needs secrets points the loader at a temp dir and a temp .env.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
from tenants import tenant  # noqa: E402


def _template():
    with io.open(os.path.join(HERE, "_template", "tenant.json"), encoding="utf-8") as fh:
        return json.load(fh)


class Env:
    """Points the loader at a temp tenants dir, the repo's site configs and a temp root .env."""

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix="scout-tenant-test-")
        self.saved = {k: os.environ.get(k) for k in ("SCOUT_TENANTS_DIR", "NOVASCOUT_ENV_FILE", "SCOUT_TENANT",
                                                      "SCOUT_SITE")}
        os.environ["SCOUT_TENANTS_DIR"] = self.tmp
        os.environ["NOVASCOUT_ENV_FILE"] = os.path.join(self.tmp, "root.env")
        shutil.copy(os.path.join(HERE, "schema.json"), self.tmp)
        return self

    def put(self, doc, secrets_text=None):
        d = os.path.join(self.tmp, doc["id"])
        os.makedirs(d, exist_ok=True)
        with io.open(os.path.join(d, "tenant.json"), "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        if secrets_text is not None:
            with io.open(os.path.join(d, "secrets.env"), "w", encoding="utf-8") as fh:
                fh.write(secrets_text)
        return d

    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)


class Ids(unittest.TestCase):
    def test_good(self):
        for i in ("amitrix", "drytest", "acme2", "abc"):
            tenant.validate_id(i)

    def test_bad(self):
        for i in ("", "ab", "Amitrix", "acme_co", "acme-co", "1acme", "a" * 21, "base", "control", "all", None):
            with self.assertRaises(ValueError, msg=i):
                tenant.validate_id(i)

    def test_db_names(self):
        self.assertEqual(tenant.db_names("acme"), {"data": "db_acme", "n8n": "n8n_acme",
                                                   "owner": "t_acme_owner", "dash": "t_acme_dash"})


class Schema(unittest.TestCase):
    def test_committed_tenants_valid(self):
        for name in ("amitrix", "_template"):
            with io.open(os.path.join(HERE, name, "tenant.json"), encoding="utf-8") as fh:
                tenant.validate(json.load(fh))

    def test_amitrix_loads_with_defaults(self):
        t = tenant.load("amitrix", site="pc")
        self.assertEqual(t["kind"], "operator")
        self.assertFalse(t["opt_out"]["enabled"])           # D9
        self.assertTrue(t["opt_out"]["text"].startswith("If this isn't relevant"))  # default filled
        self.assertEqual(t["slot"], 0)
        self.assertEqual(tenant.ports(t, t["_site"]), {"n8n": 5678})
        self.assertNotIn("trialsites0001", t["workflows"]["published"])  # paused by the operator

    def test_client_cannot_disable_opt_out(self):
        doc = _template()
        doc["opt_out"]["enabled"] = False
        with self.assertRaises(ValueError) as cm:
            tenant.validate(doc)
        self.assertIn("opt_out.enabled", str(cm.exception))

    def test_real_client_cloud_only_dry_client_may_use_pc(self):
        doc = _template()
        doc["sites"] = ["pc"]
        with self.assertRaises(ValueError):
            tenant.validate(doc)
        doc["id"] = "dryacme"
        tenant.validate(doc)

    def test_unknown_key_and_bad_values(self):
        for mutate in (lambda d: d.update(colour="red"),
                       lambda d: d["sending"].update(daily_cap=51),
                       lambda d: d["mailbox"].update(address="not-an-address"),
                       lambda d: d["mailbox"].update(zoho_region="us"),
                       lambda d: d.update(lead_sources=[{"type": "csv"}]),
                       lambda d: d.update(market="retail"),
                       lambda d: d.update(id="base")):
            doc = _template()
            mutate(doc)
            with self.assertRaises(ValueError, msg=repr(doc)):
                tenant.validate(doc)


class Secrets(unittest.TestCase):
    def test_client_reads_only_its_file_never_the_environment(self):
        with Env() as env:
            doc = _template()
            doc["id"] = "dryacme"
            env.put(doc, "TENANT_DRYACME_MAILBOX_PASSWORD=pw-dry\nTENANT_OTHER_MAILBOX_PASSWORD=nope\n")
            with io.open(os.environ["NOVASCOUT_ENV_FILE"], "w") as fh:
                fh.write("NOVASCOUT_MAILBOX_PASSWORD=legacy-should-not-leak\n")
            os.environ["TENANT_DRYACME_APOLLO_KEY"] = "from-environment-should-not-leak"
            try:
                s = tenant.secrets("dryacme")
            finally:
                os.environ.pop("TENANT_DRYACME_APOLLO_KEY")
            self.assertEqual(s, {"MAILBOX_PASSWORD": "pw-dry"})

    def test_amitrix_legacy_fallback(self):
        with Env() as env:
            with io.open(os.path.join(HERE, "amitrix", "tenant.json"), encoding="utf-8") as fh:
                env.put(json.load(fh), "TENANT_AMITRIX_DB_OWNER_PASSWORD=owner-pw\n")
            with io.open(os.environ["NOVASCOUT_ENV_FILE"], "w") as fh:
                fh.write("NOVASCOUT_MAILBOX_PASSWORD=legacy-mail\nN8N_ENCRYPTION_KEY=legacy-key\n"
                         "NOVASCOUT_OPERATOR_EMAIL=op@example.invalid\n")
            s = tenant.secrets("amitrix")
            self.assertEqual(s["MAILBOX_PASSWORD"], "legacy-mail")
            self.assertEqual(s["N8N_ENCRYPTION_KEY"], "legacy-key")
            self.assertEqual(s["DB_OWNER_PASSWORD"], "owner-pw")
            self.assertEqual(tenant.load("amitrix")["operator_email"], "op@example.invalid")


class Sites(unittest.TestCase):
    def test_site_configs(self):
        pc, cloud, sim = (tenant.site_config(s) for s in ("pc", "cloud", "sim"))
        self.assertEqual(pc["ollama_base_url"], "http://host.docker.internal:11434")
        self.assertFalse(cloud["exists"])
        self.assertTrue(cloud["public"])
        self.assertEqual(sim["port_offset"], 10000)
        self.assertTrue(sim["smtp_sink"])
        self.assertNotEqual(sim["prefix"], pc["prefix"])

    def test_tenant_site_allowance(self):
        with self.assertRaises(ValueError):
            tenant.load("amitrix", site="sim")

    def test_current_defaults(self):
        with Env():
            os.environ.pop("SCOUT_TENANT", None)
            os.environ.pop("SCOUT_SITE", None)
            self.assertEqual(tenant.current(), ("amitrix", "pc"))
            os.environ["SCOUT_SITE"] = "mars"
            with self.assertRaises(ValueError):
                tenant.current()

    def test_sets_disjoint(self):
        self.assertFalse(set(tenant.SENDING_SET) & set(tenant.PIPELINE_SET))
        self.assertNotIn("imaphealth0001", tenant.SENDING_SET + tenant.PIPELINE_SET)


class ListTenants(unittest.TestCase):
    def test_list(self):
        with Env() as env:
            for i, sites in (("dryone", ["pc", "sim"]), ("drytwo", ["sim"])):
                doc = _template()
                doc.update(id=i, sites=sites)
                env.put(doc)
            os.makedirs(os.path.join(env.tmp, "_template"))
            self.assertEqual(tenant.list_tenants(), ["dryone", "drytwo"])
            self.assertEqual(tenant.list_tenants(site="pc"), ["dryone"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
