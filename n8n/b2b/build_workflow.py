"""Build a `market: b2b` tenant's workflows (docs/tenancy.md section 8b).

    SCOUT_TENANT=<id> SCOUT_SITE=<site> SCOUT_BUILD_OUT=<dir> python n8n/b2b/build_workflow.py

Writes, into SCOUT_BUILD_OUT (default build/<site>/<id>/workflows/):
    ingestion-csv.json        ingestCsv01        one lane per `csv` lead source
    ingestion-overture.json   ingestOverture01   when the tenant has an `overture` lead source
    enrichment.json           enrichment01       b2b extraction, the tenant's ICP in the prompt
    scoring.json              scoring0001        ICP fit decided by the model; a lead that does not fit is dropped
    drafting.json             drafting0001       the b2b first touch (code_b2b_template.js), no model
and, next to that directory, code_b2b_template.baked.js -- the template the sendtrack build embeds for this
tenant's follow-ups.

With no SCOUT_TENANT (run_tests.py runs every builder that way) the tenant is `amitrix`, market clinical:
nothing is built, nothing is written, exit 0. This builder never writes n8n/workflows/.

Rule T7: no NOVASCOUT_* variable and no root .env is read here -- the tenant's own tenant.json only.
"""
import copy
import io
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import b2b_build as B  # noqa: E402

tenantlib = B.tenantlib

# ---------------------------------------------------------------------------------------------------------
# small node helpers
# ---------------------------------------------------------------------------------------------------------


def schedule(name="Every 30 Minutes", pos=(-900, 40)):
    # Minutes, never a fixed slot or an hours/days interval above 1 (Master Ref Section 7; the clinical
    # builders' guard, asserted below too).
    return {"parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 30}]}},
            "name": name, "type": "n8n-nodes-base.scheduleTrigger", "typeVersion": 1.2, "position": list(pos)}


def manual(pos=(-900, 220)):
    return {"parameters": {}, "name": "Manual Trigger", "type": "n8n-nodes-base.manualTrigger", "typeVersion": 1,
            "position": list(pos)}


def config(batch, pos):
    return {"parameters": {"assignments": {"assignments": [
        {"id": "batchsize", "name": "batch_size", "value": batch, "type": "number"}]}, "options": {}},
        "name": "Config", "type": "n8n-nodes-base.set", "typeVersion": 3.4, "position": list(pos)}


def pg(name, sql, param, pos, notes, **extra):
    n = {"parameters": {"operation": "executeQuery", "query": sql, "options": {"queryReplacement": param}},
         "name": name, "type": "n8n-nodes-base.postgres", "typeVersion": 2.7, "position": list(pos),
         "credentials": B.PG_CRED, "notes": notes}
    n.update(extra)
    return n


def code(name, src, pos, notes, mode="runOnceForEachItem"):
    return {"parameters": {"mode": mode, "jsCode": src}, "name": name, "type": "n8n-nodes-base.code",
            "typeVersion": 2, "position": list(pos), "notes": notes}


def condition(cid, expr):
    return {"options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
            "conditions": [{"id": cid, "leftValue": expr, "rightValue": True,
                            "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
            "combinator": "and"}


def if_node(name, cid, expr, pos, notes):
    return {"parameters": {"conditions": condition(cid, expr), "options": {}}, "name": name,
            "type": "n8n-nodes-base.if", "typeVersion": 2.2, "position": list(pos), "notes": notes}


def filter_node(name, cid, expr, pos, notes):
    return {"parameters": {"conditions": condition(cid, expr), "options": {}}, "name": name,
            "type": "n8n-nodes-base.filter", "typeVersion": 2.2, "position": list(pos), "notes": notes}


def edge(*targets):
    return {"main": [[{"node": t, "type": "main", "index": 0}] if t else [] for t in targets]}


def ollama_node(name, schema, url, temperature, num_predict, pos, notes):
    o = B.ollama_settings()
    # Pretty-printed so `}}` never occurs inside the n8n {{ }} expression (it would truncate it).
    schema_js = json.dumps(schema, indent=2).replace("\n", "\n  ")
    body = ("={{ JSON.stringify({\n"
            "  model: '" + o["model"] + "',\n"
            "  keep_alive: '" + o["keep_alive"] + "',\n"
            "  system: $json.system_prompt,\n"
            "  prompt: $json.prompt,\n"
            "  stream: false,\n"
            "  think: false,\n"
            "  format: " + schema_js + ",\n"
            "  options: { temperature: " + str(temperature) + ", presence_penalty: 0, num_ctx: "
            + str(o["num_ctx"]) + ", num_predict: " + str(num_predict) + " }\n"
            "}) }}")
    assert body.count("}}") == 1 and body.endswith("}}"), "a `}}` inside the Ollama body would truncate it"
    assert "{{" not in body[2:], "unexpected `{{` inside the Ollama body"
    return {"parameters": {"method": "POST", "url": url, "sendBody": True, "specifyBody": "json", "jsonBody": body,
                           "options": {"timeout": 300000, "batching": {"batch": {"batchSize": 1, "batchInterval": 0}}}},
            "name": name, "type": "n8n-nodes-base.httpRequest", "typeVersion": 4.2, "position": list(pos),
            "onError": "continueRegularOutput", "retryOnFail": True, "maxTries": 2, "waitBetweenTries": 2000,
            "notes": notes}


# =========================================================================================================
# W4 GPU GATE HOOK -- W7 wires n8n/gpu_gate/gate.py here (docs/tenancy.md section 8b, CLOUD_PLAN section 5).
# gate.py "returns the nodes and connections to put in front of an Ollama call". Every b2b Ollama call is
# routed through this one function, with the node that feeds the call and the call itself; today it
# changes nothing. W7: replace the body with gate.py's nodes spliced between `feeder` and `ollama`.
# =========================================================================================================
def gpu_gate_hook(nodes, connections, feeder, ollama, tenant_ctx):
    """W7: W4's gate, spliced where the clinical stages put it -- in front of the first node after the schedule
    trigger, so a run with the PC's GPU unreachable ends before any batch is read (leads stay queued, success, no
    retry loop; CLOUD_PLAN section 5). `feeder`/`ollama` name the call it protects; the stage follows from it.
    The site is the build's (tenants.tenant.current()), the same one tenant_ctx["ollama_url"] came from."""
    sys.path.insert(0, os.path.join(HERE, "..", "gpu_gate"))
    import gate  # noqa: E402
    stage = {"Ollama Extract": "enrichment", "Ollama Fit": "scoring"}[ollama]
    names = {n["name"] for n in nodes}
    assert feeder in names and ollama in names, (feeder, ollama)
    triggers = [n["name"] for n in nodes if n["type"] == "n8n-nodes-base.scheduleTrigger"]
    assert len(triggers) == 1, "%s: expected one schedule trigger, found %r" % (stage, triggers)
    first = [e["node"] for branch in connections[triggers[0]]["main"] for e in branch]
    assert len(first) == 1, "%s: the trigger feeds %r, expected one node" % (stage, first)
    assert tenant_ctx["ollama_url"] == gate.ollama_endpoint("/api/generate"), \
        "the gate would probe a different Ollama than the stage calls"
    gate.splice(nodes, connections, before=first[0], stage=stage, pg_cred=B.PG_CRED)
    return nodes, connections
# ============================================ end of the W4 hook =========================================


def workflow(wid, name, nodes, connections):
    names = {n["name"] for n in nodes}
    assert len(names) == len(nodes), "duplicate node names in %s" % wid
    for src, outs in connections.items():
        assert src in names, "%s: connection from unknown node %r" % (wid, src)
        for branch in outs["main"]:
            for e in branch:
                assert e["node"] in names, "%s: connection to unknown node %r" % (wid, e["node"])
    for n in nodes:
        if n["type"] == "n8n-nodes-base.scheduleTrigger":
            for iv in n["parameters"]["rule"]["interval"]:
                assert iv.get("field") == "minutes" and not any(k.startswith("triggerAt") for k in iv), (
                    "%s: a schedule must be a minutes interval (Master Ref Section 7)" % wid)
        if n["type"] == "n8n-nodes-base.code":
            for ref in __import__("re").findall(r"\$\('([^']+)'\)", n["parameters"]["jsCode"]):
                assert ref in names, "%s: %s reads $('%s'), which is not a node here" % (wid, n["name"], ref)
            assert "__" not in __import__("re").sub(r"//.*", "", n["parameters"]["jsCode"]).replace("__proto__", ""), (
                "%s: %s still has a build placeholder" % (wid, n["name"]))
    return {"id": wid, "name": name, "nodes": nodes, "connections": connections, "active": False,
            "settings": {"executionOrder": "v1"}, "pinData": {}}


# =========================================================================================================
# Ingestion (CSV and Overture): one SQL statement per file version
# =========================================================================================================

CHECK_SQL = """-- Has this version of the lead file been ingested? (b2b_ingest_log, migration 050) One row, always.
SELECT $1::text AS fingerprint,
       NOT EXISTS (SELECT 1 FROM b2b_ingest_log g WHERE g.fingerprint = $1) AS is_new;"""

# Everything the file changes, in ONE statement (one snapshot, one transaction): the leads, their source
# facts, a client-supplied contact, every row's verdict in b2b_staging, and the ingest record -- so a crash
# can never leave a file half-ingested or recorded as ingested when it was not. Re-running it with the same
# payload is a no-op (the fingerprint guard), and it never sets `status` on an existing lead.
INGEST_SQL = """WITH p AS (
  SELECT $1::jsonb AS p
), fresh AS (
  SELECT NOT EXISTS (SELECT 1 FROM b2b_ingest_log g WHERE g.fingerprint = (SELECT p->>'fingerprint' FROM p)) AS ok
), before AS (
  SELECT count(*)::int AS n FROM leads
), r AS (
  SELECT x->>'domain' AS domain, x->>'company_name' AS company_name, x->>'country' AS country,
         x->>'city' AS city, x->>'category' AS category,
         x->>'contact_name' AS contact_name, x->>'contact_email' AS contact_email, x->>'contact_title' AS contact_title,
         x->>'overture_id' AS overture_id,
         coalesce(ARRAY(SELECT jsonb_array_elements_text(x->'licences')), '{}') AS licences,
         EXISTS (SELECT 1 FROM blocklist b
                  WHERE lower(x->>'domain') = b.domain OR lower(x->>'domain') LIKE '%.' || b.domain) AS blocked
    FROM p, jsonb_array_elements(p.p->'rows') x
   WHERE (SELECT ok FROM fresh)
), up AS (
  INSERT INTO leads (domain, company_name, country, source, status)
  SELECT r.domain, r.company_name, r.country, (SELECT p->>'source' FROM p), 'ingested' FROM r WHERE NOT r.blocked
  ON CONFLICT (domain) DO UPDATE SET
    company_name = EXCLUDED.company_name,
    country = EXCLUDED.country,
    updated_at = now()
   -- Only a lead this source wrote: a lead from anywhere else is never touched.
   WHERE leads.source = EXCLUDED.source
  RETURNING id, domain, (xmax = 0) AS inserted
), src AS (
  INSERT INTO b2b_lead_sources (lead_id, source, city, category, overture_id, overture_licences, fingerprint)
  SELECT up.id, (SELECT p->>'source' FROM p), r.city, r.category, r.overture_id, r.licences,
         (SELECT p->>'fingerprint' FROM p)
    FROM up JOIN r ON r.domain = up.domain
  ON CONFLICT (lead_id) DO UPDATE SET
    city = EXCLUDED.city, category = EXCLUDED.category, overture_id = EXCLUDED.overture_id,
    overture_licences = EXCLUDED.overture_licences, fingerprint = EXCLUDED.fingerprint, last_seen_at = now()
  RETURNING lead_id
), con AS (
  -- A contact the client supplied, on the account's own domain (checked in Prepare CSV): verified, because
  -- the client vouches for its own target list. Never over a contact the lead already has.
  INSERT INTO contacts (lead_id, name, title, email, verified)
  SELECT up.id, r.contact_name, r.contact_title, r.contact_email, true
    FROM up JOIN r ON r.domain = up.domain
   WHERE r.contact_email IS NOT NULL
  ON CONFLICT (lead_id) DO NOTHING
  RETURNING lead_id
), stg AS (
  INSERT INTO b2b_staging (fingerprint, row_no, source, raw, domain, company_name, country, city, category,
                           contact_name, contact_email, contact_title, valid, reject_reason, contact_status, lead_id)
  SELECT (SELECT p->>'fingerprint' FROM p), (s->>'row_no')::int, (SELECT p->>'source' FROM p),
         coalesce(s->'raw', '{}'::jsonb), s->>'domain', s->>'company_name', s->>'country', s->>'city',
         s->>'category', s->>'contact_name', s->>'contact_email', s->>'contact_title',
         coalesce((s->>'valid')::boolean, false) AND u.id IS NOT NULL,
         CASE WHEN NOT coalesce((s->>'valid')::boolean, false) THEN coalesce(s->>'reject_reason', 'invalid')
              WHEN rr.blocked THEN 'blocklisted'
              WHEN u.id IS NULL THEN 'domain is already a lead from another source'
         END,
         CASE WHEN s->>'contact_status' = 'written' AND c.lead_id IS NULL THEN 'kept-existing'
              ELSE coalesce(s->>'contact_status', 'none') END,
         u.id
    FROM p CROSS JOIN LATERAL jsonb_array_elements(p.p->'staged') s
    LEFT JOIN r rr ON rr.domain = s->>'domain' AND coalesce((s->>'valid')::boolean, false)
    LEFT JOIN up u ON u.domain = s->>'domain' AND coalesce((s->>'valid')::boolean, false)
    LEFT JOIN con c ON c.lead_id = u.id
   WHERE (SELECT ok FROM fresh)
  ON CONFLICT (fingerprint, row_no) DO NOTHING
  RETURNING valid
), logged AS (
  INSERT INTO b2b_ingest_log (fingerprint, source, file_name, rows_in_file, rows_valid, rows_rejected,
                              leads_before, leads_after)
  SELECT p->>'fingerprint', p->>'source', p->>'file_name', (p->>'rows_in_file')::int, (p->>'rows_valid')::int,
         (p->>'rows_rejected')::int, (SELECT n FROM before),
         (SELECT n FROM before) + (SELECT count(*) FROM up WHERE inserted)::int
    FROM p
   WHERE (SELECT ok FROM fresh)
  ON CONFLICT (fingerprint) DO NOTHING
  RETURNING fingerprint
)
SELECT (SELECT p->>'fingerprint' FROM p) AS fingerprint,
       (SELECT count(*) FROM logged)::int AS recorded,
       (SELECT count(*) FROM up WHERE inserted)::int AS leads_added,
       (SELECT count(*) FROM up WHERE NOT inserted)::int AS leads_updated,
       (SELECT count(*) FROM con)::int AS contacts_written,
       (SELECT count(*) FROM stg WHERE valid)::int AS rows_ingested,
       (SELECT count(*) FROM stg WHERE NOT valid)::int AS rows_refused;"""


def _assert_fingerprint_matches_ingest(lib, sql, which):
    """Workflow 1's guard: the columns hashed are exactly the columns written."""
    import re
    m = re.search(r"const %s = \[(.*?)\];" % which, lib, re.S)
    hashed = set(re.findall(r"'(\w+)'", m.group(1)))
    r_cte = re.search(r"\), r AS \((.*?)\n\), up AS", sql, re.S).group(1)
    written = set(re.findall(r"x->>?'(\w+)'", r_cte)) - {"row_no"}
    used = set()
    for col in written:
        if re.search(r"\br\.%s\b" % col, sql):
            used.add(col)
    if which == "CSV_FINGERPRINT_FIELDS":
        used -= {"overture_id", "licences"}
    else:
        used -= {"contact_name", "contact_email", "contact_title"}
    assert hashed == used, (
        "%s hashes %r but the ingest writes %r. A column hashed and not written means pointless re-ingests; a "
        "column written and not hashed means a change to it is never ingested." % (which, sorted(hashed), sorted(used)))


def ingest_lane(prefix, lf, ctx, iso2, tlds, lib, y):
    """One file's lane: read -> prepare (validate + fingerprint) -> usable? -> new? -> ingest; or refuse."""
    sfx = (" " + prefix) if prefix else ""
    read = {"parameters": {"operation": "read", "fileSelector": lf["container_path"],
                           "options": {"dataPropertyName": "data"}},
            "name": "Read Lead File" + sfx, "type": "n8n-nodes-base.readWriteFile", "typeVersion": 1.1,
            "position": [-680, y],
            "notes": ("The tenant's lead file, mounted read-only at %s (n8n/b2b/README.md). typeVersion 1.1 fails "
                      "loudly when the file is missing (1 returns nothing)." % B.LEAD_FILES_DIR)}
    nodes = [read]
    if lf["type"] == "csv":
        nodes.append({"parameters": {"operation": "csv", "binaryPropertyName": "data", "options": {}},
                      "name": "Parse CSV" + sfx, "type": "n8n-nodes-base.extractFromFile", "typeVersion": 1.1,
                      "position": [-460, y], "alwaysOutputData": True,
                      "notes": "alwaysOutputData: a header-only file still reaches Prepare, which refuses it."})
        body = B.bake(B.js("code_b2b_csv.js"), {
            "FILE_NAME": lf["file_name"], "DRY": ctx["dry"], "CLOCK_COUNTRIES": ctx["clock_countries"],
            "ICP_COUNTRIES": ctx["icp_countries"], "DEFAULT_COUNTRY": ctx["default_country"], "ISO2": iso2,
            "EXCLUDED_TLDS": tlds}, "code_b2b_csv.js")
        prep_name = "Prepare CSV" + sfx
        prev = "Parse CSV" + sfx
    else:
        body = B.bake(B.js("code_b2b_overture.js"), {
            "FILE_NAME": lf["file_name"], "CATEGORIES": lf["categories"], "LOCATIONS": lf["locations"],
            "CLOCK_COUNTRIES": ctx["clock_countries"], "ICP_COUNTRIES": ctx["icp_countries"], "ISO2": iso2,
            "EXCLUDED_TLDS": tlds}, "code_b2b_overture.js")
        prep_name = "Prepare Places" + sfx
        prev = "Read Lead File" + sfx
    nodes.append(code(prep_name, lib + "\n" + body, [-240, y],
                      "Validates every row (domain normalised, webmail / social / excluded-jurisdiction domains, "
                      "duplicates, country in the ICP and with a Send clock, a contact only on the account's own "
                      "domain) and collapses the file into one item: the fingerprint of the columns the ingest "
                      "writes, the valid rows, every row's verdict.", mode="runOnceForAllItems"))
    nodes.append(if_node("Usable?" + sfx, "usable", "={{ $json.usable }}", [-20, y],
                         "A file with no valid row is refused: the execution stops with the reasons, nothing is "
                         "written or recorded, and it is tried again only when the file changes."))
    nodes.append({"parameters": {"errorMessage": "={{ $json.refusal }}"}, "name": "Refuse File" + sfx,
                  "type": "n8n-nodes-base.stopAndError", "typeVersion": 1, "position": [200, y + 140]})
    nodes.append(pg("Check Ingest Log" + sfx, CHECK_SQL, "={{ [$json.fingerprint] }}", [200, y],
                    "One row whatever the answer, so New File? always has something to read."))
    nodes.append(if_node("New File?" + sfx, "isnew", "={{ $json.is_new }}", [420, y],
                         "false: this version is already ingested -- the normal outcome of most ticks."))
    nodes.append(pg("Ingest File" + sfx, INGEST_SQL, "={{ [JSON.stringify($('%s').first().json)] }}" % prep_name,
                    [640, y], "Leads, source facts, client contacts, every row's verdict and the ingest record in "
                    "ONE statement. Never sets status on an existing lead; never touches a lead from another "
                    "source or a blocklisted domain.", executeOnce=True))
    conns = {
        "Read Lead File" + sfx: edge("Parse CSV" + sfx if lf["type"] == "csv" else prep_name),
        prep_name: edge("Usable?" + sfx),
        "Usable?" + sfx: edge("Check Ingest Log" + sfx, "Refuse File" + sfx),
        "Check Ingest Log" + sfx: edge("New File?" + sfx),
        "New File?" + sfx: edge("Ingest File" + sfx, None),
    }
    if lf["type"] == "csv":
        conns["Parse CSV" + sfx] = edge(prep_name)
    return nodes, conns, "Read Lead File" + sfx


def build_ingest(wid, name, files, ctx):
    iso2 = B.iso2_map()
    tlds = B.excluded_tlds()
    lib = B.js("code_b2b_ingest_lib.js")
    _assert_fingerprint_matches_ingest(lib, INGEST_SQL,
                                       "CSV_FINGERPRINT_FIELDS" if files[0]["type"] == "csv" else "PLACE_FINGERPRINT_FIELDS")
    nodes = [schedule(), manual()]
    conns = {}
    heads = []
    for i, lf in enumerate(files):
        ln, lc, head = ingest_lane(str(i + 1) if len(files) > 1 else "", lf, ctx, iso2, tlds, lib, 40 + 360 * i)
        nodes += ln
        conns.update(lc)
        heads.append(head)
    fan = {"main": [[{"node": h, "type": "main", "index": 0} for h in heads]]}
    conns["Every 30 Minutes"] = fan
    conns["Manual Trigger"] = copy.deepcopy(fan)
    return workflow(wid, name, nodes, conns)


# =========================================================================================================
# Enrichment
# =========================================================================================================

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "company_name": {"type": ["string", "null"]},
        "city": {"type": ["string", "null"]},
        "category": {"type": ["string", "null"]},
        "summary": {"type": "string"},
        "fact_quote": {"type": ["string", "null"]},
        "employee_estimate": {"type": ["integer", "null"]},
        "founder_name": {"type": ["string", "null"]},
        "founder_title": {"type": ["string", "null"]},
    },
    "required": ["company_name", "city", "category", "summary", "fact_quote", "employee_estimate",
                 "founder_name", "founder_title"],
}

ENRICH_BATCH_SQL = """SELECT id, domain, company_name, country
  FROM leads
 WHERE status = 'ingested'
   AND source IN ('b2b-csv', 'b2b-overture')
 ORDER BY id
 LIMIT $1;"""

ENRICH_WRITE_SQL = """-- The enrichment and the status advance in ONE statement (the clinical Workflow 2 write, unchanged in
-- shape): an upsert on enrichments_lead_id_key, then 'ingested' -> 'enriched' guarded on the status.
WITH payload AS (
  SELECT $1::jsonb AS p
), ins AS (
  INSERT INTO enrichments (
    lead_id, therapeutic_areas, phases, founder_name, founder_linkedin,
    employee_estimate, has_chatbot, chatbot_vendor, site_quality_notes, raw_extraction
  )
  SELECT (p->>'lead_id')::bigint, '{}', '{}', p->>'founder_name', NULL, (p->>'employee_estimate')::int, false, NULL,
         p->>'site_quality_notes', p->'raw_extraction'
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
    enriched_at        = now()
  RETURNING lead_id
)
UPDATE leads
   SET status = 'enriched', updated_at = now()
 WHERE id = (SELECT lead_id FROM ins)
   AND status = 'ingested'
RETURNING id AS lead_id, domain, status;"""


def build_enrichment(ctx):
    o = B.ollama_settings()
    fetch = B.bake(B.js("code_b2b_fetch.js"), {"ICP_DESCRIPTION": ctx["icp_description"]}, "code_b2b_fetch.js")
    norm = B.bake(B.js("code_b2b_normalise.js"), {"OLLAMA_MODEL": o["model"]}, "code_b2b_normalise.js")
    nodes = [
        schedule(), manual(), config(10, [-680, 130]),
        pg("Get Ingested Batch", ENRICH_BATCH_SQL, "={{ [$json.batch_size] }}", [-460, 130],
           "Oldest-first queue read, b2b sources only. Bounded batch (build rule 5): the GPU is serial."),
        code("Fetch Site Pages", fetch, [-240, 130], "Homepage + up to 4 about/services/contact pages, five leads at "
             "a time; the prompt carries the tenant's ICP. Every page's text goes on to Normalise.",
             mode="runOnceForAllItems"),
        if_node("Has Usable Content?", "usable", "={{ $json.fetch_ok && !$json.text_too_thin }}", [-20, 130],
                "Never send an unreachable or empty site to the model: it gets an explicit marker instead."),
        ollama_node("Ollama Extract", EXTRACT_SCHEMA, ctx["ollama_url"], 0.1, 1024, [220, 20],
                    "/api/generate with think:false and a format schema; presence_penalty 0, temperature 0.1, "
                    "num_ctx and keep_alive as every Ollama call in the pipeline (Master Ref Section 3). "
                    "batchSize 1 keeps calls serial (OLLAMA_NUM_PARALLEL=1)."),
        code("Normalise Extraction", norm, [440, 20], "The model proposes, code decides: the fact is kept only "
             "when it is on a fetched page word for word, with that page as its source URL."),
        filter_node("Drop Failed Calls", "writable", "={{ $json.write }}", [660, 20],
                    "Ollama did not answer: the lead stays 'ingested' for the next run."),
        code("Record No Content", B.js("code_b2b_nocontent.js"), [220, 260],
             "Unreachable or empty sites leave the queue with an explicit marker Scoring reads."),
        pg("Write Enrichment & Advance", ENRICH_WRITE_SQL, "={{ [JSON.stringify($json.payload)] }}", [880, 130],
           "One statement: the upsert and the guarded status advance."),
    ]
    conns = {
        "Every 30 Minutes": edge("Config"), "Manual Trigger": edge("Config"), "Config": edge("Get Ingested Batch"),
        "Get Ingested Batch": edge("Fetch Site Pages"), "Fetch Site Pages": edge("Has Usable Content?"),
        "Has Usable Content?": edge("Ollama Extract", "Record No Content"),
        "Ollama Extract": edge("Normalise Extraction"), "Normalise Extraction": edge("Drop Failed Calls"),
        "Drop Failed Calls": edge("Write Enrichment & Advance"), "Record No Content": edge("Write Enrichment & Advance"),
    }
    nodes, conns = gpu_gate_hook(nodes, conns, "Has Usable Content?", "Ollama Extract", ctx)
    return workflow("enrichment01", "Enrichment", nodes, conns)


# =========================================================================================================
# Scoring
# =========================================================================================================

FIT_SCHEMA = {
    "type": "object",
    "properties": {"fit": {"type": "string", "enum": B.FIT_ENUM}, "reason": {"type": "string"}},
    "required": ["fit", "reason"],
}

SCORE_BATCH_SQL = """SELECT l.id AS lead_id,
       l.domain,
       l.company_name,
       l.country,
       e.employee_estimate,
       e.raw_extraction,
       src.city     AS source_city,
       src.category AS source_category,
       (b.domain IS NOT NULL) AS blocklisted,
       b.reason              AS blocklist_reason,
       coalesce(c.verified, false) AND c.email IS NOT NULL AS has_verified_contact
  FROM leads l
  JOIN enrichments e ON e.lead_id = l.id
  LEFT JOIN blocklist b ON b.domain = l.domain
  LEFT JOIN b2b_lead_sources src ON src.lead_id = l.id
  LEFT JOIN contacts c ON c.lead_id = l.id
 WHERE l.status = 'enriched'
   AND l.source IN ('b2b-csv', 'b2b-overture')
 ORDER BY l.id
 LIMIT $1;"""

SCORE_WRITE_SQL = """-- The score and the status advance in ONE statement (Workflow 3's write). Section 8's flow: enriched ->
-- scored | disqualified -- and, for a lead that fits AND already has a verified contact (one the client
-- supplied in its CSV), straight to contact_found: Contact Lookup only looks up a lead with no contacts row,
-- so it would otherwise wait at 'scored' for ever.
WITH payload AS (
  SELECT $1::jsonb AS p
), ins AS (
  INSERT INTO scores (lead_id, fit_score, disqualified, disqualify_reason, rationale)
  SELECT (p->>'lead_id')::bigint, (p->>'fit_score')::int, COALESCE((p->>'disqualified')::boolean, false),
         p->>'disqualify_reason', p->>'rationale'
    FROM payload
  ON CONFLICT (lead_id) DO UPDATE SET
    fit_score = EXCLUDED.fit_score, disqualified = EXCLUDED.disqualified,
    disqualify_reason = EXCLUDED.disqualify_reason, rationale = EXCLUDED.rationale, scored_at = now()
  RETURNING lead_id, disqualified, fit_score
)
UPDATE leads l
   SET status = CASE WHEN (SELECT disqualified FROM ins) THEN 'disqualified'
                     WHEN (SELECT fit_score FROM ins) >= __CONTACT_GATE__
                          AND EXISTS (SELECT 1 FROM contacts c
                                       WHERE c.lead_id = l.id AND c.verified AND c.email IS NOT NULL)
                     THEN 'contact_found'
                     ELSE 'scored' END,
       updated_at = now()
 WHERE l.id = (SELECT lead_id FROM ins)
   AND l.status = 'enriched'
RETURNING l.id AS lead_id, l.domain, l.status;""".replace("__CONTACT_GATE__", str(B.CONTACT_GATE))


def build_scoring(ctx):
    import re
    ev = B.bake(B.js("code_b2b_evaluate.js"), {"ICP_DESCRIPTION": ctx["icp_description"],
                                                 "ICP_COUNTRIES": ctx["icp_countries"]}, "code_b2b_evaluate.js")
    sc = B.js("code_b2b_score.js")
    for name, src in (("code_b2b_evaluate.js", ev), ("code_b2b_score.js", sc)):
        m = re.search(r"const FIT_SCORES = \{ fits: (\d+), unclear: (\d+) \};", src)
        assert m and {"fits": int(m.group(1)), "unclear": int(m.group(2))} == B.FIT_SCORES, (
            "%s's FIT_SCORES differ from b2b_build.FIT_SCORES" % name)
    assert B.FIT_SCORES["fits"] >= B.CONTACT_GATE > B.FIT_SCORES["unclear"], (
        "a fitting lead must clear the contact gate (%d) and an unclear one must not" % B.CONTACT_GATE)
    nodes = [
        schedule(), manual(), config(25, [-680, 130]),
        pg("Get Enriched Batch", SCORE_BATCH_SQL, "={{ [$json.batch_size] }}", [-460, 130],
           "Oldest-first queue read, b2b sources only, with the source facts and the blocklist."),
        code("Evaluate Lead", ev, [-240, 130], "Deterministic disqualifiers first; only a lead that survives "
             "them, with readable text, reaches the GPU."),
        if_node("Needs Model?", "model", "={{ $json.needs_model }}", [-20, 130],
                "false: the payload is already decided (disqualified, or unclear with nothing to judge)."),
        ollama_node("Ollama Fit", FIT_SCHEMA, ctx["ollama_url"], 0.1, 300, [220, 20],
                    "The ICP decision: a closed enum (fits | does_not_fit | unclear) by grammar. Same model, "
                    "num_ctx and keep_alive as every Ollama call (Master Ref Section 3)."),
        code("Apply ICP Fit", sc, [440, 20], "does_not_fit is disqualified -- the lead is dropped."),
        filter_node("Drop Failed Calls", "writable", "={{ $json.write }}", [660, 20],
                    "Ollama did not answer: the lead stays 'enriched' for the next run."),
        pg("Write Score & Advance", SCORE_WRITE_SQL, "={{ [JSON.stringify($json.payload)] }}", [880, 130],
           "One statement: the score upsert and the guarded status advance."),
    ]
    conns = {
        "Every 30 Minutes": edge("Config"), "Manual Trigger": edge("Config"), "Config": edge("Get Enriched Batch"),
        "Get Enriched Batch": edge("Evaluate Lead"), "Evaluate Lead": edge("Needs Model?"),
        "Needs Model?": edge("Ollama Fit", "Write Score & Advance"), "Ollama Fit": edge("Apply ICP Fit"),
        "Apply ICP Fit": edge("Drop Failed Calls"), "Drop Failed Calls": edge("Write Score & Advance"),
    }
    nodes, conns = gpu_gate_hook(nodes, conns, "Needs Model?", "Ollama Fit", ctx)
    return workflow("scoring0001", "Scoring", nodes, conns)


# =========================================================================================================
# Drafting
# =========================================================================================================

BLOCKED = "EXISTS (SELECT 1 FROM blocklist b WHERE {d} = b.domain OR {d} LIKE '%.' || b.domain)"

DRAFT_BATCH_SQL = """-- Workflow 4's queue: status 'contact_found', niche accounts only (migration 052). Every join on a
-- one-row-per-lead table, so this cannot fan out. The claims are the library's active AND confirmed lines,
-- ordered by code -- the only sentences about the offer the template may print.
SELECT l.id            AS lead_id,
       l.domain,
       l.company_name,
       l.country,
       s.fit_score,
       c.name          AS contact_name,
       c.email,
       coalesce(c.verified, false) AS verified,
       e.raw_extraction->'fact'          AS fact,
       e.raw_extraction->>'city_checked' AS site_city,
       src.city        AS source_city,
       src.category    AS source_category,
       lead_niche(e.raw_extraction, l.source) AS niche,
       __LEAD_BLOCKED__ AS lead_domain_blocked,
       __RCPT_BLOCKED__ AS recipient_domain_blocked,
       auto_approve_email_enabled() AS auto_approve_email,
       (SELECT coalesce(jsonb_agg(jsonb_build_object('code', k.code, 'slot', k.slot, 'body', k.body) ORDER BY k.code),
                        '[]'::jsonb)
          FROM b2b_claims k WHERE k.active AND k.confirmed) AS claims
  FROM leads l
  JOIN scores      s ON s.lead_id = l.id
  JOIN contacts    c ON c.lead_id = l.id
  JOIN enrichments e ON e.lead_id = l.id
  LEFT JOIN b2b_lead_sources src ON src.lead_id = l.id
 WHERE l.status = 'contact_found'
   AND lead_niche(e.raw_extraction, l.source) = 'accounts'
 ORDER BY l.id
 LIMIT $1;""".replace("__LEAD_BLOCKED__", BLOCKED.format(d="lower(l.domain)")).replace(
    "__RCPT_BLOCKED__", BLOCKED.format(d="lower(split_part(c.email, '@', 2))"))

DRAFT_WRITE_SQL = """-- The clinical Write Drafts & Advance (Workflow 4), plus claim_check: which library claims the draft
-- printed, which the table's b2b rule (migration 052) re-checks before an automatic approval stands.
WITH payload AS (
  SELECT $1::jsonb AS p
), adv AS (
  UPDATE leads
     SET status = 'drafted',
         updated_at = now()
   WHERE id = ((SELECT p FROM payload)->>'lead_id')::bigint
     AND status = 'contact_found'
  RETURNING id
), retired AS (
  UPDATE drafts d
     SET status = 'rejected',
         reject_reason = 'bad draft'
    FROM adv a
   WHERE d.lead_id = a.id
     AND d.channel = 'email'
     AND d.status IN ('pending', 'approved')
     AND coalesce(d.variant, '') NOT LIKE 'follow-up-%'
     AND coalesce(d.variant, '') NOT LIKE 'reply/%'
  RETURNING d.id, d.status
), ins AS (
  INSERT INTO drafts (lead_id, channel, variant, subject, body, status, approved_by, hold_reason, claim_check)
  SELECT a.id,
         d->>'channel',
         d->>'variant',
         d->>'subject',
         d->>'body',
         CASE WHEN d->>'channel' = 'email' AND d->>'status' = 'approved' AND d->>'approved_by' = 'auto'
              THEN 'approved' ELSE 'pending' END,
         CASE WHEN d->>'channel' = 'email' AND d->>'status' = 'approved' AND d->>'approved_by' = 'auto'
              THEN 'auto' END,
         nullif(d->>'hold_reason', ''),
         d->'claim_check'
    FROM adv a
    CROSS JOIN LATERAL jsonb_array_elements((SELECT p->'drafts' FROM payload)) AS d
   WHERE d->>'channel' = 'email'
  RETURNING id, lead_id, channel, variant, status, approved_by, hold_reason
)
SELECT ((SELECT p FROM payload)->>'lead_id')::bigint AS lead_id,
       (SELECT count(*) FROM adv) AS advanced,
       (SELECT count(*) FROM ins) AS drafts_written,
       (SELECT string_agg(id::text || ':' || status || coalesce(':' || approved_by, ''), ' | ' ORDER BY id) FROM ins)
         AS decisions,
       (SELECT string_agg(id::text || ': ' || hold_reason, ' | ' ORDER BY id) FROM ins WHERE hold_reason IS NOT NULL)
         AS held,
       (SELECT string_agg(id::text, ',' ORDER BY id) FROM retired) AS retired_draft_ids;"""


def build_drafting(ctx):
    import re
    B.check_template(ctx)
    tpl = B.baked_template(ctx)
    lead_reads = set(re.findall(r"\blead\.(\w+)", tpl.split("// Node body", 1)[1]))
    lead_reads |= set(re.findall(r"\blead\.(\w+)", re.search(r"function leadFacts\(lead, _unused\) \{\n(.*?)^\}",
                                                             tpl, re.S | re.M).group(1)))
    cols = set(re.findall(r"\bAS\s+(\w+)", DRAFT_BATCH_SQL, re.I)) | set(re.findall(r"\b[a-z]\.(\w+),?\s*$", DRAFT_BATCH_SQL, re.M))
    missing = sorted(lead_reads - cols)
    assert not missing, "Build First Touch reads lead.%s, which Get Draft Batch does not return" % ", lead.".join(missing)
    for f in sorted(set(re.findall(r"d->>?'(\w+)'", DRAFT_WRITE_SQL))):
        assert re.search(r"^\s*%s:" % f, tpl, re.M), "Write Drafts & Advance reads d->'%s', which the template does not set" % f
    nodes = [
        schedule(), manual(), config(10, [-680, 130]),
        pg("Get Draft Batch", DRAFT_BATCH_SQL, "={{ [$json.batch_size] }}", [-460, 130],
           "Oldest-first, niche accounts only, with what the gate needs and the confirmed claims."),
        code("Build First Touch", tpl, [-240, 130], "The b2b first touch (n8n/b2b/README.md wording): verified "
             "facts only, the offer only in library claims, the tenant's sign-off, the opt-out line last. Then the "
             "gate (Section 9, Workflow 5). No model call."),
        filter_node("Drop Skipped", "ok", "={{ $json.ok }}", [-20, 130],
                    "No confirmed description + ask in the library, or a draft that breaks a rule: nothing is "
                    "written and the lead stays 'contact_found'."),
        pg("Write Drafts & Advance", DRAFT_WRITE_SQL, "={{ [JSON.stringify($json.payload)] }}", [200, 130],
           "The draft and the advance in one statement; a redraft retires what it replaces; the table's triggers "
           "(migrations 031 and 052) re-check every automatic approval."),
    ]
    conns = {"Every 30 Minutes": edge("Config"), "Manual Trigger": edge("Config"), "Config": edge("Get Draft Batch"),
             "Get Draft Batch": edge("Build First Touch"), "Build First Touch": edge("Drop Skipped"),
             "Drop Skipped": edge("Write Drafts & Advance")}
    return workflow("drafting0001", "Drafting", nodes, conns)


# =========================================================================================================

def build(tid, site, out_dir):
    t = tenantlib.load(tid, site=site)
    ctx = B.tenant_context(t)
    wfs = {}
    csvs = [f for f in ctx["lead_files"] if f["type"] == "csv"]
    ovs = [f for f in ctx["lead_files"] if f["type"] == "overture"]
    if csvs:
        wfs["ingestCsv01"] = build_ingest("ingestCsv01", "Ingestion - Client CSV", csvs, ctx)
    if ovs:
        wfs["ingestOverture01"] = build_ingest("ingestOverture01", "Ingestion - Overture Places", ovs, ctx)
    wfs["enrichment01"] = build_enrichment(ctx)
    wfs["scoring0001"] = build_scoring(ctx)
    wfs["drafting0001"] = build_drafting(ctx)

    out_dir = os.path.abspath(out_dir)
    shipped = os.path.abspath(B.CLINICAL_WORKFLOWS)
    if out_dir == shipped or out_dir.startswith(shipped + os.sep):
        raise SystemExit("refusing to write a b2b tenant's workflows into n8n/workflows/ (docs/tenancy.md section 8b)")
    os.makedirs(out_dir, exist_ok=True)
    for wid, wf in wfs.items():
        with io.open(os.path.join(out_dir, B.WORKFLOW_FILES[wid]), "w", encoding="utf-8", newline="\n") as fh:
            json.dump(wf, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    baked = os.path.join(os.path.dirname(out_dir), "code_b2b_template.baked.js")
    with io.open(baked, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(B.baked_template(ctx))
    with io.open(os.path.join(os.path.dirname(out_dir), "lead_files.json"), "w", encoding="utf-8", newline="\n") as fh:
        json.dump([{k: f[k] for k in ("type", "host_path", "container_path")} for f in ctx["lead_files"]], fh, indent=2)
        fh.write("\n")
    return wfs, ctx, out_dir


def main():
    tid, site = tenantlib.current()
    t = tenantlib.load(tid)
    if t.get("market") != "b2b":
        print("tenant %s is market %s: the b2b builder has nothing to build (n8n/workflows untouched)"
              % (tid, t.get("market")))
        return 0
    out = os.environ.get("SCOUT_BUILD_OUT") or os.path.join(B.REPO, "build", site, tid, "workflows")
    wfs, ctx, out_dir = build(tid, site, out)
    print("wrote %d b2b workflows for tenant %s (site %s) into %s" % (len(wfs), tid, site, out_dir))
    for wid in wfs:
        print("  %-17s %s" % (wid, B.WORKFLOW_FILES[wid]))
    print("  template: baked for %s / %s, opt-out line %s" % (
        ctx["sender_name"], ctx["sender_title"], "on" if ctx["opt_out_text"] else "OFF"))
    print("  lead files to mount read-only at %s: %s" % (
        B.LEAD_FILES_DIR, ", ".join(f["file_name"] for f in ctx["lead_files"]) or "(none)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
