"""W3 end to end: a CLIENT tenant's Send workflow, run by a real n8n against a real Postgres, in a sandbox of its own.

    python n8n/sendtrack/sandbox_tenant_e2e.py [--keep]

docs/CLOUD_PLAN.md W3, docs/tenancy.md sections 6 and 8e. Proves, on n8n 2.44.6 and postgres 16.15 (the images
AND digests pinned in the root docker-compose.yml), that for a client tenant:

    A  an approved email ending with a blank line and the tenant's opt-out line, site_state 'active'
       -> Decide -> Claim -> Send Email -> the SMTP sink receives it, the line is its last line, Confirm Send
    B  the same email WITHOUT the line                     -> Decide refuses it (opt-out-line-not-last), no SMTP
    B2 ... even with settings saying operator / opt-out off -> refused: the build baked kind 'client'
    C  site_state 'standby'                                -> site-not-active, no SMTP; Claim Send refuses too
    D  no site_state row at all                            -> site-not-active, no SMTP; Claim Send refuses too
    E  settings.opt_out_text unset                         -> opt-out-text-unset, no SMTP

NOTHING HERE CAN REACH A REAL INBOX OR THE LIVE SYSTEM:
  * compose project `w3t` (containers w3t-postgres, w3t-n8n), its own anonymous volumes, ports on 127.0.0.1 in
    23000-23999 only; torn down with `docker compose -p w3t -f <this run's file> down -v` (its own project only);
  * the tenant is `dryw3`, a copy of tenants/_template/tenant.json (kind client, opt-out on) in a temp
    SCOUT_TENANTS_DIR -- nothing written under tenants/;
  * the workflow is build_workflow.py's dry-run Send variant for that tenant (the build proves it differs from the
    shipped one only in credentials, Config values and the schedule trigger), built into a temp dir;
  * its SMTP credential is 127.0.0.1:23525 INSIDE w3t-n8n, where n8n/sendtrack/dryrun/smtp_sink.js listens: it
    writes each message to disk and delivers nothing; every address is @dryrun.invalid;
  * the schema is pg_dump --schema-only of the live novascout (read only, as every *_sql.py suite does) plus
    migration 040; no row of live data is copied. The live n8n is never called.
"""
import csv
import email
import email.policy
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
PROJECT = "w3t"
PG, N8N = "w3t-postgres", "w3t-n8n"
N8N_PORT, SINK_PORT = 23678, 23525
LIVE_PG = "nova-scout-postgres-1"
TENANT = "dryw3"
CLOCK = "2026-11-30T15:00:00.000Z"      # Monday: 20:00 PKT (sender day 2026-11-30); Argentina 12:00, at work
DAY_START, DAY_END = "2026-11-29T19:00:00.000Z", "2026-11-30T19:00:00.000Z"
LINE = "If this isn't relevant, reply 'no' and I won't email again."
TO = "hello.at.klixar.example@dryrun.invalid"
# W7: signed as the tenant (rule T7 -- a client's build carries its own sender, never amitrix's; before W2's merge
# the build leaked NOVASCOUT_SENDER_NAME and this body was signed as the operator).
with io.open(os.path.join(REPO, "tenants", "_template", "tenant.json"), encoding="utf-8") as _fh:
    _SENDER = json.load(_fh)["sender"]
BODY = ("Hi there,\n\nWe have yet to be properly introduced, but I'm %s. Sponsors evaluating Klixar will usually "
        "start on your website.\n\nCheers!\n%s\n%s" % (_SENDER["name"], _SENDER["name"], _SENDER["title"]))
SINK_DIR = "/tmp/w3t_sink"
KEEP = "--keep" in sys.argv
TMP = tempfile.mkdtemp(prefix="w3t-e2e-")
RESULTS = []


def compose_text(pw, key):
    with io.open(os.path.join(REPO, "docker-compose.yml"), encoding="utf-8") as fh:
        root = fh.read()
    images = {}
    for svc, prefix in (("postgres", "postgres:"), ("n8n", "n8nio/n8n:")):
        line = [ln.strip() for ln in root.splitlines() if ln.strip().startswith("image: " + prefix)][0]
        images[svc] = line.split("image: ", 1)[1]
        assert "@sha256:" in images[svc], "%s is not pinned by digest in docker-compose.yml" % svc
    return images, """name: %(p)s
services:
  postgres:
    image: %(pg_img)s
    container_name: %(pg)s
    environment:
      POSTGRES_USER: novascout
      POSTGRES_PASSWORD: "%(pw)s"
      POSTGRES_DB: n8n
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U novascout -d n8n"]
      interval: 2s
      timeout: 5s
      retries: 30
  n8n:
    image: %(n8n_img)s
    container_name: %(n8n)s
    depends_on:
      postgres:
        condition: service_healthy
    environment:
      DB_TYPE: postgresdb
      DB_POSTGRESDB_HOST: postgres
      DB_POSTGRESDB_PORT: 5432
      DB_POSTGRESDB_DATABASE: n8n
      DB_POSTGRESDB_USER: novascout
      DB_POSTGRESDB_PASSWORD: "%(pw)s"
      N8N_ENCRYPTION_KEY: "%(key)s"
      GENERIC_TIMEZONE: Asia/Karachi
      N8N_DIAGNOSTICS_ENABLED: "false"
      N8N_VERSION_NOTIFICATIONS_ENABLED: "false"
    ports:
      - "127.0.0.1:%(port)d:5678"
""" % {"p": PROJECT, "pg_img": images["postgres"], "n8n_img": images["n8n"], "pg": PG, "n8n": N8N, "pw": pw,
       "key": key, "port": N8N_PORT}


def expect(label, ok, detail=""):
    RESULTS.append((label, bool(ok)))
    print("  [%s] %s%s" % ("PASS" if ok else "FAIL", label, ("  -- " + detail) if detail else ""))


def sh(args, stdin=None, check=True):
    p = subprocess.run(args, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                       errors="replace")
    if check and p.returncode:
        raise SystemExit("FAILED (%d): %s\n%s\n%s" % (p.returncode, " ".join(args[:7]), p.stdout[-1500:],
                                                      p.stderr[-1500:]))
    return p.stdout


def psql(sql, db="novascout"):
    return sh(["docker", "exec", "-i", PG, "psql", "-U", "novascout", "-d", db, "-X", "-q", "-At",
               "-v", "ON_ERROR_STOP=1"], stdin=sql)


def lit(s):
    return "E'" + s.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n") + "'"


# --- sandbox ----------------------------------------------------------------------------------------------
def build():
    tdir = os.path.join(TMP, "tenants", TENANT)
    os.makedirs(tdir)
    with io.open(os.path.join(REPO, "tenants", "_template", "tenant.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    doc.pop("$comment", None)
    # W7: a real client is cloud-only (schema); a dry client may run on sim, where this sandbox stands.
    # market clinical: Send's guards do not depend on the market, and a b2b build would also need W6's baked
    # template (n8n/build_tenant.py builds that; this test builds the sendtrack stage alone).
    doc.update(id=TENANT, display_name="W3 sandbox client (dry)", sites=["sim"], market="clinical",
               lead_sources=[{"type": "sites"}])
    doc["mailbox"]["address"] = "sender@dryrun.invalid"
    doc["opt_out"] = {"enabled": True, "text": LINE}
    with io.open(os.path.join(tdir, "tenant.json"), "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    env = dict(os.environ, SCOUT_TENANTS_DIR=os.path.join(TMP, "tenants"), SCOUT_TENANT=TENANT, SCOUT_SITE="sim",
               SCOUT_BUILD_OUT=os.path.join(TMP, "build"),
               SENDTRACK_OUT=os.path.join(TMP, "shipped"), SENDTRACK_VARIANTS_OUT=os.path.join(TMP, "variants"),
               SENDTRACK_DRYRUN_NOW=CLOCK, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, os.path.join(HERE, "build_workflow.py")], env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    if p.returncode:
        raise SystemExit("build for tenant %s failed:\n%s" % (TENANT, p.stderr[-2000:]))
    with io.open(os.path.join(TMP, "variants", "send-dryrun.json"), encoding="utf-8") as fh:
        return fh.read()


def up(compose_file):
    sh(["docker", "compose", "-p", PROJECT, "-f", compose_file, "up", "-d", "--wait"])
    for _ in range(120):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/healthz" % N8N_PORT, timeout=3) as r:
                if r.status == 200:
                    return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit("w3t-n8n never became healthy")


def down(compose_file):
    p = subprocess.run(["docker", "compose", "-p", PROJECT, "-f", compose_file, "down", "-v", "--remove-orphans"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    print("teardown: docker compose -p %s down -v -> exit %d" % (PROJECT, p.returncode))


def schema():
    psql("CREATE DATABASE novascout;", db="n8n")
    dump = sh(["docker", "exec", LIVE_PG, "pg_dump", "-U", "novascout", "--schema-only", "--no-owner", "--no-privileges", "novascout"])
    psql(dump)
    with io.open(os.path.join(REPO, "postgres", "migrations", "040_tenant_send_settings.sql"), encoding="utf-8") as fh:
        psql(fh.read())


def credentials(pw):
    creds = [{"id": "novascoutPgDry01", "name": "Postgres - novascout_dryrun (scratch)", "type": "postgres",
              "data": {"host": "postgres", "port": 5432, "database": "novascout", "user": "novascout", "password": pw,
                       "ssl": "disable", "allowUnauthorizedCerts": False, "sshTunnel": False, "maxConnections": 10}},
             {"id": "novascoutSmtpDry01", "name": "SMTP - dry-run sink (never delivers)", "type": "smtp",
              "data": {"user": "dryrun", "password": "dryrun", "host": "127.0.0.1", "port": SINK_PORT,
                       "secure": False, "disableStartTls": True, "hostName": ""}}]
    sh(["docker", "exec", "-i", N8N, "sh", "-c", "umask 077 && cat > /tmp/w3t_creds.json"], stdin=json.dumps(creds))
    sh(["docker", "exec", N8N, "n8n", "import:credentials", "--input=/tmp/w3t_creds.json"])
    sh(["docker", "exec", N8N, "rm", "-f", "/tmp/w3t_creds.json"])


def import_send(blob):
    sh(["docker", "exec", "-i", N8N, "sh", "-c", "cat > /tmp/w3t_send.json"], stdin=blob)
    sh(["docker", "exec", N8N, "n8n", "import:workflow", "--input=/tmp/w3t_send.json"])


def start_sink():
    with io.open(os.path.join(HERE, "dryrun", "smtp_sink.js"), encoding="utf-8") as fh:
        sh(["docker", "exec", "-i", N8N, "sh", "-c", "cat > /tmp/w3t_smtp_sink.js"], stdin=fh.read())
    sh(["docker", "exec", "-d", N8N, "node", "/tmp/w3t_smtp_sink.js", SINK_DIR, str(SINK_PORT)])
    for _ in range(50):
        if sh(["docker", "exec", N8N, "sh", "-c", "test -d %s && echo up; exit 0" % SINK_DIR]).strip() == "up":
            return
        time.sleep(0.2)
    raise SystemExit("the SMTP sink did not start")


def sink_log():
    out = sh(["docker", "exec", N8N, "sh", "-c", "cat %s/log.jsonl 2>/dev/null; exit 0" % SINK_DIR])
    return [json.loads(ln) for ln in out.splitlines() if ln.strip()]


def execute():
    out = sh(["docker", "exec", "-e", "N8N_RUNNERS_BROKER_PORT=5690", "-e", "N8N_RUNNERS_ENABLED=false", N8N,
              "n8n", "execute", "--id=send0001dry", "--rawOutput"], check=False)
    start = out.find("{\n")
    if start == -1:
        raise SystemExit("no execution JSON from n8n execute:\n" + out[-2000:])
    run = json.loads(out[start:])
    err = run.get("data", {}).get("resultData", {}).get("error")
    if err:
        raise SystemExit("execution errored: " + json.dumps(err)[:1500])
    return run


def items(run, node):
    rd = run["data"]["resultData"]["runData"]
    if node not in rd:
        return None
    main = rd[node][0]["data"]["main"]
    return [i["json"] for i in (main[0] if main and main[0] else [])]


# --- fixtures ---------------------------------------------------------------------------------------------
def seed(settings, body):
    rows = ", ".join("('%s', %s)" % (k, lit(v)) for k, v in settings.items())
    psql("""SET session_replication_role = replica;
TRUNCATE leads, drafts, contacts, enrichments, outreach_log, inbound_messages, reply_approvals, mailbox_sent,
         mailbox_sync, send_pauses RESTART IDENTITY CASCADE;
DELETE FROM settings;
INSERT INTO settings (key, value) VALUES ('operator_email', 'operator@dryrun.invalid'), ('auto_approve_email', 'true')%s;
INSERT INTO leads (id, domain, company_name, country, source, status) OVERRIDING SYSTEM VALUE
  VALUES (1, 'klixar.example', 'Klixar', 'Argentina', 'ichgcp', 'approved');
INSERT INTO enrichments (lead_id, raw_extraction) VALUES (1, '{"company_type": "CRO"}');
INSERT INTO contacts (lead_id, email, name, verified) VALUES (1, '%s', '', true);
INSERT INTO drafts (id, lead_id, channel, variant, subject, body, status, approved_by) OVERRIDING SYSTEM VALUE
  VALUES (1, 1, 'email', 'template/A/company/role-inbox', 'Klixar + sponsor inquiries', %s, 'approved', 'human');
INSERT INTO mailbox_sync (folder, last_synced_at, messages_seen) VALUES ('Sent', '%s'::timestamptz - interval '5 minutes', 0);
SET session_replication_role = origin;
""" % ((", " + rows) if rows else "", TO, lit(body), CLOCK))


def direct_claim(claim_sql):
    payload = json.dumps({"draft_id": 1, "lead_id": 1, "to_addr": TO, "subject": "Klixar + sponsor inquiries",
                          "body": BODY + "\n\n" + LINE, "raw_body": BODY + "\n\n" + LINE, "clock": CLOCK,
                          "day_start": DAY_START, "day_end": DAY_END, "ceiling": 5})
    sql = claim_sql.replace("$1::jsonb", "$w3$" + payload + "$w3$::jsonb")
    out = sh(["docker", "exec", "-i", PG, "psql", "-U", "novascout", "-d", "novascout", "-X", "-q", "--csv",
              "-v", "ON_ERROR_STOP=1"], stdin=sql)
    return list(csv.DictReader(io.StringIO(out)))[-1]   # the body field spans lines: parse, never split


def scenario(title, settings, body, want_send, want_reason, want_excluded=None, claim_sql=None):
    print("\n=== %s ===" % title)
    seed(settings, body)
    before = len(sink_log())
    run = execute()
    d = items(run, "Decide Send")[0]
    print("  settings: %s" % json.dumps(settings))
    print("  Decide Send: send=%s reason=%s excluded=%s warm-up week %s ceiling %s" % (
        d["send"], d["reason"], [(x["draft_id"], x["reason"]) for x in d["excluded"]], d["warmup"]["week"],
        d["warmup"]["ceiling"]))
    expect("Decide Send: send=%s, reason %s" % (want_send, want_reason), (d["send"], d["reason"]) == (want_send, want_reason),
           d["detail"] or "")
    if want_excluded is not None:
        expect("... draft 1 excluded as %s" % want_excluded, [x["reason"] for x in d["excluded"]] == [want_excluded])
    if not want_send:
        expect("... Claim Send never ran and the sink received nothing", items(run, "Claim Send") is None
               and len(sink_log()) == before)
        status = psql("SELECT status FROM drafts WHERE id = 1;").strip()
        expect("... draft 1 is still approved (skipped, not consumed)", status == "approved", status)
        if claim_sql:
            c = direct_claim(claim_sql)
            expect("... and Claim Send itself, handed a valid payload directly, refuses (claimed=%s, site_active=%s)" %
                   (c["claimed"], c["site_active"]), c["claimed"] == "f" and c["site_active"] == "f")
    return run, d, before


def main():
    pw, key = secrets.token_hex(16), secrets.token_hex(24)
    images, text = compose_text(pw, key)
    compose_file = os.path.join(TMP, "docker-compose.w3t.yml")
    with io.open(compose_file, "w", encoding="utf-8") as fh:
        fh.write(text)
    print("W3 sandbox e2e -- project %s, %s / %s, n8n on 127.0.0.1:%d, SMTP sink 127.0.0.1:%d inside %s" % (
        PROJECT, images["postgres"].split("@")[0], images["n8n"].split("@")[0], N8N_PORT, SINK_PORT, N8N))
    blob = build()
    wf = json.loads(blob)
    nodes = {n["name"]: n for n in wf["nodes"]}
    expect("the build for client tenant %s bakes TENANT_KIND 'client' into Decide Send" % TENANT,
           'const TENANT_KIND = "client";' in nodes["Decide Send"]["parameters"]["jsCode"])
    expect("the variant's SMTP nodes use only the sink credential, its Postgres nodes only the sandbox DB",
           {n["credentials"]["smtp"]["id"] for n in wf["nodes"] if n["type"] == "n8n-nodes-base.emailSend"}
           == {"novascoutSmtpDry01"} and
           {n["credentials"]["postgres"]["id"] for n in wf["nodes"] if n["type"] == "n8n-nodes-base.postgres"}
           == {"novascoutPgDry01"})
    claim_sql = nodes["Claim Send"]["parameters"]["query"]
    try:
        up(compose_file)
        print("  n8n version: %s" % sh(["docker", "exec", N8N, "n8n", "--version"]).strip())
        schema()
        credentials(pw)
        import_send(blob)
        start_sink()
        client = {"site_state": "active", "tenant_kind": "client", "opt_out_enabled": "true", "opt_out_text": LINE}
        with_line = BODY + "\n\n" + LINE

        run, d, before = scenario("A. client tenant, site active, the email ends with its opt-out line", client,
                                  with_line, True, "send")
        claim = items(run, "Claim Send")[0]
        conf = items(run, "Confirm Send")
        log = sink_log()
        expect("Claim Send claimed it and Confirm Send confirmed it", claim["claimed"] is True and conf
               and conf[0].get("confirmed") == 1, json.dumps(conf))
        expect("exactly one message reached the sink, to the .invalid address",
               len(log) == before + 1 and log[-1]["rcpt_to"] == ["<%s>" % TO], json.dumps(log[-1:]))
        raw = subprocess.run(["docker", "exec", N8N, "cat", log[-1]["file"]], stdout=subprocess.PIPE).stdout
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        text_body = msg.get_body(preferencelist=("plain",)).get_content().replace("\r\n", "\n").rstrip("\n")
        print("  captured: To %s | Subject %s" % (msg.get("To"), msg.get("Subject")))
        for ln in text_body.split("\n")[-4:]:
            print("    | " + ln)
        expect("the message's last line is the opt-out line, after a blank line",
               text_body.split("\n")[-2:] == ["", LINE])
        expect("the message is the approved body exactly", text_body == with_line)
        print("  outreach_log: %s" % psql("SELECT draft_id, message_id IS NOT NULL, sent_at FROM outreach_log;").strip())

        scenario("B. client tenant, the same email WITHOUT the line", client, BODY, False, "no-eligible-draft",
                 "opt-out-line-not-last")
        scenario("B2. ... with settings claiming operator / opt-out off: the baked kind 'client' still requires it",
                 {"site_state": "active", "tenant_kind": "operator", "opt_out_enabled": "false", "opt_out_text": LINE},
                 BODY, False, "no-eligible-draft", "opt-out-line-not-last")
        scenario("C. site_state 'standby' (the email has its line)", dict(client, site_state="standby"), with_line,
                 False, "site-not-active", claim_sql=claim_sql)
        no_row = dict(client)
        no_row.pop("site_state")
        scenario("D. no site_state row at all (the email has its line)", no_row, with_line, False, "site-not-active",
                 claim_sql=claim_sql)
        no_text = dict(client)
        no_text.pop("opt_out_text")
        scenario("E. settings.opt_out_text unset", no_text, with_line, False, "opt-out-text-unset")
        print("\nsink total: %d message(s) (A only)" % len(sink_log()))
        expect("the sink holds exactly the one message from A", len(sink_log()) == 1)
    finally:
        if KEEP:
            print("--keep: left project %s up; compose file %s" % (PROJECT, compose_file))
        else:
            down(compose_file)
            shutil.rmtree(TMP, ignore_errors=True)
    failed = [label for label, ok in RESULTS if not ok]
    print("\n%d checks, %d passed, %d failed" % (len(RESULTS), len(RESULTS) - len(failed), len(failed)))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
