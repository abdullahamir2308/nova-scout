"""Assemble n8n/workflows/gpu-nudge.json -- workflow gpunudge01, "Turn the PC on for a while" (W4).

    python n8n/gpu_gate/build_workflow.py          # tenant/site from SCOUT_TENANT / SCOUT_SITE (amitrix / pc)

docs/CLOUD_PLAN.md section 5: when the leads waiting for the GPU pass settings.gpu_backlog_threshold (200) or the
oldest has waited more than settings.gpu_backlog_max_age_days (3), one email to the operator, at most one a day.

    Every 30 Minutes / Manual -> Config -> Load Backlog -> GPU Gate Probe -> Decide Nudge -> Nudge?
        -> Claim Nudge -> Claimed? -> Send Nudge -> Record Nudge

Claim Nudge is the at-most-once: one INSERT ... ON CONFLICT DO NOTHING on gpu_nudge_log's primary key (migration
045) that re-derives the conditions from the database; Send Nudge runs only when it returned the day's row.

gpunudge01 is in SENDING_SET (docs/tenancy.md section 6): unpublished on a standby site, and its claim also
refuses unless settings.site_state = 'active' (a missing row refuses). On the PC in PC mode it has nothing to do
-- if the PC is off, so is n8n -- so tenant amitrix does not publish it until its site is the cloud.

Output: SCOUT_BUILD_OUT/gpu-nudge.json when set (W2's build_tenant), else GPUNUDGE_OUT, else n8n/workflows/.
Identity (From) comes from the tenant's tenant.json -- never from NOVASCOUT_* or the root .env (rule T7).
"""
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
import gate  # noqa: E402
from tenants import tenant as _tenant  # noqa: E402  (gate put the repo root on sys.path)

WORKFLOW_ID = "gpunudge01"
assert WORKFLOW_ID in _tenant.SENDING_SET

PG_CRED = {"postgres": {"id": "novascoutPg01", "name": "Postgres - novascout"}}
SMTP_CRED = {"smtp": {"id": "novascoutSmtp01", "name": "SMTP - outreach mailbox"}}

# The operator's day: docker-compose's GENERIC_TIMEZONE, the zone the Daily Digest counts its day in. Only zones
# with no DST (a fixed offset is exact for those) -- the same table n8n/sendtrack/build_workflow.py accepts.
_FIXED_ZONES = {"Asia/Karachi": 300, "Asia/Kolkata": 330, "Asia/Dubai": 240, "UTC": 0, "Etc/UTC": 0}


def sender_zone(compose_path=None):
    compose_path = compose_path or COMPOSE
    with io.open(compose_path, encoding="utf-8") as fh:
        m = re.search(r"GENERIC_TIMEZONE:\s*([\w/]+)", fh.read())
    assert m, "GENERIC_TIMEZONE not found in %s" % compose_path
    assert m.group(1) in _FIXED_ZONES, "GENERIC_TIMEZONE %s has no fixed offset here" % m.group(1)
    return m.group(1), _FIXED_ZONES[m.group(1)]


def tenant_doc(tid):
    """tenant.json, validated, without load() -- load() reads the tenant's secrets, and a build reads none."""
    with io.open(os.path.join(_tenant.tenant_dir(tid), "tenant.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    _tenant.validate(doc)
    assert doc["id"] == tid
    return doc


def from_header(doc):
    name = doc["sender"]["name"].replace('"', "")
    addr = doc["mailbox"]["address"]
    assert re.fullmatch(r"[^\s@<>\"]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", addr), addr
    return '"%s" <%s>' % (name, addr)


TENANT_ID, SITE = _tenant.current()
# Rule T7 (docs/tenancy.md 8b): NOVASCOUT_COMPOSE is honoured for amitrix only, as in the sendtrack build.
COMPOSE = _tenant.legacy_env("NOVASCOUT_COMPOSE", os.path.join(REPO, "docker-compose.yml"), TENANT_ID)
TENANT = tenant_doc(TENANT_ID)
FROM_HEADER = from_header(TENANT)
ZONE, OFFSET = sender_zone()
BASE_URL = gate.ollama_base_url(SITE)

_CLK = "WITH clk AS (\n  SELECT coalesce(nullif($1, '')::timestamptz, now()) AS now\n)"
_DAY = "(clk.now AT TIME ZONE '%s')::date" % ZONE
_BACKLOG = "\n".join("  " + ln for ln in gate.BACKLOG_SQL.splitlines())

LOAD_SQL = """-- Load Backlog (gpunudge01): the leads waiting for the GPU -- the same query as the Daily Digest's
-- "waiting for the GPU" line (n8n/gpu_gate/gate.py) -- the limits, and today's nudge if any. One row always.
-- $1 now_override ('' in the shipped workflow). The day is the operator's (%(zone)s).
%(clk)s,
b AS (
%(backlog)s
)
SELECT %(day)s::text                                                     AS nudge_day,
       b.waiting, b.to_enrich, b.to_score, b.oldest_since,
       round((extract(epoch FROM clk.now - b.oldest_since) / 86400.0)::numeric, 2)::float8 AS oldest_age_days,
       %(threshold)s AS threshold,
       %(max_age)s AS max_age_days,
       coalesce((SELECT value FROM settings WHERE key = 'gpu_probe_timeout_s'), '') AS probe_timeout_s,
       coalesce((SELECT value FROM settings WHERE key = 'model_source'), '')        AS model_source,
       (SELECT value FROM settings WHERE key = 'operator_email')                    AS operator_email,
       (SELECT value FROM settings WHERE key = 'site_state')                        AS site_state,
       EXISTS (SELECT 1 FROM gpu_nudge_log g WHERE g.nudge_day = %(day)s)            AS already_nudged
  FROM clk, b;""" % {"zone": ZONE, "clk": _CLK, "backlog": _BACKLOG, "day": _DAY,
                     "threshold": gate.THRESHOLD_SQL, "max_age": gate.MAX_AGE_SQL}

CLAIM_SQL = """-- Claim Nudge (gpunudge01): THE at-most-once (migration 045). Re-derives every condition from the
-- database -- the backlog over its limit, an operator address, site_state = 'active' (missing refuses) -- and
-- inserts today's row; ON CONFLICT DO NOTHING on the primary key (the operator's day) makes a second claim the
-- same day a no-op however it is reached. Send Nudge runs only when `claimed`. One row always.
-- $1 now_override ('' in the shipped workflow).
%(clk)s,
b AS (
%(backlog)s
),
c AS (
  SELECT %(threshold)s AS threshold,
         %(max_age)s AS max_age_days,
         coalesce((SELECT value FROM settings WHERE key = 'operator_email'), '') AS notify_to,
         (SELECT value FROM settings WHERE key = 'site_state')                 AS site_state
),
w AS (
  SELECT %(day)s AS day, b.waiting, b.to_enrich, b.to_score, b.oldest_since,
         c.threshold, c.max_age_days, c.notify_to, c.site_state,
         b.waiting > c.threshold AS over,
         (b.oldest_since IS NOT NULL AND clk.now - b.oldest_since > make_interval(days => c.max_age_days)) AS old
    FROM clk, b, c
),
ins AS (
  INSERT INTO gpu_nudge_log (nudge_day, waiting, to_enrich, to_score, oldest_since, threshold, max_age_days,
                             why, notify_to)
  SELECT w.day, w.waiting, w.to_enrich, w.to_score, w.oldest_since, w.threshold, w.max_age_days,
         CASE WHEN w.over AND w.old THEN 'backlog+age' WHEN w.over THEN 'backlog' ELSE 'age' END, w.notify_to
    FROM w
   WHERE w.site_state = 'active' AND w.notify_to <> '' AND w.waiting > 0 AND (w.over OR w.old)
  ON CONFLICT (nudge_day) DO NOTHING
  RETURNING nudge_day
)
SELECT (SELECT count(*) FROM ins) = 1        AS claimed,
       (SELECT nudge_day::text FROM ins)     AS nudge_day,
       (SELECT w.day::text FROM w)           AS day;""" % {"clk": _CLK, "backlog": _BACKLOG, "day": _DAY,
                                                           "threshold": gate.THRESHOLD_SQL,
                                                           "max_age": gate.MAX_AGE_SQL}

RECORD_SQL = """-- Record Nudge (gpunudge01): what became of the email just claimed. Written once (migration 045's
-- trigger refuses a second outcome); a failed send is recorded, not retried today.
-- $1 the claimed day; $2 Send Nudge's output (nodemailer's info, or {error} -- the node continues on error)
WITH p AS (
  SELECT $1::date AS day, $2::jsonb AS r
),
ok AS (
  SELECT p.day, (p.r->>'error' IS NULL AND jsonb_typeof(p.r->'accepted') = 'array'
                 AND jsonb_array_length(p.r->'accepted') > 0) AS sent, p.r
    FROM p
)
UPDATE gpu_nudge_log g
   SET sent_at    = CASE WHEN ok.sent THEN now() END,
       send_error = CASE WHEN ok.sent THEN NULL
                         ELSE left(coalesce(ok.r->>'error', 'SMTP accepted no recipient'), 500) END
  FROM ok
 WHERE g.nudge_day = ok.day AND g.sent_at IS NULL AND g.send_error IS NULL
RETURNING g.nudge_day::text AS nudge_day, g.sent_at IS NOT NULL AS sent, g.send_error;"""


def bake(src, **subs):
    for k, v in subs.items():
        tok = "__%s__" % k
        assert tok in src, tok
        src = src.replace(tok, json.dumps(v))
    assert not re.findall(r"__[A-Z_]+__", src)
    return src


with io.open(os.path.join(HERE, "code_nudge.js"), encoding="utf-8") as fh:
    NUDGE_JS = bake(fh.read(), SENDER_ZONE=ZONE, SENDER_OFFSET=OFFSET)

# The JS reads exactly these Load Backlog columns; the SQL must produce them.
_reads = set(re.findall(r"\brow\.(\w+)", NUDGE_JS))
_load_cols = {"nudge_day", "waiting", "to_enrich", "to_score", "oldest_since", "oldest_age_days", "threshold",
              "max_age_days", "probe_timeout_s", "model_source", "operator_email", "site_state", "already_nudged"}
assert _reads <= _load_cols, "Decide Nudge reads %r, which Load Backlog does not select" % (_reads - _load_cols)
for _c in _load_cols - {"waiting", "to_enrich", "to_score", "oldest_since"}:
    assert re.search(r"\b(AS|\.)\s*%s\b" % _c, LOAD_SQL) or ("AS " + _c) in LOAD_SQL, _c


def cond(cid, expr):
    return {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
            "conditions": [{"id": cid, "leftValue": expr, "rightValue": True,
                            "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
            "combinator": "and"}


def pg(name, sql, repl, pos, notes):
    return {"parameters": {"operation": "executeQuery", "query": sql, "options": {"queryReplacement": repl}},
            "name": name, "type": "n8n-nodes-base.postgres", "typeVersion": 2.7, "position": pos,
            "credentials": PG_CRED, "notes": notes}


probe_node = next(n for n in gate.gate_nodes("nudge", PG_CRED, BASE_URL) if n["name"] == gate.PROBE)
probe_node = dict(probe_node, position=[-220, 130],
                  notes="The GPU gate's own probe (n8n/gpu_gate/code_probe.js): no nudge while Ollama answers.")

nodes = [
    {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}},
     "name": "Every 30 Minutes", "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2,
     "position": [-880, 40],
     "notes": ("Every 30 minutes, at most one email a day. Not one daily tick: n8n's day/hour schedules gate on "
               "the clock value of the last run and skip ticks on a host that sleeps (Follow-Ups, 2026-10-02).")},
    {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
     "position": [-880, 220]},
    {"parameters": {"assignments": {"assignments": [
        {"id": "nowoverride", "name": "now_override", "value": "", "type": "string"}]}, "options": {}},
     "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": [-660, 130],
     "notes": "now_override must stay empty (tests only)."},
    pg("Load Backlog", LOAD_SQL, "={{ [$json.now_override] }}", [-440, 130],
       "Leads waiting for the GPU (Enrichment's and Scoring's queues), the limits from settings with "
       "tenants/schema.json's defaults (%d leads, %d days), and whether today's nudge was already claimed."
       % (gate.DEFAULT_BACKLOG_THRESHOLD, gate.DEFAULT_BACKLOG_MAX_AGE_DAYS)),
    probe_node,
    {"parameters": {"mode": "runOnceForAllItems", "jsCode": NUDGE_JS}, "name": "Decide Nudge",
     "type": "n8n-nodes-base.code", "typeVersion": 2, "position": [0, 130],
     "notes": "Proposes only; Claim Nudge decides. `reason` says why not (within limits, GPU answering, already "
              "nudged today, not the active site, no operator address)."},
    {"parameters": {"conditions": cond("send", "={{ $json.send }}"), "options": {}}, "name": "Nudge?",
     "type": "n8n-nodes-base.if", "typeVersion": 2.2, "position": [220, 130],
     "notes": "False ends the tick."},
    pg("Claim Nudge", CLAIM_SQL, "={{ [$('Config').first().json.now_override] }}", [440, 40],
       "THE at-most-once: today's gpu_nudge_log row, inserted before the email, ON CONFLICT DO NOTHING."),
    {"parameters": {"conditions": cond("claimed", "={{ $json.claimed }}"), "options": {}}, "name": "Claimed?",
     "type": "n8n-nodes-base.if", "typeVersion": 2.2, "position": [660, 40],
     "notes": "False: another tick (or an earlier run today) already claimed it -- no email."},
    {"parameters": {"fromEmail": FROM_HEADER, "toEmail": "={{ $('Decide Nudge').first().json.notify_to }}",
                    "subject": "={{ $('Decide Nudge').first().json.subject }}", "emailFormat": "text",
                    "text": "={{ $('Decide Nudge').first().json.text }}",
                    "options": {"appendAttribution": False}},
     "name": "Send Nudge", "type": "n8n-nodes-base.emailSend", "typeVersion": 2.1, "position": [880, -40],
     "credentials": SMTP_CRED, "onError": "continueRegularOutput",
     "notes": ("To the operator's own address only (settings.operator_email), so it uses no warm-up slot. Plain "
               "text, no attribution footer (emailSend 2.1 appends one unless told not to).")},
    pg("Record Nudge", RECORD_SQL, "={{ [$('Claim Nudge').first().json.nudge_day, JSON.stringify($json)] }}",
       [1100, -40], "Sent or failed, recorded once. A failed nudge is not retried today."),
]

connections = {
    "Every 30 Minutes": {"main": [[{"node": "Config", "type": "main", "index": 0}]]},
    "Manual Trigger": {"main": [[{"node": "Config", "type": "main", "index": 0}]]},
    "Config": {"main": [[{"node": "Load Backlog", "type": "main", "index": 0}]]},
    "Load Backlog": {"main": [[{"node": gate.PROBE, "type": "main", "index": 0}]]},
    gate.PROBE: {"main": [[{"node": "Decide Nudge", "type": "main", "index": 0}]]},
    "Decide Nudge": {"main": [[{"node": "Nudge?", "type": "main", "index": 0}]]},
    "Nudge?": {"main": [[{"node": "Claim Nudge", "type": "main", "index": 0}], []]},
    "Claim Nudge": {"main": [[{"node": "Claimed?", "type": "main", "index": 0}]]},
    "Claimed?": {"main": [[{"node": "Send Nudge", "type": "main", "index": 0}], []]},
    "Send Nudge": {"main": [[{"node": "Record Nudge", "type": "main", "index": 0}]]},
}

# Guards: the email node is reachable only through Claimed?'s true branch; no `}}` truncation in expressions.
_into_send = [s for s, o in connections.items() for br in o["main"] for e in br if e["node"] == "Send Nudge"]
assert _into_send == ["Claimed?"] and connections["Claimed?"]["main"][0][0]["node"] == "Send Nudge"
for _n in nodes:
    for _k, _v in _n["parameters"].items():
        if isinstance(_v, str) and _v.startswith("={{"):
            assert _v.count("}}") == 1 and _v.endswith("}}"), (_n["name"], _k)
    if _n["type"] == "n8n-nodes-base.scheduleTrigger":
        for _iv in _n["parameters"]["rule"]["interval"]:
            assert _iv["field"] == "minutes" and not any(k.startswith("triggerAt") for k in _iv), _iv

workflow = {"id": WORKFLOW_ID, "name": "GPU Nudge", "nodes": nodes, "connections": connections, "active": False,
            "settings": {"executionOrder": "v1"}, "pinData": {}}

if os.environ.get("SCOUT_BUILD_OUT"):
    OUT = os.path.join(os.environ["SCOUT_BUILD_OUT"], "gpu-nudge.json")
else:
    OUT = os.environ.get("GPUNUDGE_OUT", os.path.join(HERE, "..", "workflows", "gpu-nudge.json"))
if (TENANT_ID, SITE) != ("amitrix", "pc") and not (os.environ.get("SCOUT_BUILD_OUT") or os.environ.get("GPUNUDGE_OUT")):
    raise SystemExit("tenant %s / site %s: set SCOUT_BUILD_OUT -- only amitrix on pc writes n8n/workflows/ "
                     "(docs/tenancy.md section 8b)" % (TENANT_ID, SITE))

os.makedirs(os.path.dirname(os.path.abspath(OUT)), exist_ok=True)
with io.open(OUT, "w", encoding="utf-8", newline="\n") as fh:
    json.dump(workflow, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
print("wrote", os.path.abspath(OUT))
print("  tenant %s, site %s, Ollama %s, day in %s, From %s" % (TENANT_ID, SITE, BASE_URL, ZONE, FROM_HEADER))
