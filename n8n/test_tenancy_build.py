"""Tenancy of the stage builds (W2, docs/tenancy.md section 8b).   python n8n/test_tenancy_build.py

  1. amitrix on pc: every workflow build_tenant.py writes is byte-identical (CRLF-normalised) to the committed
     n8n/workflows/*.json -- the regression test of section 8b.
  2. Rule T7: a `dry` tenant built with fake NOVASCOUT_* values exported (and NOVASCOUT_ENV_FILE / _MASTER_REF /
     _DRAFTING_DIR / _COMPOSE / _INGESTION pointing at canaries) carries no canary, no amitrix identity, and --
     measured by an os.environ spy and an audit hook inside each build -- never reads a NOVASCOUT_* variable or
     opens a .env file.
  3. A non-default target never writes n8n/workflows/; the site's Ollama URL is baked; personalise() is the
     identity for amitrix.

Never reads a real secret and never touches a container: builds only, into temp dirs.
"""
import glob
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
from tenants import tenant as T  # noqa: E402
import build_tenant  # noqa: E402

STAGES = sorted(glob.glob(os.path.join(HERE, "*", "build_workflow.py")))
SITE_LANE = os.path.join(HERE, "drafting", "build_sites_workflows.py")
CANARY = "LEAKCANARY"
CANARY_ENV = {
    "NOVASCOUT_SENDER_NAME": "Leakcanary Sendername",
    "NOVASCOUT_SENDER_TITLE": "LEAKCANARY Title, Leakcanary Co",
    "NOVASCOUT_SENDER_PHONE": "+1555LEAKCANARY",
    "NOVASCOUT_MAILBOX_ADDRESS": "leakcanary@leakcanary.example",
    "NOVASCOUT_OPERATOR_EMAIL": "op-leakcanary@leakcanary.example",
    "NOVASCOUT_MAILBOX_PASSWORD": "LEAKCANARY-password",
    "NOVASCOUT_IMAP_HOST": "imap.leakcanary.example",
    "NOVASCOUT_SMTP_HOST": "smtp.leakcanary.example",
}

# Runs one stage build with a spy on os.environ (every NOVASCOUT_* key looked up) and an audit hook (every
# .env / secrets.env file opened); writes what it saw to $W2_SPY_OUT.
SPY = r'''
import atexit, json, os, runpy, sys
seen = {"env": [], "files": []}
_cls = type(os.environ)
class _Spy(_cls):
    def __getitem__(self, k):
        if isinstance(k, str) and k.upper().startswith("NOVASCOUT_"):
            seen["env"].append(k)
        return _cls.__getitem__(self, k)
    def __contains__(self, k):
        if isinstance(k, str) and k.upper().startswith("NOVASCOUT_"):
            seen["env"].append(k)
        return _cls.__contains__(self, k)
out = os.environ.get("W2_SPY_OUT")
os.environ.__class__ = _Spy
def _hook(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        p = os.fsdecode(args[0])
        b = os.path.basename(p).lower()
        if b.endswith(".env") or "leakcanary" in p.lower():
            seen["files"].append(p)
sys.addaudithook(_hook)
atexit.register(lambda: open(out, "w").write(json.dumps(seen)))
script = sys.argv[1]
sys.argv = [script]
sys.path[0] = os.path.dirname(os.path.abspath(script))
runpy.run_path(script, run_name="__main__")
'''


def readtext(path):
    with io.open(path, encoding="utf-8") as fh:
        return fh.read()


def readjson(path):
    return json.loads(readtext(path))


def norm(path):
    with open(path, "rb") as fh:
        return fh.read().replace(b"\r\n", b"\n")


def dry_doc(tid="drytest", market="clinical"):
    d = readjson(os.path.join(REPO, "tenants", "amitrix", "tenant.json"))
    d.update({"id": tid, "kind": "client", "display_name": "Drytest Ltd", "slot": 7, "sites": ["pc", "sim", "cloud"],
              "market": market})
    d["sender"] = {"name": "Dana Tester", "title": "Head of Testing, Drytest Ltd", "phone": "+15550100"}
    d["mailbox"] = {"address": "dana@drytest.example", "zoho_region": "eu"}
    d["opt_out"] = {"enabled": True}
    d["sending"] = {"daily_cap": 20, "warmup_start": None}
    if market == "b2b":
        d["lead_sources"] = [{"type": "csv", "path": "accounts.csv"}]
    return d


class Tmp:
    def __enter__(self):
        self.dir = tempfile.mkdtemp(prefix="w2-tenancy-build-")
        self.tenants = os.path.join(self.dir, "tenants")
        os.makedirs(self.tenants)
        self.saved = {k: os.environ.get(k) for k in ("SCOUT_TENANTS_DIR", "SCOUT_TENANT", "SCOUT_SITE",
                                                      "SCOUT_BUILD_OUT")}
        os.environ["SCOUT_TENANTS_DIR"] = self.tenants
        for k in ("SCOUT_TENANT", "SCOUT_SITE", "SCOUT_BUILD_OUT"):
            os.environ.pop(k, None)
        # amitrix too, from the committed file, so the default target loads from this tenants dir.
        shutil.copytree(os.path.join(REPO, "tenants", "amitrix"), os.path.join(self.tenants, "amitrix"),
                        ignore=shutil.ignore_patterns("secrets.env"))
        return self

    def put(self, doc):
        d = os.path.join(self.tenants, doc["id"])
        os.makedirs(d, exist_ok=True)
        with io.open(os.path.join(d, "tenant.json"), "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

    def __exit__(self, *a):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)


def run_stage(script, env, spy_out=None):
    if spy_out:
        spy = os.path.join(os.path.dirname(spy_out), "spy.py")
        with io.open(spy, "w", encoding="utf-8") as fh:
            fh.write(SPY)
        env = dict(env, W2_SPY_OUT=spy_out)
        cmd = [sys.executable, spy, script]
    else:
        cmd = [sys.executable, os.path.basename(script)]
    return subprocess.run(cmd, cwd=os.path.dirname(script), env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("SCOUT_") and not k.endswith("_OUT") and k not in ("SENDTRACK_DRYRUN_NOW",
                                                                                  "SENDTRACK_FIXTURES")}
    env.update(extra)
    return env


class AmitrixByteIdentical(unittest.TestCase):
    def test_amitrix_pc_set_equals_committed(self):
        with Tmp() as t:
            out = os.path.join(t.dir, "out")
            got = build_tenant.build("amitrix", "pc", out, quiet=True)
            committed = sorted(os.path.basename(p) for p in glob.glob(os.path.join(REPO, "n8n", "workflows",
                                                                                 "*.json")))
            self.assertEqual(sorted(got), committed)
            for f in committed:
                self.assertEqual(norm(os.path.join(out, f)), norm(os.path.join(REPO, "n8n", "workflows", f)),
                                 "%s for amitrix/pc differs from the committed n8n/workflows/%s" % (f, f))
            print("amitrix/pc: %d workflows byte-identical (CRLF-normalised) to n8n/workflows/" % len(committed))

    def test_amitrix_tenant_json_matches_root_env(self):
        """The legacy path (environment, then root .env) and tenant.json name the same sender."""
        vals = T.read_env_file(os.path.join(REPO, ".env")) or dict(os.environ)  # the shell exports the root .env
        if not vals.get("NOVASCOUT_SENDER_NAME"):
            self.skipTest("no root .env with the sender (not the operator's PC)")
        doc = readjson(os.path.join(REPO, "tenants", "amitrix", "tenant.json"))
        for key in T.BUILD_IDENTITY_KEYS:
            self.assertEqual(vals.get(key, ""), T.build_setting(doc, key), key)

    def test_personalise_is_identity_for_amitrix(self):
        doc = readjson(os.path.join(REPO, "tenants", "amitrix", "tenant.json"))
        text = readtext(os.path.join(REPO, "NovaScout_MasterRef.md"))
        self.assertEqual(T.identity_pairs(doc), [])
        self.assertIs(T.personalise(text, doc), text)
        self.assertEqual(T.foreign_identity(text, doc), [])


class RuleT7(unittest.TestCase):
    def test_dry_tenant_reads_no_novascout_and_no_env_file(self):
        with Tmp() as t:
            t.put(dry_doc())
            canary_env_file = os.path.join(t.dir, "leakcanary.env")
            with io.open(canary_env_file, "w", encoding="utf-8") as fh:
                fh.write("".join("%s=%s\n" % kv for kv in CANARY_ENV.items()))
            out = os.path.join(t.dir, "out")
            os.makedirs(out)
            env = clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_TENANT="drytest", SCOUT_SITE="pc",
                            SCOUT_BUILD_OUT=out, NOVASCOUT_ENV_FILE=canary_env_file,
                            NOVASCOUT_MASTER_REF=os.path.join(t.dir, "leakcanary-masterref.md"),
                            NOVASCOUT_DRAFTING_DIR=os.path.join(t.dir, "leakcanary-drafting"),
                            NOVASCOUT_COMPOSE=os.path.join(t.dir, "leakcanary-compose.yml"),
                            NOVASCOUT_INGESTION=os.path.join(t.dir, "leakcanary-ingestion.json"),
                            NOVASCOUT_SCRAPER_ROOT=os.path.join(t.dir, "leakcanary-scraper"), **CANARY_ENV)
            order =[os.path.normpath(os.path.join(REPO, s)) for s, _ in (
                build_tenant.INGESTION, build_tenant.SITES, build_tenant.ENRICHMENT, build_tenant.SCORING,
                build_tenant.CONTACTS, build_tenant.DRAFTING, build_tenant.SENDTRACK, build_tenant.SITE_LANE,
                build_tenant.GPU_NUDGE)]
            for i, script in enumerate(order):
                spy_out = os.path.join(t.dir, "spy%d.json" % i)
                p = run_stage(script, env, spy_out)
                self.assertEqual(p.returncode, 0, "%s failed for drytest:\n%s" % (script, p.stderr[-3000:]))
                seen = readjson(spy_out)
                self.assertEqual(seen["env"], [], "%s read %r for tenant drytest (rule T7)" % (script, seen["env"]))
                self.assertEqual(seen["files"], [], "%s opened %r for tenant drytest" % (script, seen["files"]))
            files = sorted(glob.glob(os.path.join(out, "*.json")))
            self.assertEqual(len(files), 16)
            doc = T.load_for_build("drytest")
            for f in files:
                text = readtext(f)
                self.assertNotIn(CANARY.lower(), text.lower(), "%s carries a canary" % f)
                self.assertEqual(T.foreign_identity(text, doc), [], "%s carries amitrix's identity" % f)
            # W7: a client tenant's opt-out line is baked into every template lane (docs/tenancy.md 8e) --
            # first touches included, or Send would refuse every one of them.
            line = json.dumps(doc["opt_out"]["text"])[1:-1]
            for f in ("drafting.json", "drafting-sites.json", "follow-ups.json", "follow-ups-sites.json"):
                self.assertIn('const OPT_OUT_LINE = \\"%s\\";' % line, readtext(os.path.join(out, f)), f)
            send = readtext(os.path.join(out, "send.json"))
            self.assertIn('\\"Dana Tester\\" <dana@drytest.example>', send)
            self.assertIn("Dana Tester\\\\nHead of Testing, Drytest Ltd", send)
            print("drytest: %d workflows, 9 builds, no NOVASCOUT_* read, no .env opened, no canary, no amitrix "
                  "identity" % len(files))

    def test_spy_sees_the_legacy_reads(self):
        """The spy is not blind: the amitrix build of the same stage does read NOVASCOUT_SENDER_NAME."""
        with Tmp() as t:
            out = os.path.join(t.dir, "out")
            os.makedirs(out)
            spy_out = os.path.join(t.dir, "spy.json")
            p = run_stage(os.path.join(HERE, "drafting", "build_workflow.py"),
                          clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_BUILD_OUT=out), spy_out)
            self.assertEqual(p.returncode, 0, p.stderr[-2000:])
            self.assertIn("NOVASCOUT_SENDER_NAME", readjson(spy_out)["env"])

    def test_build_tenant_strips_novascout(self):
        env = build_tenant.stage_env("drytest", "pc", "x")
        self.assertFalse([k for k in env if k.startswith("NOVASCOUT_")])
        self.assertEqual((env["SCOUT_TENANT"], env["SCOUT_SITE"], env["SCOUT_BUILD_OUT"]), ("drytest", "pc", "x"))


class Targets(unittest.TestCase):
    def test_non_default_target_needs_build_out_and_never_writes_n8n_workflows(self):
        with Tmp() as t:
            t.put(dry_doc())
            script = os.path.join(HERE, "enrichment", "build_workflow.py")
            p = run_stage(script, clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_TENANT="drytest"))
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("set SCOUT_BUILD_OUT", p.stderr)
            p = run_stage(script, clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_SITE="cloud"))
            self.assertIn("set SCOUT_BUILD_OUT", p.stderr)
            p = run_stage(script, clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_TENANT="drytest",
                                            ENRICHMENT_OUT=os.path.join(REPO, "n8n", "workflows", "x.json")))
            self.assertIn("refusing to write", p.stderr)
            p = run_stage(script, clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_TENANT="drytest",
                                            SCOUT_BUILD_OUT=os.path.join(REPO, "n8n", "workflows")))
            self.assertIn("refusing to write", p.stderr)
            with self.assertRaises(SystemExit):
                build_tenant.build("amitrix", "pc", os.path.join(REPO, "n8n", "workflows"), quiet=True)

    def test_cloud_site_bakes_its_ollama_url_and_nothing_else_changes(self):
        with Tmp() as t:
            out = os.path.join(t.dir, "out")
            os.makedirs(out)
            for stage in ("enrichment", "scoring"):
                p = run_stage(os.path.join(HERE, stage, "build_workflow.py"),
                              clean_env(SCOUT_TENANTS_DIR=t.tenants, SCOUT_SITE="cloud", SCOUT_BUILD_OUT=out))
                self.assertEqual(p.returncode, 0, p.stderr[-2000:])
                f = stage + ".json"
                got = norm(os.path.join(out, f)).decode("utf-8")
                self.assertIn('"url": "http://10.77.0.2:11434/api/generate"', got)
                self.assertNotIn("host.docker.internal", got)
                # W4's GPU gate bakes the same address as {"host": ..., "port": ...}: the bare tunnel IP covers both.
                self.assertEqual(got.replace("http://10.77.0.2:11434", "http://host.docker.internal:11434")
                                    .replace("10.77.0.2", "host.docker.internal"),
                                 norm(os.path.join(REPO, "n8n", "workflows", f)).decode("utf-8"))

    def test_unsafe_identity_refused(self):
        d = dry_doc()
        d["sender"]["name"] = 'Dana "x" Tester'
        with self.assertRaises(ValueError):
            T.identity_pairs(d)

    def test_b2b_without_w6_builder_skips_loudly(self):
        steps, notes = build_tenant.plan(dry_doc(market="b2b"))
        builders = [s for s, _ in steps]
        self.assertIn(build_tenant.CONTACTS[0], builders)
        self.assertIn(build_tenant.SENDTRACK[0], builders)
        for clinical in (build_tenant.INGESTION, build_tenant.SITES, build_tenant.DRAFTING, build_tenant.SITE_LANE):
            self.assertNotIn(clinical[0], builders)
        if not os.path.isfile(os.path.join(REPO, build_tenant.B2B)):
            self.assertTrue(any(n.startswith("SKIPPED ingestCsv01") for n in notes), notes)
        else:
            self.assertIn(build_tenant.B2B, builders)



class B2BFollowUps(unittest.TestCase):
    """W7: a b2b tenant's Follow-Ups use W6's template, follow up only its 'accounts' niche, and every follow-up
    ends with the tenant's opt-out line (docs/tenancy.md 8b, 8e). Built with W6's own fixture tenant."""

    RUN = r"""
const fs = require('fs');
const w = JSON.parse(fs.readFileSync(process.argv[1], 'utf8'));
const code = w.nodes.find((n) => n.name === 'Build Follow-Up').parameters.jsCode;
const row = {lead_id: 7, action: 'draft-follow-up', next_follow_up: 1, first_subject: 'Hello',
  first_body: 'Hi Jane,\n\nfirst touch\n', first_sent_at: '2026-12-01T10:00:00Z',
  last_sent_at: '2026-12-01T10:00:00Z', country: 'Germany', domain: 'fitco.dryrun.invalid',
  company_type: 'account', auto_approve_email: true, company_name: 'FitCo', contact_name: 'Jane Doe',
  email: 'jane@fitco.dryrun.invalid', verified: true, lead_domain_blocked: false, recipient_domain_blocked: false};
const fn = new Function('$input', 'URL', 'URLSearchParams', 'fetch', 'AbortController', code);
const out = fn({all: () => [{json: row}]});
const cro = fn({all: () => [{json: Object.assign({}, row, {company_type: 'CRO'})}]});
process.stdout.write(JSON.stringify({draft: out[0].json.payload.draft, cro: cro}));
"""

    def test_b2b_follow_ups(self):
        if not os.path.isfile(os.path.join(REPO, build_tenant.B2B)):
            self.skipTest("n8n/b2b/build_workflow.py (W6) is not in this checkout")
        fixtures = os.path.join(REPO, "n8n", "b2b", "fixtures")
        with Tmp() as t:
            out = os.path.join(t.dir, "out")
            p = subprocess.run([sys.executable, os.path.join(REPO, "n8n", "build_tenant.py"), "--tenant", "drywsix",
                                "--site", "sim", "--out", out], env=clean_env(SCOUT_TENANTS_DIR=fixtures),
                               capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(p.returncode, 0, p.stdout[-2000:] + p.stderr[-2000:])
            fu = readjson(os.path.join(out, "follow-ups.json"))
            nodes = {n["name"]: n for n in fu["nodes"]}
            due = nodes["Find Due Follow-Ups"]["parameters"]["query"]
            self.assertIn("AND lead_niche(e.raw_extraction, l.source) = 'accounts'", due)
            self.assertNotIn("= 'CRO'", due)
            self.assertIn("site_state", due)
            r = subprocess.run(["node", "-e", self.RUN, os.path.join(out, "follow-ups.json")], capture_output=True,
                               text=True, encoding="utf-8", errors="replace")
            self.assertEqual(r.returncode, 0, r.stderr[-2000:])
            got = json.loads(r.stdout)
            body = got["draft"]["body"].rstrip().split("\n")
            self.assertEqual(body[-1], "If this isn't relevant, reply 'no' and I won't email again.")
            self.assertEqual(body[-2], "")
            self.assertEqual(got["draft"]["variant"], "follow-up-1/template/b2b")
            self.assertTrue(all(x is None for x in got["cro"]) or got["cro"] == [], got["cro"])

if __name__ == "__main__":
    unittest.main(verbosity=2)
