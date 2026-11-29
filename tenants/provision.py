"""n8n credentials for one tenant (W2, docs/tenancy.md sections 4, 7): what
n8n/sendtrack/provision_credentials.py --tenant and n8n/drafting/provision_anthropic_credential.py --tenant run.

Same credential ids as today (each tenant has its own n8n, D3), so the workflows are unchanged:

    novascoutPg01         postgres      db_<id> as t_<id>_owner (TENANT_<ID>_DB_OWNER_PASSWORD)
    novascoutSmtp01       smtp          the tenant's mailbox at its Zoho SMTP host/port (TENANT_<ID>_MAILBOX_PASSWORD)
    novascoutImap01       imap          the same mailbox at its Zoho IMAP host/port
    novascoutAnthropic01  anthropicApi  TENANT_<ID>_ANTHROPIC_API_KEY (separate script)

A `dry` tenant never gets a mailbox: its SMTP credential is the sink (never delivers) and its IMAP credential an
unresolvable host, and a dry tenant whose secrets hold a mailbox password is refused outright (section 2).

The import file is streamed into the container over stdin, written by the container's own user with umask 077,
imported (`n8n import:credentials` encrypts `data` with that n8n's N8N_ENCRYPTION_KEY) and deleted -- the
mechanics of the pre-tenancy scripts. No secret reaches stdout. The n8n container: --n8n-container, else
SCOUT_N8N_CONTAINER, else the tenant's compose project's `<prefix>-t-<id>-n8n-1`. A container of the pre-tenancy
live stack (nova-scout-*) is always refused here. Nothing NOVASCOUT_* or from the root .env is read (rule T7):
tenant amitrix's legacy secrets come through tenant.secrets(), as section 4 says.
"""
import argparse
import json
import subprocess

from tenants import tenant as T

# Zoho's hosts for an organisation (custom-domain) mailbox, by data-centre region (mailbox.zoho_region).
ZOHO_DOMAIN = {"com": "zoho.com", "eu": "zoho.eu", "in": "zoho.in", "com.au": "zoho.com.au", "jp": "zoho.jp",
               "ca": "zohocloud.ca", "sa": "zoho.sa"}
SINK = {"host": "127.0.0.1", "port": 2525}


def mailbox_hosts(doc):
    """{imap_host, imap_port, smtp_host, smtp_port}: explicit tenant.json hosts win over the region default."""
    mb = doc["mailbox"]
    dom = ZOHO_DOMAIN[mb["zoho_region"]]
    return {"imap_host": mb.get("imap_host") or "imappro." + dom, "imap_port": int(mb.get("imap_port") or 993),
            "smtp_host": mb.get("smtp_host") or "smtppro." + dom, "smtp_port": int(mb.get("smtp_port") or 465)}


def n8n_container(tid, site, override=None):
    import os
    c = (override or "").strip() or os.environ.get("SCOUT_N8N_CONTAINER", "").strip() or (
        "%s-t-%s-n8n-1" % (T.site_config(site)["prefix"], tid))
    if c.startswith("nova-scout-"):
        raise SystemExit("refusing n8n container %s: that is the pre-tenancy live stack (amitrix's legacy "
                         "credentials are provisioned by running the script without --tenant)" % c)
    return c


def mail_and_pg_credentials(doc, sec, pg_host="postgres", pg_port=5432, sink=None):
    tid = doc["id"]
    names = T.db_names(tid)
    if not sec.get("DB_OWNER_PASSWORD"):
        raise SystemExit("not provisioning -- tenant %s has no TENANT_%s_DB_OWNER_PASSWORD" % (tid, tid.upper()))
    creds = [{"id": "novascoutPg01", "name": "Postgres - novascout", "type": "postgres",
              "data": {"host": pg_host, "port": int(pg_port), "database": names["data"], "user": names["owner"],
                       "password": sec["DB_OWNER_PASSWORD"], "ssl": "disable", "sshTunnel": False}}]
    address = doc["mailbox"]["address"].lower()
    if T.is_dry(tid):
        if sec.get("MAILBOX_PASSWORD"):
            raise SystemExit("refusing -- dry tenant %s has a TENANT_%s_MAILBOX_PASSWORD; a dry tenant never gets "
                             "a real mailbox (docs/tenancy.md section 2). Remove it." % (tid, tid.upper()))
        s = dict(SINK, **(sink or {}))
        creds.append({"id": "novascoutSmtp01", "name": "SMTP - dry-run sink (never delivers)", "type": "smtp",
                      "data": {"user": "dryrun", "password": "dryrun", "host": s["host"], "port": int(s["port"]),
                               "secure": False, "disableStartTls": True, "hostName": ""}})
        creds.append({"id": "novascoutImap01", "name": "IMAP - dry-run (no mailbox)", "type": "imap",
                      "data": {"user": address, "password": "dryrun", "host": "imap.dryrun.invalid", "port": 993,
                               "secure": True, "allowUnauthorizedCerts": False}})
        return creds
    if not sec.get("MAILBOX_PASSWORD"):
        raise SystemExit("not provisioning -- tenant %s has no TENANT_%s_MAILBOX_PASSWORD" % (tid, tid.upper()))
    h = mailbox_hosts(doc)
    creds.append({"id": "novascoutSmtp01", "name": "SMTP - outreach mailbox", "type": "smtp",
                  "data": {"user": address, "password": sec["MAILBOX_PASSWORD"], "host": h["smtp_host"],
                           "port": h["smtp_port"], "secure": h["smtp_port"] == 465, "disableStartTls": False,
                           "hostName": ""}})
    creds.append({"id": "novascoutImap01", "name": "IMAP - outreach mailbox", "type": "imap",
                  "data": {"user": address, "password": sec["MAILBOX_PASSWORD"], "host": h["imap_host"],
                           "port": h["imap_port"], "secure": True, "allowUnauthorizedCerts": False}})
    return creds


def anthropic_credentials(doc, sec):
    key = sec.get("ANTHROPIC_API_KEY", "")
    if not key:
        raise SystemExit("not provisioning -- tenant %s has no TENANT_%s_ANTHROPIC_API_KEY"
                         % (doc["id"], doc["id"].upper()))
    if not key.startswith("sk-ant-"):
        raise SystemExit("TENANT_%s_ANTHROPIC_API_KEY does not look like an Anthropic API key (sk-ant-...)"
                         % doc["id"].upper())
    return [{"id": "novascoutAnthropic01", "name": "Anthropic - Nova Scout drafting", "type": "anthropicApi",
             "data": {"apiKey": key, "url": "https://api.anthropic.com", "header": False}}]


def describe(creds):
    """One line per credential, secrets as lengths only."""
    out = []
    for c in creds:
        d = c["data"]
        shown = {k: ("<%d chars>" % len(str(v)) if k in ("password", "apiKey") else v) for k, v in d.items()}
        out.append("  %-20s %-12s %s" % (c["id"], c["type"], json.dumps(shown, sort_keys=True)))
    return out


def _run(args, stdin=None):
    p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, input=stdin, encoding="utf-8",
                       errors="replace")
    if p.returncode != 0:
        raise SystemExit("command failed (%d): %s\n%s" % (p.returncode, " ".join(args[:4]), p.stderr[-800:]))
    return p.stdout


def import_into(container, creds):
    _run(["docker", "exec", "-i", container, "sh", "-c", "umask 077 && cat > /tmp/ns_creds_import.json"],
         stdin=json.dumps(creds))
    try:
        out = _run(["docker", "exec", container, "n8n", "import:credentials", "--input=/tmp/ns_creds_import.json"])
    finally:
        _run(["docker", "exec", container, "rm", "-f", "/tmp/ns_creds_import.json"])
    return out.strip().splitlines()[-1] if out.strip() else "(import printed nothing)"


def main(argv, kind):
    ap = argparse.ArgumentParser(description="n8n credentials for one tenant (%s)" % kind)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--site", choices=T.SITES)
    ap.add_argument("--n8n-container")
    ap.add_argument("--pg-host", default="postgres", help="the Postgres host name inside the tenant network")
    ap.add_argument("--pg-port", type=int, default=5432)
    ap.add_argument("--sink-host", default=SINK["host"], help="dry tenants: the SMTP sink's host")
    ap.add_argument("--sink-port", type=int, default=SINK["port"])
    ap.add_argument("--dry-run", action="store_true", help="print the credentials (secrets as lengths); import "
                                                            "nothing")
    a = ap.parse_args(argv)
    T.validate_id(a.tenant)
    site = a.site or T.current()[1]
    doc = T.load(a.tenant, site=site)
    sec = T.secrets(a.tenant)
    if kind == "anthropic":
        creds = anthropic_credentials(doc, sec)
    else:
        creds = mail_and_pg_credentials(doc, sec, a.pg_host, a.pg_port, {"host": a.sink_host, "port": a.sink_port})
    container = n8n_container(a.tenant, site, a.n8n_container)
    print("tenant %s on site %s -> n8n container %s" % (a.tenant, site, container))
    for ln in describe(creds):
        print(ln)
    if a.dry_run:
        print("(dry run: nothing imported)")
        return 0
    print(import_into(container, creds))
    return 0
