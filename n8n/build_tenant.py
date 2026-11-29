"""Build one tenant's whole workflow set (docs/tenancy.md section 8b).

    python n8n/build_tenant.py --tenant <id> --site <pc|cloud|sim> [--out DIR]

Writes into build/<site>/<id>/workflows/ (default; git-ignored) by running every stage build with SCOUT_TENANT,
SCOUT_SITE and SCOUT_BUILD_OUT set. Which builder builds what:

  market clinical   today's stage builders (n8n/<stage>/build_workflow.py and the research-site lane)
  market b2b        n8n/b2b/build_workflow.py (W6) for ingestCsv01, ingestOverture01 and the b2b enrichment01,
                    scoring0001, drafting0001; contacts0001 and every n8n/sendtrack workflow from their usual
                    builders. The clinical-only workflows (draftingSites01, followupSites01, ingestionIchgcp01,
                    trialsites0001) are not built. Without n8n/b2b/build_workflow.py its ids are skipped, loudly.

`--tenant amitrix --site pc` without --out still writes build/pc/amitrix/workflows/, never n8n/workflows/ (the
committed set is rebuilt by running the stage builds with no arguments, as before tenancy).

For any tenant but amitrix the stage builds read no NOVASCOUT_* variable and no root .env (rule T7). This script
also strips every NOVASCOUT_* variable from their environment, and afterwards refuses the set if any output still
carries amitrix's identity (name, mailbox, domain, phone).
"""
import argparse
import hashlib
import io
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)
from tenants import tenant as T  # noqa: E402

# (builder, the workflow files it writes, the workflow ids in them) in dependency order: contacts reads
# ingestion's CSV URL; the research-site lane derives from drafting.json and follow-ups.json.
INGESTION = ("n8n/ingestion/build_workflow.py", {"ingestion-ichgcp.json": "ingestionIchgcp01"})
SITES = ("n8n/sites/build_workflow.py", {"trialsites.json": "trialsites0001"})
ENRICHMENT = ("n8n/enrichment/build_workflow.py", {"enrichment.json": "enrichment01"})
SCORING = ("n8n/scoring/build_workflow.py", {"scoring.json": "scoring0001"})
CONTACTS = ("n8n/contacts/build_workflow.py", {"apollo-contacts.json": "contacts0001"})
DRAFTING = ("n8n/drafting/build_workflow.py", {"drafting.json": "drafting0001"})
SENDTRACK = ("n8n/sendtrack/build_workflow.py", {
    "send.json": "send0001", "mailbox-watch.json": "mailwatch0001", "follow-ups.json": "followup0001",
    "imap-health.json": "imaphealth0001", "reply-assistant.json": "reply0001", "send-reply.json": "sendreply0001",
    "daily-digest.json": "digest0001"})
SITE_LANE = ("n8n/drafting/build_sites_workflows.py", {"drafting-sites.json": "draftingSites01",
                                                        "follow-ups-sites.json": "followupSites01"})
# W4: the "turn the PC on" nudge (gpunudge01, SENDING_SET) -- every tenant, either market.
GPU_NUDGE = ("n8n/gpu_gate/build_workflow.py", {"gpu-nudge.json": "gpunudge01"})
B2B = "n8n/b2b/build_workflow.py"
B2B_IDS = ("ingestCsv01", "ingestOverture01", "enrichment01", "scoring0001", "drafting0001")
CLINICAL_ONLY = ("draftingSites01", "followupSites01", "ingestionIchgcp01", "trialsites0001")

# Per-stage output overrides the stage builds honour; a tenant build must not inherit one from the shell.
STAGE_OUT_VARS = ("CONTACTS_OUT", "DRAFTING_OUT", "ENRICHMENT_OUT", "INGESTION_OUT", "SCORING_OUT", "SITES_OUT",
                  "SENDTRACK_OUT", "DRAFTING_SITES_OUT", "FOLLOWUPS_SITES_OUT", "SENDTRACK_VARIANTS_OUT",
                  "SENDTRACK_DRYRUN_NOW", "SENDTRACK_FIXTURES", "GPUNUDGE_OUT")


def plan(doc):
    """[(builder, {file: id} or None for "whatever it writes")], and the notes to print."""
    notes = []
    if doc["market"] == "clinical":
        return [INGESTION, SITES, ENRICHMENT, SCORING, CONTACTS, DRAFTING, SENDTRACK, SITE_LANE, GPU_NUDGE], notes
    steps = []
    if os.path.isfile(os.path.join(REPO, B2B)):
        steps.append((B2B, None))
    else:
        notes.append("SKIPPED %s: %s does not exist yet (W6) -- this set has no ingestion, enrichment, scoring or "
                     "drafting workflow" % (", ".join(B2B_IDS), B2B))
    notes.append("not built for market b2b (clinical only): %s" % ", ".join(CLINICAL_ONLY))
    steps += [CONTACTS, SENDTRACK, GPU_NUDGE]
    return steps, notes


def stage_env(tenant_id, site, out):
    env = dict(os.environ)
    for k in STAGE_OUT_VARS:
        env.pop(k, None)
    if not T.is_legacy(tenant_id):
        for k in list(env):
            if k.startswith("NOVASCOUT_"):
                del env[k]
    env.update({"SCOUT_TENANT": tenant_id, "SCOUT_SITE": site, "SCOUT_BUILD_OUT": out,
                "PYTHONIOENCODING": "utf-8"})
    return env


def sha256(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def build(tenant_id, site, out=None, quiet=False):
    """Build the set; returns {file: sha256}. Raises SystemExit on any failure."""
    doc = T.load_for_build(tenant_id, site=site)
    out = os.path.abspath(out or os.path.join(REPO, "build", site, tenant_id, "workflows"))
    if T._inside(out, T.repo_workflows_dir()):
        raise SystemExit("refusing --out %s: n8n/workflows/ is rebuilt by the stage builds with no arguments"
                         % out)
    os.makedirs(out, exist_ok=True)
    for f in os.listdir(out):
        if f.endswith(".json"):
            os.remove(os.path.join(out, f))
    steps, notes = plan(doc)
    env = stage_env(tenant_id, site, out)
    say = (lambda *a: None) if quiet else print
    say("tenant %s (%s, market %s) on site %s -> %s" % (tenant_id, doc["kind"], doc["market"], site, out))
    for builder, files in steps:
        path = os.path.join(REPO, builder)
        p = subprocess.run([sys.executable, os.path.basename(path)], cwd=os.path.dirname(path), env=env,
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        if p.returncode != 0:
            raise SystemExit("%s failed for tenant %s:\n%s%s" % (builder, tenant_id, p.stdout[-3000:],
                                                                p.stderr[-6000:]))
        for f, wid in (files or {}).items():
            fp = os.path.join(out, f)
            if not os.path.isfile(fp):
                raise SystemExit("%s did not write %s" % (builder, fp))
            got = json.load(io.open(fp, encoding="utf-8")).get("id")
            if got != wid:
                raise SystemExit("%s: id %r, expected %r" % (fp, got, wid))
        say("  ok  %s" % builder)
    for n in notes:
        say("  " + n)
    result = {}
    for f in sorted(os.listdir(out)):
        if not f.endswith(".json"):
            continue
        fp = os.path.join(out, f)
        with io.open(fp, encoding="utf-8") as fh:
            text = fh.read()
        json.loads(text)
        leaked = T.foreign_identity(text, doc)
        if leaked:
            raise SystemExit("%s still carries amitrix's identity %r -- refusing the set (a build for %s would "
                             "sign, send or notify as Amitrix)" % (fp, leaked, tenant_id))
        result[f] = sha256(fp)
        say("  %s  %s" % (result[f][:16], f))
    if not T.is_legacy(tenant_id):
        say("  no output carries amitrix's name, mailbox, domain or phone")
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--site", required=True, choices=T.SITES)
    ap.add_argument("--out", help="default build/<site>/<id>/workflows/")
    a = ap.parse_args()
    T.validate_id(a.tenant)
    build(a.tenant, a.site, a.out)


if __name__ == "__main__":
    main()
