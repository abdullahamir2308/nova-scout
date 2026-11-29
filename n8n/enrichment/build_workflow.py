"""Assemble n8n/workflows/enrichment.json from the tested Code-node sources.

Generating the workflow rather than hand-editing it keeps the JS that was tested
standalone byte-identical to the JS that ships inside the workflow.
"""
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# --- tenancy (W2, docs/tenancy.md section 8b) ---------------------------------------------------------------
# The tenant and site this build is for: SCOUT_TENANT / SCOUT_SITE, default amitrix on pc (n8n/workflows/,
# byte-identical to before tenancy). For any other tenant nothing NOVASCOUT_* is read (rule T7) and the output
# goes to SCOUT_BUILD_OUT.
import sys  # noqa: E402
_root = next((d for d in [os.path.join(HERE, "..", ".."), os.environ.get("SCOUT_REPO", "")]
              + [os.path.join(os.getcwd(), *[".."] * _i) for _i in range(6)]
              if d and os.path.isfile(os.path.join(d, "tenants", "tenant.py"))), None)
if _root is None:  # a drift test may run a copy of this stage outside the repo; its cwd is inside it
    raise SystemExit("tenants/tenant.py not found next to this stage or above the working directory "
                     "(set SCOUT_REPO to the repo root)")
sys.path.append(os.path.abspath(_root))
from tenants import tenant as _tenant  # noqa: E402
TENANT_ID, SITE, TENANT = _tenant.build_target()
OUT = _tenant.build_out_file(TENANT_ID, SITE, "enrichment.json", os.environ.get("ENRICHMENT_OUT"), os.path.join(HERE, "..", "workflows"))
# The site's Ollama (docs/tenancy.md section 7): pc/sim http://host.docker.internal:11434, cloud the PC over
# WireGuard.
OLLAMA_URL = _tenant.ollama_base_url(SITE) + "/api/generate"
# --- end tenancy ------------------------------------------------------------------------------------------
# --- W4 GPU gate (n8n/gpu_gate/gate.py; docs/CLOUD_PLAN.md section 5) -------------------------------------
# Next to this stage, or -- for a test that builds a copy of this directory in a temp dir -- under the
# directory the build was started from.
sys.path.insert(0, next(d for d in (os.path.join(HERE, "..", "gpu_gate"), os.path.join(os.getcwd(), "..", "gpu_gate"),
                                    os.path.join(os.getcwd(), "n8n", "gpu_gate"))
                        if os.path.isfile(os.path.join(d, "gate.py"))))
import gate as gpu_gate  # noqa: E402
# --- end W4 -------------------------------------------------------------------------------------------------


def js(name):
    with io.open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return fh.read()


PG_CRED = {"postgres": {"id": "novascoutPg01", "name": "Postgres - novascout"}}

# The LOCKED therapeutic-area taxonomy (Master Ref Section 9, Workflow 3).
#
# NovaScout_MasterRef.md is the single source of truth: the list is PARSED out
# of the spec at build time rather than copied here, so expanding the taxonomy
# is a one-place edit to the doc and this generator just follows. There is no
# second copy to forget.
#
# It ships below as a JSON-schema `enum`, which is what actually constrains the
# model: grammar-constrained generation cannot emit a value outside this list,
# so the drift (cardiology/cardiovascular, singular/plural) and the industry-term
# leakage (medtech, pharma) are impossible by construction rather than by prompt
# discipline. code_normalise.js needs its own copy (an n8n Code node cannot
# import) and is checked against this one -- see _assert_areas_match_normaliser.
MASTER_REF = _tenant.legacy_env(
    "NOVASCOUT_MASTER_REF", os.path.join(HERE, "..", "..", "NovaScout_MasterRef.md"), TENANT_ID
)


def load_therapeutic_areas(path=None):
    """Parse the locked enum out of the Master Ref's taxonomy section.

    Anchored on the section heading rather than on "the first fenced block", so
    an unrelated code block added elsewhere in the doc cannot silently become
    the taxonomy. A formatting change that breaks this parse fails the build,
    which is the intended behaviour: a loud failure beats a silently stale enum.
    """
    path = path or MASTER_REF
    with io.open(path, encoding="utf-8") as fh:
        doc = fh.read()
    anchor = re.search(r"\*\*Therapeutic area taxonomy[^\n]*\*\*", doc)
    if not anchor:
        raise AssertionError(
            "taxonomy section not found in %s -- expected a line containing "
            "'**Therapeutic area taxonomy ...**'" % path
        )
    block = re.search(r"\n```\n(.*?)\n```", doc[anchor.end():], re.S)
    if not block:
        raise AssertionError("no fenced list follows the taxonomy heading in %s" % path)
    areas = [ln.strip() for ln in block.group(1).splitlines() if ln.strip()]
    if len(areas) < 2:
        raise AssertionError("taxonomy in %s looks empty: %r" % (path, areas))
    if len(set(areas)) != len(areas):
        raise AssertionError("taxonomy in %s contains duplicates: %r" % (path, areas))
    return areas


THERAPEUTIC_AREAS = load_therapeutic_areas()

# Section 9, Workflow 3's disqualifier "Not a CRO, site or SMO" names the closed
# list; parse it so the schema, the normaliser and the doc cannot drift apart.
_ct = re.search(r"classifies `company_type` as exactly one of ((?:`[A-Za-z]+`(?:, | or )?)+)",
                io.open(MASTER_REF, encoding="utf-8").read())
assert _ct, "Section 9's 'classifies `company_type` as exactly one of ...' sentence not found"
COMPANY_TYPES = re.findall(r"`([A-Za-z]+)`", _ct.group(1))
assert COMPANY_TYPES == ["CRO", "site", "SMO", "other", "unclear"], COMPANY_TYPES
_norm_ct = re.search(r"const COMPANY_TYPES = \[(.*?)\];", js("code_normalise.js"), re.S)
assert _norm_ct and re.findall(r"'([^']*)'", _norm_ct.group(1)) == COMPANY_TYPES, \
    "code_normalise.js COMPANY_TYPES differs from Section 9's list"

# The extraction schema. Passed to Ollama as `format`, which constrains
# generation with a grammar -- this is what makes the output parseable, not
# prompt discipline. Section 3: "always use Ollama's format: json with an
# explicit schema for extraction and scoring nodes. Never parse free text."
SCHEMA = {
    "type": "object",
    "properties": {
        # Since 2026-10-09 a closed enum (Section 9, Workflow 3: "not a CRO, site
        # or SMO"), so the grammar enforces it the way it does the taxonomy. It
        # replaces the old `is_cro` boolean, which could not say "research site".
        "company_type": {"type": "string", "enum": COMPANY_TYPES},
        "therapeutic_areas": {
            "type": "array",
            "items": {"type": "string", "enum": THERAPEUTIC_AREAS},
        },
        "phases": {"type": "array", "items": {"type": "string"}},
        "founder_name": {"type": ["string", "null"]},
        "founder_title": {"type": ["string", "null"]},
        "employee_estimate": {"type": ["integer", "null"]},
        "city": {"type": ["string", "null"]},
        "site_quality_notes": {"type": "string"},
    },
    "required": [
        "company_type", "therapeutic_areas", "phases",
        "founder_name", "founder_title", "employee_estimate", "city",
        "site_quality_notes",
    ],
}

def _assert_areas_match_normaliser():
    """code_normalise.js must carry the same taxonomy the Master Ref locks.

    An n8n Code node cannot import a shared module, so that one duplicate copy
    is unavoidable -- silent divergence from the spec is not. Fail the build
    rather than ship a normaliser that drops values the schema still allows (or
    vice versa). When this fires, the fix is to update the JS to match the doc,
    never to edit the doc to match the JS."""
    m = re.search(r"const THERAPEUTIC_AREAS = \[(.*?)\];", js("code_normalise.js"), re.S)
    assert m, "THERAPEUTIC_AREAS array not found in code_normalise.js"
    found = re.findall(r"'([^']*)'", m.group(1))
    assert found == THERAPEUTIC_AREAS, (
        "therapeutic-area taxonomy drifted between the Master Ref and "
        "code_normalise.js:\n  doc (%s): %r\n  js:  %r"
        % (os.path.basename(MASTER_REF), THERAPEUTIC_AREAS, found)
    )


_assert_areas_match_normaliser()

# The schema is pretty-printed on purpose. A compact json.dumps emits runs like
# `{"type": "string"}}`, and the `}}` inside closes the surrounding n8n {{ }}
# expression early -- the node then fails with a bare "invalid syntax".
# Indenting puts every closing brace on its own line so `}}` never occurs.
_schema_js = json.dumps(SCHEMA, indent=2).replace("\n", "\n  ")

# One model, one context size and one keep-alive for every Ollama call in the
# pipeline (Enrichment and Scoring): a call that differs in model tag or num_ctx
# makes Ollama load a second copy or reload the runner. keep_alive 5m (operator
# decision 2026-10-30): the model unloads after 5 idle minutes instead of holding
# its VRAM and host commit forever. A request's keep_alive overrides the server's
# OLLAMA_KEEP_ALIVE. n8n/scoring/test_ollama_calls.py checks both shipped
# workflows agree.
OLLAMA_MODEL = "qwen3.5:9b"
OLLAMA_NUM_CTX = 16384
OLLAMA_KEEP_ALIVE = "5m"

OLLAMA_BODY = (
    "={{ JSON.stringify({\n"
    "  model: '" + OLLAMA_MODEL + "',\n"
    "  keep_alive: '" + OLLAMA_KEEP_ALIVE + "',\n"
    "  system: $json.system_prompt,\n"
    "  prompt: $json.prompt,\n"
    "  stream: false,\n"
    "  think: false,\n"
    "  format: " + _schema_js + ",\n"
    "  options: { temperature: 0.1, presence_penalty: 0, num_ctx: " + str(OLLAMA_NUM_CTX) + ", num_predict: 1024 }\n"
    "}) }}"
)

# Guard the above: the only `}}` allowed is the expression terminator itself.
assert OLLAMA_BODY.count("}}") == 1 and OLLAMA_BODY.endswith("}}"), \
    "schema JSON reintroduced a `}}` that would truncate the n8n expression"
assert "{{" not in OLLAMA_BODY[2:], "unexpected `{{` inside the expression body"

WRITE_SQL = """-- Insert the enrichment and advance the lead in ONE statement, so a crash
-- between the two cannot leave a lead enriched-but-still-queued (or worse,
-- advanced with no enrichment row). Re-running the batch is then safe.
--
-- The write is an UPSERT keyed on the enrichments_lead_id_key unique
-- constraint (migration 002). A lead put back on the queue is re-extracted
-- over its previous row instead of gaining a second one -- re-processing is
-- safe by construction, not by remembering to clean up first.
WITH payload AS (
  SELECT $1::jsonb AS p
), ins AS (
  INSERT INTO enrichments (
    lead_id, therapeutic_areas, phases, founder_name, founder_linkedin,
    employee_estimate, has_chatbot, chatbot_vendor, site_quality_notes, raw_extraction
  )
  SELECT
    (p->>'lead_id')::bigint,
    ARRAY(SELECT jsonb_array_elements_text(p->'therapeutic_areas')),
    ARRAY(SELECT jsonb_array_elements_text(p->'phases')),
    p->>'founder_name',
    p->>'founder_linkedin',
    (p->>'employee_estimate')::int,
    COALESCE((p->>'has_chatbot')::boolean, false),
    p->>'chatbot_vendor',
    p->>'site_quality_notes',
    p->'raw_extraction'
  FROM payload
  ON CONFLICT (lead_id) DO UPDATE SET
    therapeutic_areas  = EXCLUDED.therapeutic_areas,
    phases             = EXCLUDED.phases,
    founder_name       = EXCLUDED.founder_name,
    founder_linkedin   = EXCLUDED.founder_linkedin,
    employee_estimate  = EXCLUDED.employee_estimate,
    has_chatbot        = EXCLUDED.has_chatbot,
    chatbot_vendor     = EXCLUDED.chatbot_vendor,
    site_quality_notes = EXCLUDED.site_quality_notes,
    raw_extraction     = EXCLUDED.raw_extraction,
    -- Refreshed so enriched_at always dates the extraction actually stored.
    enriched_at        = now()
  RETURNING lead_id
)
UPDATE leads
   SET status = 'enriched', updated_at = now()
 WHERE id = (SELECT lead_id FROM ins)
   AND status = 'ingested'
RETURNING id AS lead_id, domain, status;"""

nodes = [
    {
        "parameters": {
            "rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}
        },
        "name": "Every 30 Minutes",
        "type": "n8n-nodes-base.scheduleTrigger",
        "typeVersion": 1.2,
        "position": [-620, 40],
        "notes": "Section 9 Workflow 2: cron every 30 min. Queue-driven, so a missed run just means the next one catches up (build rule 4).",
    },
    {
        "parameters": {},
        "name": "Manual Trigger",
        "type": "n8n-nodes-base.manualTrigger",
        "typeVersion": 1,
        "position": [-620, 220],
    },
    {
        "parameters": {
            "assignments": {
                "assignments": [
                    {
                        "id": "batchsize",
                        "name": "batch_size",
                        "value": 10,
                        "type": "number",
                    }
                ]
            },
            "options": {},
        },
        "name": "Config",
        "type": "n8n-nodes-base.set",
        "typeVersion": 3.4,
        "position": [-400, 130],
        "notes": "Batch of 10 per Section 9. Bounded batch (build rule 5) -- the GPU is serial, and OLLAMA_NUM_PARALLEL=1. Lower this to test against a few leads first.",
    },
    {
        "parameters": {
            "operation": "executeQuery",
            "query": "SELECT id, domain, company_name, country\n  FROM leads\n WHERE status = 'ingested'\n ORDER BY id\n LIMIT $1;",
            "options": {"queryReplacement": "={{ [$json.batch_size] }}"},
        },
        "name": "Get Ingested Batch",
        "type": "n8n-nodes-base.postgres",
        "typeVersion": 2.7,
        "position": [-180, 130],
        "credentials": PG_CRED,
        "notes": "Oldest-first queue read, exactly as the idempotency rule in Section 7 requires. Query parameters are passed as an array so a value containing a comma is never split.",
        "alwaysOutputData": False,
    },
    {
        "parameters": {"jsCode": js("code_fetch.js")},
        "name": "Fetch Site Pages",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [40, 130],
        "notes": "Fetches the homepage first and only then subpages, so a dead domain costs 1 request instead of 4 (measured: a dead host burned 4x the timeout before this change). Chatbot detection and LinkedIn harvesting are regex here, never an LLM call (build rule 3).",
    },
    {
        "parameters": {
            "conditions": {
                "options": {
                    "caseSensitive": True,
                    "leftValue": "",
                    "typeValidation": "strict",
                    "version": 2,
                },
                "conditions": [
                    {
                        "id": "fetchok",
                        "leftValue": "={{ $json.fetch_ok }}",
                        "rightValue": True,
                        "operator": {"type": "boolean", "operation": "true", "singleValue": True},
                    },
                    {
                        "id": "hastext",
                        "leftValue": "={{ $json.text_too_thin }}",
                        "rightValue": False,
                        "operator": {"type": "boolean", "operation": "false", "singleValue": True},
                    },
                ],
                "combinator": "and",
            },
            "options": {},
        },
        "name": "Has Usable Content?",
        "type": "n8n-nodes-base.if",
        "typeVersion": 2.2,
        "position": [260, 130],
        "notes": "Never send an unreachable or JS-shell site to the model. Section 9 Workflow 4 records why: small models fabricate when under-informed, so an empty page must produce an explicit failure row, not an invented one.",
    },
    {
        "parameters": {
            "method": "POST",
            "url": OLLAMA_URL,
            "sendBody": True,
            "specifyBody": "json",
            "jsonBody": OLLAMA_BODY,
            "options": {
                "timeout": 300000,
                "batching": {"batch": {"batchSize": 1, "batchInterval": 0}},
            },
        },
        "name": "Ollama Extract",
        "type": "n8n-nodes-base.httpRequest",
        "typeVersion": 4.2,
        "position": [520, 20],
        "onError": "continueRegularOutput",
        "retryOnFail": True,
        "maxTries": 2,
        "waitBetweenTries": 2000,
        "notes": (
            "Uses /api/generate, NOT /api/chat. Measured on Ollama 0.30.10 + qwen3.5:9b: "
            "on /api/chat, `think:false` silently disables `format` grammar enforcement and the "
            "model answers in prose; keeping thinking on to get valid JSON costs 30-50s/lead. "
            "/api/generate honours `think:false` AND the schema together -- same output in ~5s.\n\n"
            "Section 3 gotchas, all three applied here: presence_penalty 0 and temperature 0.1 "
            "(the model ships with presence_penalty 1.5, which silently drops copied values such as "
            "LinkedIn URLs); num_ctx 16384 (never the 262K native window); think:false, verified "
            "against this build rather than assumed.\n\n"
            "batchSize 1 keeps calls serial to match OLLAMA_NUM_PARALLEL=1."
        ),
    },
    {
        "parameters": {"mode": "runOnceForEachItem", "jsCode": js("code_normalise.js")},
        "name": "Normalise Extraction",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [740, 20],
        "notes": "Coerces types, canonicalises phase labels, and resolves founder_linkedin by matching the founder name against the regex-harvested candidate URLs -- deterministic, so it does not vary between runs the way the model's own URL copying did.",
    },
    {
        "parameters": {
            "conditions": {
                "options": {
                    "caseSensitive": True,
                    "leftValue": "",
                    "typeValidation": "strict",
                    "version": 2,
                },
                "conditions": [
                    {
                        "id": "writable",
                        "leftValue": "={{ $json.write }}",
                        "rightValue": True,
                        "operator": {"type": "boolean", "operation": "true", "singleValue": True},
                    }
                ],
                "combinator": "and",
            },
            "options": {},
        },
        "name": "Drop Failed Calls",
        "type": "n8n-nodes-base.filter",
        "typeVersion": 2.2,
        "position": [870, 20],
        "notes": (
            "If Ollama itself did not answer (down, timeout, 5xx) the lead is dropped here and "
            "stays 'ingested', so the next cron run simply retries it. Without this, an Ollama "
            "outage would advance the entire queue to 'enriched' carrying failure markers and "
            "need a manual SQL reset -- which is exactly what happened during this build when a "
            "malformed expression made every call fail. A response that arrived but would not "
            "parse is NOT dropped: it advances with a marker so one bad lead cannot block the queue."
        ),
    },
    {
        "parameters": {"mode": "runOnceForEachItem", "jsCode": js("code_nocontent.js")},
        "name": "Record No Content",
        "type": "n8n-nodes-base.code",
        "typeVersion": 2,
        "position": [520, 260],
        "notes": "Keeps unreachable / empty sites moving out of the queue with an explicit marker for Workflow 3, instead of leaving them to be retried every 30 minutes forever.",
    },
    {
        "parameters": {
            "operation": "executeQuery",
            "query": WRITE_SQL,
            "options": {"queryReplacement": "={{ [JSON.stringify($json.payload)] }}"},
        },
        "name": "Write Enrichment & Advance",
        "type": "n8n-nodes-base.postgres",
        "typeVersion": 2.7,
        "position": [1120, 130],
        "credentials": PG_CRED,
        "notes": "The whole payload goes in as one jsonb parameter, so text[] columns, unicode and embedded commas are all handled by Postgres rather than by string splicing. The AND status='ingested' guard makes a concurrent or repeated run a no-op instead of a double insert.",
    },
]

# --- Guard: the schedule cannot depend on the host being up at one moment ----
#
# Section 7's idempotency rule: "the host machine will be off some of the time.
# No workflow may assume its schedule fired." Two ways to break it, both of
# which this stage is one edit away from:
#
#   a fixed slot        `days`/1 + triggerAtHour compiles to one cron a day at
#                       that hour and nothing else. Ingestion was set that way
#                       (23:00 Asia/Karachi) and on a laptop that is off at
#                       night it mostly never fired at all.
#   a clock-value gate  n8n 2.35.7's recurrenceCheck gates an hours, days or
#                       weeks interval above 1 on the CLOCK VALUE of the last
#                       run -- (hour - lastHour + 24) % 24 >= N -- kept across
#                       restarts in staticData. Follow-Ups' "Every 6 Hours"
#                       stored hour 0 and skipped its only tick in nine days,
#                       at 00:00 PKT on 2026-10-02, with leads due.
#
# Minutes are counted on absolute elapsed minutes in that function, so a
# minutes interval is safe.
for _n in nodes:
    if _n["type"] != "n8n-nodes-base.scheduleTrigger":
        continue
    for _iv in _n["parameters"]["rule"]["interval"]:
        for _pin in ("triggerAtHour", "triggerAtDay", "triggerAtDayOfMonth", "triggerAtMinute"):
            assert _pin not in _iv, (
                "%s: schedule %r pins %s, so it has one moment to fire in. Section 7: 'No "
                "workflow may assume its schedule fired.'" % (_n["name"], _iv, _pin))
        _field = _iv.get("field")
        assert not (_field in ("hours", "days", "weeks") and int(_iv.get(_field + "Interval", 1)) > 1), (
            "%s: schedule %r enters n8n's recurrenceCheck on a clock value (hour of day, day of "
            "year), not elapsed time -- on a host that sleeps, a due tick is silently skipped "
            "(Follow-Ups, 2026-10-02). Use a minutes interval, or an interval of 1."
            % (_n["name"], _iv))


connections = {
    "Every 30 Minutes": {"main": [[{"node": "Config", "type": "main", "index": 0}]]},
    "Manual Trigger": {"main": [[{"node": "Config", "type": "main", "index": 0}]]},
    "Config": {"main": [[{"node": "Get Ingested Batch", "type": "main", "index": 0}]]},
    "Get Ingested Batch": {"main": [[{"node": "Fetch Site Pages", "type": "main", "index": 0}]]},
    "Fetch Site Pages": {"main": [[{"node": "Has Usable Content?", "type": "main", "index": 0}]]},
    "Has Usable Content?": {
        "main": [
            [{"node": "Ollama Extract", "type": "main", "index": 0}],
            [{"node": "Record No Content", "type": "main", "index": 0}],
        ]
    },
    "Ollama Extract": {"main": [[{"node": "Normalise Extraction", "type": "main", "index": 0}]]},
    "Normalise Extraction": {"main": [[{"node": "Drop Failed Calls", "type": "main", "index": 0}]]},
    "Drop Failed Calls": {"main": [[{"node": "Write Enrichment & Advance", "type": "main", "index": 0}]]},
    "Record No Content": {"main": [[{"node": "Write Enrichment & Advance", "type": "main", "index": 0}]]},
}

# --- W4 GPU gate: before the batch is read, Ollama must answer GET /api/version within
# settings.gpu_probe_timeout_s (default 3 s). If it does not, the batch is skipped: no lead leaves 'ingested',
# the execution ends successfully, nothing retries (docs/CLOUD_PLAN.md section 5). ----------------------------
gpu_gate.splice(nodes, connections, before="Config", stage="enrichment", pg_cred=PG_CRED, site=SITE)
# --- end W4 -------------------------------------------------------------------------------------------------

workflow = {
    "id": "enrichment01",
    "name": "Enrichment",
    "nodes": nodes,
    "connections": connections,
    "active": False,
    "settings": {"executionOrder": "v1"},
    "pinData": {},
}

os.makedirs(os.path.dirname(OUT), exist_ok=True)
with io.open(OUT, "w", encoding="utf-8", newline="\n") as fh:
    json.dump(workflow, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
print("wrote", os.path.abspath(OUT))
