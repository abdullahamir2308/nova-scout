"""One tenant's mailbox: address, IMAP/SMTP hosts and ports -- for the sidecars, the pre-flight and the deploy.

W3 of docs/CLOUD_PLAN.md (docs/tenancy.md sections 4, 5 and 8f). Standard library only: it runs in the pinned
python:alpine sidecar image, which mounts this directory read-only.

THE CONTAINER INTERFACE IS UNCHANGED. The imap-health and smtp-send sidecars of every tenant read the same
environment names they always have -- NOVASCOUT_MAILBOX_ADDRESS, NOVASCOUT_MAILBOX_PASSWORD, NOVASCOUT_IMAP_HOST,
NOVASCOUT_IMAP_PORT, NOVASCOUT_SMTP_HOST, NOVASCOUT_SMTP_PORT, NOVASCOUT_SENDER_NAME -- and deploy/ (W1) fills
them per tenant from tenants/<id>/tenant.json and TENANT_<ID>_MAILBOX_PASSWORD (container_env() below is the
mapping). Two optional names are new:

    NOVASCOUT_ZOHO_REGION   com | eu | in | com.au | jp | ca | sa -- the host defaults when a host is unset
    SCOUT_TENANT            the tenant id; a `dry...` tenant may only talk to a loopback or sink host

An explicit host always wins over the region default (tenant.json's imap_host / smtp_host, docs/tenancy.md 5).
With neither, the host is empty and nothing connects -- the safe end, and what every test relies on.

Zoho hosts, checked 2026-11-28. Zoho's own pages (zoho.com/mail/help/imap-access.html, zoho-smtp.html) give
imappro.zoho.com / smtppro.zoho.com (993 SSL; 465 SSL or 587 STARTTLS) for a paid organisation mailbox in the
US data centre and say the hosts of other data centres follow the account's data centre, shown in the
account's own Settings > Mail Accounts > IMAP/SMTP. Zoho's data-centre domains (zoho.com/connect/api/
server-domains.html) are .com .eu .in .com.au .jp .ca .sa; the hosts below are that pattern. com, eu and in
are the well-known ones; com.au, jp, ca and sa are the pattern -- confirm them in the client's account when
onboarding, and put an explicit host in tenant.json when it differs.
"""
import re

ZOHO_DOMAINS = {
    "com": "zoho.com",
    "eu": "zoho.eu",
    "in": "zoho.in",
    "com.au": "zoho.com.au",
    "jp": "zoho.jp",
    "ca": "zoho.ca",
    "sa": "zoho.sa",
}
DEFAULT_IMAP_PORT = 993
DEFAULT_SMTP_PORT = 465          # implicit TLS; tenants/schema.json's default too (amitrix sets 587)

ADDRESS_RE = re.compile(r"^[^\s@<>(),;:\"']+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
TENANT_RE = re.compile(r"^[a-z][a-z0-9]{2,19}$")
# A dry tenant (docs/tenancy.md 2 and 8f) talks only to these: the loopback, or a sink container by name.
LOOPBACK = ("localhost", "127.0.0.1", "::1")


def zoho_hosts(region):
    """(imap_host, smtp_host) for a Zoho data-centre region; ValueError for anything else."""
    r = (region or "").strip().lower()
    if r not in ZOHO_DOMAINS:
        raise ValueError("Zoho region %r: must be one of %s" % (region, ", ".join(ZOHO_DOMAINS)))
    return "imappro." + ZOHO_DOMAINS[r], "smtppro." + ZOHO_DOMAINS[r]


def mailbox_settings(tenant):
    """tenant.json's `mailbox` (schema defaults filled in) -> the resolved settings. Explicit hosts win."""
    m = tenant["mailbox"]
    imap_default, smtp_default = zoho_hosts(m["zoho_region"])
    return {
        "address": m["address"],
        "zoho_region": m["zoho_region"],
        "imap_host": (m.get("imap_host") or "").strip() or imap_default,
        "imap_port": int(m.get("imap_port") or DEFAULT_IMAP_PORT),
        "smtp_host": (m.get("smtp_host") or "").strip() or smtp_default,
        "smtp_port": int(m.get("smtp_port") or DEFAULT_SMTP_PORT),
    }


def container_env(tenant, secrets, service):
    """The environment one tenant's sidecar gets -- `service` 'imap-health' or 'smtp-send' -- and nothing
    else (each sidecar holds only its own mailbox settings; neither gets the n8n key or a DB password).
    `secrets` is tenants.tenant.secrets(id). For deploy/ (W1)."""
    s = mailbox_settings(tenant)
    env = {
        "SCOUT_TENANT": tenant["id"],
        "NOVASCOUT_ZOHO_REGION": s["zoho_region"],
        "NOVASCOUT_MAILBOX_ADDRESS": s["address"],
        "NOVASCOUT_MAILBOX_PASSWORD": secrets.get("MAILBOX_PASSWORD", ""),
    }
    if service == "imap-health":
        env.update(NOVASCOUT_IMAP_HOST=s["imap_host"], NOVASCOUT_IMAP_PORT=str(s["imap_port"]))
    elif service == "smtp-send":
        env.update(NOVASCOUT_SMTP_HOST=s["smtp_host"], NOVASCOUT_SMTP_PORT=str(s["smtp_port"]),
                   NOVASCOUT_SENDER_NAME=tenant["sender"]["name"])
    else:
        raise ValueError("service %r: imap-health or smtp-send" % service)
    return env


def _int(v, default):
    v = (v or "").strip()
    return int(v) if v.isdigit() else default


def from_environ(environ):
    """What a sidecar or the pre-flight runs with, from the container interface above."""
    region = (environ.get("NOVASCOUT_ZOHO_REGION") or "").strip().lower()
    imap_default = smtp_default = ""
    problems = []
    # A dry tenant never gets a Zoho default: only a host named explicitly (the sink) can be reached.
    dry = (environ.get("SCOUT_TENANT") or "").strip().startswith("dry")
    if region and not dry:
        try:
            imap_default, smtp_default = zoho_hosts(region)
        except ValueError as e:
            problems.append(str(e))
    cfg = {
        "tenant": (environ.get("SCOUT_TENANT") or "").strip(),
        "zoho_region": region,
        "address": (environ.get("NOVASCOUT_MAILBOX_ADDRESS") or "").strip(),
        "password": environ.get("NOVASCOUT_MAILBOX_PASSWORD") or "",
        "imap_host": (environ.get("NOVASCOUT_IMAP_HOST") or "").strip() or imap_default,
        "imap_port": _int(environ.get("NOVASCOUT_IMAP_PORT"), DEFAULT_IMAP_PORT),
        "smtp_host": (environ.get("NOVASCOUT_SMTP_HOST") or "").strip() or smtp_default,
        "smtp_port": _int(environ.get("NOVASCOUT_SMTP_PORT"), DEFAULT_SMTP_PORT),
        "sender_name": (environ.get("NOVASCOUT_SENDER_NAME") or "").strip(),
    }
    if cfg["tenant"] and not TENANT_RE.match(cfg["tenant"]):
        problems.append("SCOUT_TENANT %r is not a tenant id" % cfg["tenant"])
    refusal = dry_refusal(cfg["tenant"], cfg)
    if refusal:
        problems.append(refusal)
    cfg["refusal"] = "; ".join(problems) or None
    return cfg


def is_sink_host(host):
    h = (host or "").strip().lower()
    return h in LOOPBACK or h.startswith("127.") or "sink" in h


def dry_refusal(tenant_id, cfg, real_password=None):
    """docs/tenancy.md 2 / 8f: a `dry...` tenant forces the sink and refuses a real mailbox password. Returns
    why this configuration must not connect, or None. `real_password` is the operator's real one when the
    caller can know it (the host-side tools pass the root .env's); a sidecar cannot, so the host rule carries it."""
    if not (tenant_id or "").startswith("dry"):
        return None
    for key in ("imap_host", "smtp_host"):
        host = cfg.get(key) or ""
        if host and not is_sink_host(host):
            return "tenant %s is a dry run: %s %r is not a loopback or sink host" % (tenant_id, key, host)
    if real_password and cfg.get("password") == real_password:
        return "tenant %s is a dry run and was given the real mailbox password" % tenant_id
    return None
