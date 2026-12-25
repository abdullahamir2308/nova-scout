"""W4 end-to-end proof in a throwaway sandbox: the GPU gate, and the GPU nudge's once-a-day email.

    python n8n/gpu_gate/e2e/run_e2e.py [--keep]

Starts compose project w4t-e2e (pinned postgres + n8n 2.44.6 + a stub standing in for Ollama and for two lead
websites; ports 127.0.0.1:24434 / 24678 only), applies every migration 001-033 plus 045 to a fresh `novascout`
database, builds Enrichment, Scoring and the GPU nudge for a sandbox site whose ollama_base_url is the stub
(SCOUT_SITES_DIR; never host.docker.internal, so the PC's real Ollama is never called), imports them with
sandbox-only credentials (Postgres -> the sandbox DB, SMTP -> n8n/sendtrack/dryrun/smtp_sink.js inside the n8n
container, which delivers nothing), and runs:

  A  Ollama unreachable (stub stopped)   Enrichment + Scoring: success, skipped at the gate, leads unchanged
  B  Ollama silent (accepts, never answers)  Enrichment: success, skipped after ~3 s, leads unchanged
  C  Ollama back                          Scoring then Enrichment: batches processed
  D  the nudge                           200 waiting: none; 201 with the GPU up: none; GPU down: one email;
                                          again: none; the claim SQL itself refuses a second row the same day

Never touches the live stack; removes everything it created (down -v on its own project) unless --keep.
Prints literal evidence; exits non-zero if any check fails.
"""
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
COMPOSE = os.path.join(HERE, "docker-compose.yml")
PROJECT = "w4t-e2e"
PG, N8N, STUB = "w4t-postgres", "w4t-n8n", "w4t-stub"
STUB_URL = "http://ollama-stub:24434"
OPERATOR = "operator@ops.example"
FAILS = []
ENV = dict(os.environ, W4T_PG_PASSWORD=secrets.token_urlsafe(18), W4T_N8N_KEY=secrets.token_urlsafe(24))
# Never let a real credential near this sandbox (the ambient env holds the operator's).
for k in list(ENV):
    if k.startswith(("NOVASCOUT_SMTP", "NOVASCOUT_MAILBOX", "NOVASCOUT_IMAP")) or k == "ANTHROPIC_API_KEY":
        ENV[k] = ""


def check(name, ok, got=None):
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or got is None else "\n       got %r" % (got,)),
          flush=True)
    if not ok:
        FAILS.append(name)


def sh(args, stdin=None, check_rc=True, timeout=300):
    p = subprocess.run(args, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=ENV, timeout=timeout)
    if check_rc and p.returncode != 0:
        raise SystemExit("command failed (%d): %s\n%s" % (p.returncode, " ".join(args[:6]), (p.stdout + p.stderr)[-2000:]))
    return p


def compose(*args):
    return sh(["docker", "compose", "-p", PROJECT, "-f", COMPOSE] + list(args))


def psql(sql, db="novascout", check_rc=True):
    p = sh(["docker", "exec", "-i", PG, "psql", "-U", "novascout", "-d", db, "-X", "-q", "-At", "-v",
            "ON_ERROR_STOP=1"], stdin=sql, check_rc=check_rc)
    return p if not check_rc else p.stdout.strip()


def stub_mode(m):
    sh(["docker", "exec", STUB, "sh", "-c", "echo %s > /tmp/stub_mode" % m])


def stub_log_lines(since=0):
    """The stub's request lines; `since` = how many lines an earlier call returned (logs survive a restart)."""
    p = sh(["docker", "logs", STUB], check_rc=False)
    return [ln for ln in (p.stdout + p.stderr).splitlines() if ln.startswith(("ollama", "site"))][since:]


def headers(eml):
    """RFC 5322 headers, folded lines unfolded."""
    out = []
    for ln in eml.split("\n\n", 1)[0].replace("\r\n", "\n").split("\n"):
        if ln[:1] in (" ", "\t") and out:
            out[-1] += " " + ln.strip()
        else:
            out.append(ln)
    return out


def leads():
    return psql("SELECT domain || ':' || status FROM leads ORDER BY domain;").splitlines()


def execute(wid):
    t = time.time()
    p = sh(["docker", "exec", "-e", "N8N_RUNNERS_BROKER_PORT=5690", "-e", "N8N_RUNNERS_ENABLED=false", N8N,
            "n8n", "execute", "--id", wid], check_rc=False, timeout=600)
    secs = time.time() - t
    row = psql("SELECT e.id || '|' || e.status || '|' || coalesce(e.finished::text,'') || '|' || d.data "
               "FROM execution_entity e JOIN execution_data d ON d.\"executionId\" = e.id "
               "WHERE e.\"workflowId\" = '%s' ORDER BY e.id DESC LIMIT 1;" % wid, db="n8n")
    eid, status, finished, data = (row.split("|", 3) + ["", "", "", ""])[:4]
    return {"rc": p.returncode, "secs": secs, "status": status, "id": eid, "data": data,
            "out": (p.stdout + p.stderr)[-1500:]}


def ran(ex, node):
    return ('"%s"' % node) in ex["data"]


def sink_messages():
    p = sh(["docker", "exec", N8N, "sh", "-c", "cat /tmp/w4t_sink/log.jsonl 2>/dev/null"], check_rc=False)
    return [json.loads(ln) for ln in p.stdout.splitlines() if ln.strip()]


def setup(tmp):
    print("== sandbox up (%s)" % PROJECT, flush=True)
    compose("up", "-d", "postgres")
    for _ in range(60):
        if sh(["docker", "exec", PG, "pg_isready", "-U", "novascout"], check_rc=False).returncode == 0:
            break
        time.sleep(1)
    psql("CREATE DATABASE n8n;", db="postgres")
    psql("CREATE DATABASE novascout;", db="postgres")
    migs = sorted(f for f in os.listdir(os.path.join(REPO, "postgres", "migrations"))
                  if f.endswith(".sql") and (f[:3] <= "033" or f[:3] == "045"))
    for f in migs:
        with io.open(os.path.join(REPO, "postgres", "migrations", f), encoding="utf-8") as fh:
            psql(fh.read())
    print("  applied %d migrations: %s .. %s" % (len(migs), migs[0], migs[-1]))
    # Stand-in for W2's widening of the settings key CHECK (docs/tenancy.md section 5): the sandbox needs
    # site_state and the gpu_* keys, which the frozen contract adds but no migration on this branch does.
    psql("ALTER TABLE settings DROP CONSTRAINT settings_key_check;"
         "INSERT INTO settings (key, value) VALUES ('operator_email', '%s'), ('site_state', 'active');" % OPERATOR)
    compose("up", "-d", "n8n", "stub")
    for _ in range(120):
        p = sh(["docker", "logs", N8N], check_rc=False)
        if "Editor is now accessible" in p.stdout + p.stderr:
            break
        time.sleep(1)
    else:
        raise SystemExit("n8n did not come up:\n" + (p.stdout + p.stderr)[-1500:])

    # Builds for the sandbox site: same builders, ollama_base_url -> the stub.
    sites = os.path.join(tmp, "sites")
    os.makedirs(sites)
    for s in ("pc", "cloud", "sim"):
        with io.open(os.path.join(REPO, "deploy", "sites", s + ".json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        if s == "pc":   # W7: the default tenant (amitrix) may run on pc, not sim; this is a temp copy
            cfg["ollama_base_url"] = STUB_URL
        with io.open(os.path.join(sites, s + ".json"), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)
    benv = dict(ENV, SCOUT_SITE="pc", SCOUT_SITES_DIR=sites, ENRICHMENT_OUT=os.path.join(tmp, "enrichment.json"),
                SCORING_OUT=os.path.join(tmp, "scoring.json"), GPUNUDGE_OUT=os.path.join(tmp, "gpu-nudge.json"))
    for stage in ("enrichment", "scoring", "gpu_gate"):
        p = subprocess.run([sys.executable, os.path.join(REPO, "n8n", stage, "build_workflow.py")], env=benv,
                           capture_output=True, text=True, cwd=REPO)
        if p.returncode:
            raise SystemExit("build %s failed:\n%s" % (stage, p.stderr[-1500:]))
    for f in ("enrichment.json", "scoring.json", "gpu-nudge.json"):
        body = io.open(os.path.join(tmp, f), encoding="utf-8").read()
        check("%s built for the sandbox: no host.docker.internal (the PC's real Ollama is never called)" % f,
              "host.docker.internal" not in body and "ollama-stub" in body)

    creds = [
        {"id": "novascoutPg01", "name": "Postgres - w4t sandbox", "type": "postgres",
         "data": {"host": "postgres", "port": 5432, "database": "novascout", "user": "novascout",
                  "password": ENV["W4T_PG_PASSWORD"], "ssl": "disable"}},
        {"id": "novascoutSmtp01", "name": "SMTP - w4t sink (delivers nothing)", "type": "smtp",
         "data": {"user": "w4t", "password": "w4t", "host": "127.0.0.1", "port": 2525, "secure": False,
                  "disableStartTls": True, "hostName": ""}},
    ]
    sh(["docker", "exec", "-i", N8N, "sh", "-c", "umask 077 && cat > /tmp/w4t_creds.json"], stdin=json.dumps(creds))
    sh(["docker", "exec", N8N, "n8n", "import:credentials", "--input=/tmp/w4t_creds.json"])
    sh(["docker", "exec", N8N, "rm", "-f", "/tmp/w4t_creds.json"])
    with io.open(os.path.join(REPO, "n8n", "sendtrack", "dryrun", "smtp_sink.js"), encoding="utf-8") as fh:
        sh(["docker", "exec", "-i", N8N, "sh", "-c", "cat > /tmp/w4t_sink.js"], stdin=fh.read())
    sh(["docker", "exec", "-d", N8N, "node", "/tmp/w4t_sink.js", "/tmp/w4t_sink", "2525"])
    for f in ("enrichment.json", "scoring.json", "gpu-nudge.json"):
        with io.open(os.path.join(tmp, f), encoding="utf-8") as fh:
            sh(["docker", "exec", "-i", N8N, "sh", "-c", "cat > /tmp/w4t_%s" % f], stdin=fh.read())
        sh(["docker", "exec", N8N, "n8n", "import:workflow", "--input=/tmp/w4t_%s" % f])
    print("  imported: %s" % psql("SELECT string_agg(id, ', ' ORDER BY id) FROM workflow_entity;", db="n8n"))

    # Fixture leads: two CROs whose sites are the stub (stub-a, stub-b), one already-enriched blocklisted lead
    # for Scoring (the disqualifier path: no ClinicalTrials.gov call leaves the sandbox).
    psql("""INSERT INTO leads (domain, company_name, country, source, status) VALUES
              ('stub-a', 'Stub A Research', 'India', 'ichgcp', 'ingested'),
              ('stub-b', 'Stub B Research', 'India', 'ichgcp', 'ingested'),
              ('blocked.example', 'Blocked CRO', 'India', 'ichgcp', 'enriched');
            INSERT INTO enrichments (lead_id, therapeutic_areas, phases, raw_extraction)
              SELECT id, '{Oncology}', '{}', '{"company_type": "CRO"}'::jsonb FROM leads WHERE domain = 'blocked.example';
            INSERT INTO blocklist (domain, reason) VALUES ('blocked.example', 'w4t fixture');""")


def scenarios():
    before = leads()
    print("\n== A: Ollama unreachable (stub container stopped)   leads: %s" % before, flush=True)
    sh(["docker", "stop", STUB])
    for wid, queue in (("enrichment01", "Get Ingested Batch"), ("scoring0001", "Get Enriched Batch")):
        ex = execute(wid)
        print("  %s: exec %s status=%s in %.1fs" % (wid, ex["id"], ex["status"], ex["secs"]))
        check("%s: execution success, ended at 'GPU Offline: Batch Skipped', queue never read" % wid,
              ex["rc"] == 0 and ex["status"] == "success" and ran(ex, "GPU Offline: Batch Skipped")
              and not ran(ex, queue), ex["out"])
        check("%s: probe reason recorded (ENOTFOUND/EAI_AGAIN)" % wid,
              "did not answer http://ollama-stub:24434/api/version within 3 s" in ex["data"])
    check("A: every lead unchanged", leads() == before, leads())

    print("\n== B: Ollama silent (stub accepts, never answers)", flush=True)
    sh(["docker", "start", STUB])
    time.sleep(2)
    stub_mode("hang")
    ex = execute("enrichment01")
    print("  enrichment01: exec %s status=%s in %.1fs" % (ex["id"], ex["status"], ex["secs"]))
    check("B: success, skipped at the gate, leads unchanged", ex["status"] == "success" and
          ran(ex, "GPU Offline: Batch Skipped") and not ran(ex, "Get Ingested Batch") and leads() == before)
    check("B: the probe gave up within the 3 s timeout (+0.5 s guard)", "within 3 s" in ex["data"] and
          ("probe timeout" in ex["data"] or "timeout" in ex["data"].lower()))
    check("B: Ollama saw one /api/version and no /api/generate",
          [ln for ln in stub_log_lines() if ln.startswith("ollama")] == ["ollama GET /api/version -> HANG"],
          stub_log_lines())

    print("\n== C: Ollama back (stub answers /api/version and /api/generate)", flush=True)
    stub_mode("up")
    sh(["docker", "restart", STUB])  # drop the hanging handler threads
    time.sleep(2)
    mark = len(stub_log_lines())
    ex = execute("scoring0001")
    print("  scoring0001: exec %s status=%s in %.1fs" % (ex["id"], ex["status"], ex["secs"]))
    check("C: Scoring ran its batch (gate passed, blocklisted lead disqualified)", ex["status"] == "success"
          and ran(ex, "Get Enriched Batch") and not ran(ex, "GPU Offline: Batch Skipped")
          and "blocked.example:disqualified" in leads(), leads())
    ex = execute("enrichment01")
    print("  enrichment01: exec %s status=%s in %.1fs" % (ex["id"], ex["status"], ex["secs"]))
    check("C: Enrichment processed the batch: both stub leads enriched", ex["status"] == "success"
          and ran(ex, "Write Enrichment & Advance") and "stub-a:enriched" in leads() and "stub-b:enriched" in leads(),
          (leads(), ex["out"]))
    print("  enrichments: %s" % psql("SELECT l.domain || ' ' || e.therapeutic_areas::text || ' ' || "
                                     "coalesce(e.founder_name,'-') FROM enrichments e JOIN leads l ON l.id = e.lead_id "
                                     "WHERE l.domain LIKE 'stub-%' ORDER BY 1;").replace("\n", " | "))
    calls = [ln for ln in stub_log_lines(mark) if ln.startswith("ollama")]
    print("  stub saw (Scoring's run, then Enrichment's): %s" % calls)
    check("C: each run probed once first; Enrichment then sent one /api/generate per lead (qwen3.5:9b, 16384, 5m)",
          calls == ["ollama GET /api/version -> up", "ollama GET /api/version -> up"] +
          ["ollama POST /api/generate model=qwen3.5:9b num_ctx=16384 keep_alive=5m -> extraction"] * 2, calls)


def nudge():
    print("\n== D: the GPU nudge (threshold 200, at most once a day)", flush=True)
    backlog = int(psql("SELECT count(*) FROM leads WHERE status IN ('ingested','enriched');"))
    psql("INSERT INTO leads (domain, company_name, country, source, status) SELECT 'bulk-' || g || '.invalid', "
         "'Bulk ' || g, 'India', 'w4t', 'ingested' FROM generate_series(1, %d) g;" % (200 - backlog))
    sh(["docker", "stop", STUB])
    ex = execute("gpunudge01")
    waiting = psql("SELECT count(*) FROM leads WHERE status IN ('ingested','enriched');")
    check("D1: %s waiting (= threshold), GPU down -> no email (backlog-within-limits)" % waiting,
          ex["status"] == "success" and "backlog-within-limits" in ex["data"] and not ran(ex, "Claim Nudge")
          and sink_messages() == [], ex["out"])
    psql("INSERT INTO leads (domain, company_name, country, source, status) "
         "VALUES ('bulk-201.invalid', 'Bulk 201', 'India', 'w4t', 'ingested');")
    sh(["docker", "start", STUB])
    time.sleep(2)
    ex = execute("gpunudge01")
    check("D2: 201 waiting but the GPU answers -> no email (gpu-answering)",
          ex["status"] == "success" and "gpu-answering" in ex["data"] and sink_messages() == [], ex["out"])
    sh(["docker", "stop", STUB])
    ex = execute("gpunudge01")
    msgs = sink_messages()
    check("D3: 201 waiting, GPU down -> ONE email into the sink", ex["status"] == "success" and ran(ex, "Send Nudge")
          and len(msgs) == 1 and msgs[0]["rcpt_to"] == ["<%s>" % OPERATOR], (msgs, ex["out"]))
    if msgs:
        eml = sh(["docker", "exec", N8N, "cat", msgs[0]["file"]]).stdout
        head = [ln for ln in headers(eml) if ln.startswith(("From:", "To:", "Subject:"))]
        print("  sink #%d: %s" % (msgs[0]["seq"], head))
        check("D3: subject 'Turn the PC on for a while: 201 leads waiting for the GPU'",
              any("Turn the PC on for a while: 201 leads waiting for the GPU" in h for h in head), head)
    row = psql("SELECT nudge_day || ' waiting=' || waiting || ' why=' || why || ' sent=' || (sent_at IS NOT NULL) "
               "FROM gpu_nudge_log;")
    print("  gpu_nudge_log: %s" % row)
    check("D3: gpu_nudge_log has today's row, sent", row.endswith("waiting=201 why=backlog sent=true"), row)
    ex = execute("gpunudge01")
    check("D4: run again the same day -> no second email (already-nudged-today)",
          ex["status"] == "success" and "already-nudged-today" in ex["data"] and len(sink_messages()) == 1)
    # The at-most-once is SQL's, not the Code node's: run Claim Nudge's own statement twice by hand.
    with io.open(os.path.join(TMP, "gpu-nudge.json"), encoding="utf-8") as fh:
        claim = next(n for n in json.load(fh)["nodes"] if n["name"] == "Claim Nudge")["parameters"]["query"]
    out = psql("PREPARE c(text) AS %s;\nEXECUTE c(''); EXECUTE c('');" % claim.rstrip().rstrip(";"))
    print("  Claim Nudge by hand, twice today: %s" % out.replace("\n", " | "))
    check("D5: the claim statement itself refuses a second row today (claimed=f, twice)",
          out.splitlines()[:2] == ["f||" + row.split()[0]] * 2, out)
    dup = psql("INSERT INTO gpu_nudge_log (nudge_day, waiting, to_enrich, to_score, threshold, max_age_days, why, "
               "notify_to) SELECT nudge_day, 1, 1, 0, 200, 3, 'backlog', 'x@y.example' FROM gpu_nudge_log;",
               check_rc=False)
    check("D5: a direct duplicate INSERT is refused by the primary key", dup.returncode != 0 and
          "duplicate key value violates unique constraint" in dup.stderr, dup.stderr)
    upd = psql("UPDATE gpu_nudge_log SET nudge_day = nudge_day + 1;", check_rc=False)
    check("D5: the day cannot be moved (trigger)", upd.returncode != 0 and "cannot change" in upd.stderr, upd.stderr)
    print("  sink total: %d message(s)" % len(sink_messages()))


TMP = None


def main():
    global TMP
    keep = "--keep" in sys.argv
    TMP = tempfile.mkdtemp(prefix="w4t-e2e-")
    try:
        setup(TMP)
        scenarios()
        nudge()
    finally:
        if not keep:
            print("\n== teardown")
            compose("down", "-v", "--remove-orphans")
            shutil.rmtree(TMP, ignore_errors=True)
            left = sh(["docker", "ps", "-a", "--filter", "name=w4t-", "--format", "{{.Names}}"]).stdout.split()
            vols = sh(["docker", "volume", "ls", "--filter", "name=w4t-e2e", "--format", "{{.Name}}"]).stdout.split()
            print("  containers left: %s, volumes left: %s" % (left or "none", vols or "none"))
    print("\n%d failed%s" % (len(FAILS), (": " + "; ".join(FAILS)) if FAILS else ""))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
