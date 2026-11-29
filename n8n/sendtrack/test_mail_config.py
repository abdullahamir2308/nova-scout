"""Mail per tenant (W3): mail_config.py, and the sidecars and pre-flight that use it.

    python n8n/sendtrack/test_mail_config.py

No test here can send or log in anywhere. Every subprocess gets an environment in which every credential
variable is ASSIGNED "" first (never setdefault -- the shell exports the real .env, and a test that used
setdefault once sent a real reply to a real prospect, 2026-10-09). The one connection attempted is the
pre-flight's to 127.0.0.1:23999, where nothing listens (this workstream's port range), to prove it used the
tenant's own host.

Exits non-zero on any failure.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)
import mail_config as mc  # noqa: E402  (pure; reads no environment at import)
from tenants import tenant as tenant_api  # noqa: E402

FAILED, PASSED = [], [0]
CRED_VARS = ("NOVASCOUT_MAILBOX_ADDRESS", "NOVASCOUT_MAILBOX_PASSWORD", "NOVASCOUT_IMAP_HOST", "NOVASCOUT_IMAP_PORT",
             "NOVASCOUT_SMTP_HOST", "NOVASCOUT_SMTP_PORT", "NOVASCOUT_SENDER_NAME", "NOVASCOUT_OPERATOR_EMAIL",
             "NOVASCOUT_ZOHO_REGION", "SCOUT_TENANT")


def check(label, actual, expected):
    if actual == expected:
        PASSED[0] += 1
        print("  ok   " + label)
    else:
        FAILED.append(label)
        print("  FAIL %s\n         expected %r\n         actual   %r" % (label, expected, actual))


def blank_env(**over):
    env = dict(os.environ)
    for k in CRED_VARS:
        env[k] = ""                       # ASSIGNED, never setdefault
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(over)
    return env


print("Zoho hosts per region (explicit hosts win)")
for region, imap, smtp in (("com", "imappro.zoho.com", "smtppro.zoho.com"), ("eu", "imappro.zoho.eu", "smtppro.zoho.eu"),
                           ("in", "imappro.zoho.in", "smtppro.zoho.in"),
                           ("com.au", "imappro.zoho.com.au", "smtppro.zoho.com.au"),
                           ("jp", "imappro.zoho.jp", "smtppro.zoho.jp"), ("ca", "imappro.zoho.ca", "smtppro.zoho.ca"),
                           ("sa", "imappro.zoho.sa", "smtppro.zoho.sa")):
    check("region %s -> %s / %s" % (region, imap, smtp), mc.zoho_hosts(region), (imap, smtp))
try:
    mc.zoho_hosts("us")
    check("an unknown region is refused", "accepted", "ValueError")
except ValueError:
    check("an unknown region is refused", "ValueError", "ValueError")
check("the schema's regions are exactly the ones with hosts", sorted(tenant_api.schema()["properties"]["mailbox"]
                                                                     ["properties"]["zoho_region"]["enum"]),
      sorted(mc.ZOHO_DOMAINS))

amitrix = tenant_api.load("amitrix")
template = json.load(open(os.path.join(REPO, "tenants", "_template", "tenant.json"), encoding="utf-8"))
tenant_api._fill_defaults(template, tenant_api.schema())
check("amitrix resolves to today's mailbox: imappro.zoho.com:993, smtppro.zoho.com:587",
      mc.mailbox_settings(amitrix), {"address": "abdullah@amitrixlabs.com", "zoho_region": "com",
                                     "imap_host": "imappro.zoho.com", "imap_port": 993,
                                     "smtp_host": "smtppro.zoho.com", "smtp_port": 587})
check("the example client (region eu, no hosts) gets the EU hosts and the schema's ports",
      [mc.mailbox_settings(template)[k] for k in ("imap_host", "imap_port", "smtp_host", "smtp_port")],
      ["imappro.zoho.eu", 993, "smtppro.zoho.eu", 465])
over = json.loads(json.dumps(template))
over["mailbox"].update(imap_host="imap.custom.example", smtp_host="smtp.custom.example")
check("explicit hosts in tenant.json win over the region",
      [mc.mailbox_settings(over)[k] for k in ("imap_host", "smtp_host")], ["imap.custom.example", "smtp.custom.example"])

print("\nthe container environment each sidecar gets (W1 passes it per tenant)")
sec = {"MAILBOX_PASSWORD": "pw-for-test", "N8N_ENCRYPTION_KEY": "k", "DB_OWNER_PASSWORD": "d", "ANTHROPIC_API_KEY": "a"}
smtp_env = mc.container_env(template, sec, "smtp-send")
imap_env = mc.container_env(template, sec, "imap-health")
check("smtp-send: the mailbox's SMTP settings and nothing else", sorted(smtp_env),
      sorted(["SCOUT_TENANT", "NOVASCOUT_ZOHO_REGION", "NOVASCOUT_MAILBOX_ADDRESS", "NOVASCOUT_MAILBOX_PASSWORD",
              "NOVASCOUT_SMTP_HOST", "NOVASCOUT_SMTP_PORT", "NOVASCOUT_SENDER_NAME"]))
check("imap-health: the mailbox's IMAP settings and nothing else", sorted(imap_env),
      sorted(["SCOUT_TENANT", "NOVASCOUT_ZOHO_REGION", "NOVASCOUT_MAILBOX_ADDRESS", "NOVASCOUT_MAILBOX_PASSWORD",
              "NOVASCOUT_IMAP_HOST", "NOVASCOUT_IMAP_PORT"]))
check("no other secret reaches a sidecar", [v for v in list(smtp_env.values()) + list(imap_env.values())
                                            if v in ("k", "d", "a")], [])
check("the password is the tenant's own", smtp_env["NOVASCOUT_MAILBOX_PASSWORD"], "pw-for-test")

print("\nfrom the container environment")
cfg = mc.from_environ({"NOVASCOUT_ZOHO_REGION": "in", "NOVASCOUT_MAILBOX_ADDRESS": "a@b.example"})
check("unset hosts take the region's defaults", [cfg["imap_host"], cfg["smtp_host"], cfg["imap_port"], cfg["smtp_port"]],
      ["imappro.zoho.in", "smtppro.zoho.in", 993, 465])
cfg = mc.from_environ({"NOVASCOUT_ZOHO_REGION": "in", "NOVASCOUT_SMTP_HOST": "smtppro.zoho.com", "NOVASCOUT_SMTP_PORT": "587"})
check("an explicit host and port win", [cfg["smtp_host"], cfg["smtp_port"]], ["smtppro.zoho.com", 587])
cfg = mc.from_environ({})
check("neither host nor region -> empty hosts (nothing can connect)", [cfg["imap_host"], cfg["smtp_host"], cfg["refusal"]],
      ["", "", None])
check("an unknown region is a refusal, not a guess", bool(mc.from_environ({"NOVASCOUT_ZOHO_REGION": "mars"})["refusal"]),
      True)

print("\na dry tenant forces the sink and refuses the real password (docs/tenancy.md 8f)")
check("drytest on an explicit Zoho host -> refused",
      bool(mc.from_environ({"SCOUT_TENANT": "drytest", "NOVASCOUT_SMTP_HOST": "smtppro.zoho.eu"})["refusal"]), True)
check("drytest never gets a region default (no host -> nothing can connect)",
      [mc.from_environ({"SCOUT_TENANT": "drytest", "NOVASCOUT_ZOHO_REGION": "eu"})[k] for k in ("imap_host", "smtp_host")],
      ["", ""])
check("drytest on 127.0.0.1 -> allowed", mc.from_environ({"SCOUT_TENANT": "drytest", "NOVASCOUT_SMTP_HOST": "127.0.0.1"})
      ["refusal"], None)
check("drytest on a sink container -> allowed", mc.from_environ({"SCOUT_TENANT": "drytest",
                                                                 "NOVASCOUT_SMTP_HOST": "w3t-smtp-sink"})["refusal"], None)
check("drytest given the real password -> refused",
      bool(mc.dry_refusal("drytest", {"smtp_host": "127.0.0.1", "password": "same"}, real_password="same")), True)
check("a real tenant is never 'dry'", mc.dry_refusal("acmeco", {"smtp_host": "smtppro.zoho.eu"}), None)

print("\nsmtp_send_server.py per tenant (imported in a subprocess, every credential blanked first)")
PROBE = r"""
import json, sys
sys.path.insert(0, %r)
import smtp_send_server as s
r = s.send({"to": "x@dryrun.invalid", "subject": "s", "text": "t"})
f = s.send({"to": "x@dryrun.invalid", "subject": "s", "text": "t", "from": "someone@else.example"})
print(json.dumps({"host": s.SMTP_HOST, "port": s.SMTP_PORT, "mailbox": s.MAILBOX, "tenant": s.TENANT,
                  "refusal": s.REFUSAL, "error": r["error"], "from_error": f["error"], "accepted": r["accepted"]}))
""" % HERE


def probe(**env):
    p = subprocess.run([sys.executable, "-c", PROBE], env=blank_env(**env), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, encoding="utf-8", errors="replace", timeout=60)
    if p.returncode:
        raise SystemExit("probe failed: " + p.stderr[-1500:])
    return json.loads(p.stdout.strip().splitlines()[-1])


r = probe(NOVASCOUT_MAILBOX_ADDRESS="jane@acme.example", NOVASCOUT_ZOHO_REGION="eu")
check("a real tenant in region eu with no explicit host: the EU default", [r["host"], r["port"]],
      ["smtppro.zoho.eu", 465])
check("... and with no password nothing is sent", [r["accepted"], "not configured" in (r["error"] or "")], [[], True])
r = probe(NOVASCOUT_MAILBOX_ADDRESS="jane@acme.example", NOVASCOUT_SMTP_HOST="smtppro.zoho.eu", SCOUT_TENANT="drytest")
check("a dry tenant pointed at Zoho: send() refuses before any socket, naming the dry run",
      [r["host"], r["accepted"], "dry run" in (r["error"] or "")], ["smtppro.zoho.eu", [], True])
r = probe(NOVASCOUT_MAILBOX_ADDRESS="jane@acme.example", NOVASCOUT_SMTP_HOST="", NOVASCOUT_ZOHO_REGION="")
check("no host and no region: refused before sending (not configured)", "not configured" in (r["error"] or ""), True)
check("it still refuses any From but its own mailbox", "is not this mailbox" in (r["from_error"] or ""), True)
check("amitrix's env interface is unchanged: mailbox from NOVASCOUT_MAILBOX_ADDRESS", r["mailbox"], "jane@acme.example")

print("\nimap_preflight.py --tenant (a temp tenants dir; the real NOVASCOUT_* stay exported)")
tmp = tempfile.mkdtemp(prefix="w3-mailcfg-")
try:
    def make(tid, mailbox):
        d = os.path.join(tmp, tid)
        os.makedirs(d)
        doc = json.loads(json.dumps(template))
        doc.update(id=tid, slot=7, sites=["pc", "sim"])
        doc["mailbox"] = mailbox
        json.dump(doc, open(os.path.join(d, "tenant.json"), "w", encoding="utf-8"))
        with open(os.path.join(d, "secrets.env"), "w", encoding="utf-8") as fh:
            fh.write("TENANT_%s_MAILBOX_PASSWORD=not-a-real-password-%s\n" % (tid.upper(), tid))

    make("drysink", {"address": "jane@drysink.invalid", "zoho_region": "eu", "imap_host": "127.0.0.1",
                     "imap_port": 23999})
    make("dryzoho", {"address": "jane@dryzoho.invalid", "zoho_region": "eu"})
    env = dict(os.environ, SCOUT_TENANTS_DIR=tmp, PYTHONIOENCODING="utf-8",
               NOVASCOUT_ENV_FILE=os.path.join(tmp, "no-such.env"))
    ambient = os.environ.get("NOVASCOUT_MAILBOX_ADDRESS", "")

    def preflight(tid):
        return subprocess.run([sys.executable, os.path.join(HERE, "imap_preflight.py"), "--tenant", tid], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace",
                              timeout=90)
    p = preflight("dryzoho")
    check("a dry tenant on Zoho's EU host: NOT RUN, exit 2, nothing connected",
          [p.returncode, "IMAP CHECK: NOT RUN" in p.stdout, "1. connect" in p.stdout], [2, True, False])
    p = preflight("drysink")
    check("a dry tenant on its own sink host: it connects THERE (127.0.0.1:23999, nothing listens -> FAILED at connect)",
          [p.returncode, "IMAP CHECK: FAILED at connect" in p.stdout, "127.0.0.1:23999" in p.stdout], [1, True, True])
    check("rule T7: the operator's exported mailbox appears nowhere in a dry tenant's run",
          bool(ambient) and ambient in p.stdout, False)
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("\n%d passed, %d failed" % (PASSED[0], len(FAILED)))
sys.exit(1 if FAILED else 0)
