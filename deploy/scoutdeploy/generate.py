"""Render a site's compose files and env files into deploy/state/<site>/ (git-ignored).

    python deploy/scout.py generate --site pc

From deploy/compose/base.yml + deploy/compose/tenant.yml, deploy/sites/<site>.json and every tenant allowed on
the site (tenant.list_tenants(site)). The same sources serve pc, cloud and sim; everything that differs comes
from the site config. Output:

  base.compose.yml, base.env          the shared services (secrets only in the .env, mode 600)
  t-<id>.compose.yml, t-<id>.env      one per tenant
  manifest.json                       projects, ports, networks, profiles (no secrets)

Rule T7 (docs/tenancy.md section 8b): for a tenant other than amitrix nothing here reads a NOVASCOUT_* variable
or the root .env; tenant.secrets() is the only source. A dry tenant is refused a mailbox password and always
gets the SMTP sink.
"""
import io
import json
import os
import re

from . import guard, sites
from .common import (DEPLOY, DeployError, REPO, ensure_env_keys, env_text, images, posix, secrets_dir, state_dir,
                     tenant, write_if_changed)

TEMPLATES = os.path.join(DEPLOY, "compose")

# Zoho's organisation-mailbox servers per data-centre region (tenant.json mailbox.zoho_region; explicit
# imap_host/smtp_host in tenant.json override these).
ZOHO_HOSTS = {
    "com": ("imappro.zoho.com", "smtppro.zoho.com"),
    "eu": ("imappro.zoho.eu", "smtppro.zoho.eu"),
    "in": ("imappro.zoho.in", "smtppro.zoho.in"),
    "com.au": ("imappro.zoho.com.au", "smtppro.zoho.com.au"),
    "jp": ("imappro.zoho.jp", "smtppro.zoho.jp"),
    "ca": ("imappro.zohocloud.ca", "smtppro.zohocloud.ca"),
    "sa": ("imappro.zoho.sa", "smtppro.zoho.sa"),
}

TENANT_GENERATED = ("N8N_ENCRYPTION_KEY", "N8N_OWNER_PASSWORD", "DB_OWNER_PASSWORD", "DB_DASH_PASSWORD")
BASE_GENERATED = ("SCOUT_PG_SUPERUSER_PASSWORD", "SCOUT_CONTROL_DB_PASSWORD", "SCOUT_DASH_AUTH_PASSWORD",
                  "SCOUT_DASHBOARD_SESSION_KEY", "SCOUT_GRAFANA_ADMIN_PASSWORD")
# On the PC, unset base values fall back to the root .env (docs/tenancy.md section 4).
PC_FALLBACK = {"SCOUT_PG_SUPERUSER": "POSTGRES_USER", "SCOUT_PG_SUPERUSER_PASSWORD": "POSTGRES_PASSWORD",
               "SCOUT_GRAFANA_ADMIN_PASSWORD": "NOVASCOUT_GRAFANA_ADMIN_PASSWORD"}
SINK_HOST, SINK_PORT = "smtp-sink", 2525
DRY_MAILBOX_PASSWORD = "dryrun-sink-not-a-mailbox-password"


# ---------------------------------------------------------------------------------------------------------
# secrets
# ---------------------------------------------------------------------------------------------------------
def base_secrets_path(site):
    return os.path.join(secrets_dir(), "base.env" if site == "pc" else "base.%s.env" % site)


def ensure_base_secrets(site):
    """Generate every missing base secret (never regenerating one). Returns {key: length} of those added."""
    path = base_secrets_path(site)
    have = tenant.read_env_file(path)
    legacy = tenant.read_env_file(tenant.root_env_file()) if site == "pc" else {}
    missing = [k for k in BASE_GENERATED if not have.get(k) and not legacy.get(PC_FALLBACK.get(k, ""))]
    return ensure_env_keys(path, missing, "deploy/secrets for site %s" % site)


def base_secrets(site):
    vals = tenant.read_env_file(base_secrets_path(site))
    if site == "pc":
        legacy = tenant.read_env_file(tenant.root_env_file())
        for k, old in PC_FALLBACK.items():
            if not vals.get(k) and legacy.get(old):
                vals[k] = legacy[old]
    vals.setdefault("SCOUT_PG_SUPERUSER", "novascout")
    return vals


def tenant_secrets_path(tid):
    return os.path.join(tenant.tenant_dir(tid), "secrets.env")


def ensure_tenant_secrets(tid):
    """Generate this tenant's missing deploy-owned secrets into tenants/<id>/secrets.env. The mailbox password,
    operator address and API keys are the operator's to enter; they are never generated."""
    have = tenant.secrets(tid)
    prefix = "TENANT_%s_" % tid.upper()
    missing = [prefix + k for k in TENANT_GENERATED if not have.get(k)]
    added = ensure_env_keys(tenant_secrets_path(tid), missing, "tenant %s secrets" % tid)
    return {k[len(prefix):]: n for k, n in added.items()}


def check_dry(t, sec):
    if tenant.is_dry(t["id"]) and sec.get("MAILBOX_PASSWORD"):
        raise DeployError("tenant %s is a dry-run tenant but its secrets hold a MAILBOX_PASSWORD -- a dry tenant "
                          "never gets a real mailbox password (docs/tenancy.md section 8f); remove it" % t["id"])


# ---------------------------------------------------------------------------------------------------------
# what a tenant needs from the site
# ---------------------------------------------------------------------------------------------------------
def mailbox(t):
    mb = t["mailbox"]
    imap, smtp = ZOHO_HOSTS[mb["zoho_region"]]
    return {"address": mb["address"], "imap_host": mb.get("imap_host") or imap, "imap_port": int(mb["imap_port"]),
            "smtp_host": mb.get("smtp_host") or smtp, "smtp_port": int(mb["smtp_port"])}


def uses_sink(cfg, tids):
    return bool(cfg.get("smtp_sink")) or any(tenant.is_dry(x) for x in tids)


def profiles(cfg, tids):
    out = []
    if cfg.get("public"):
        out.append("caddy")
    if cfg.get("grafana"):
        out.append("grafana")
    if uses_sink(cfg, tids):
        out.append("sink")
    return out


def site_tenants(site):
    tids = tenant.list_tenants(site)
    cfg = sites.config(site)
    seen = {}
    for tid in tids:
        t = tenant.load(tid, site=site)
        if t["slot"] in seen:
            raise DeployError("site %s: tenants %s and %s both have slot %d" % (site, seen[t["slot"]], tid, t["slot"]))
        seen[t["slot"]] = tid
        if t["kind"] == "client" and not tenant.is_dry(tid) and site != "cloud":
            raise DeployError("client tenant %s may run only in the cloud (plan section 4a)" % tid)
    return cfg, tids


# Base secrets only the dashboard uses: they go into its secrets file, not into base.env (compose needs them nowhere).
DASH_ONLY = ("SCOUT_DASH_AUTH_PASSWORD", "SCOUT_DASHBOARD_SESSION_KEY")
DASH_SECRETS = "dash/secrets.env"       # relative to deploy/state/<site>/
DASH_PORT = 3001                        # dashboard/web/server.py PORT (inside the container)


def dash_secrets_dir(site):
    return os.path.join(state_dir(site), "dash")


def dashboard_hosts(cfg, pt):
    """SCOUT_DASHBOARD_ALLOWED_HOSTS: the public site's domain (behind Caddy, TLS); elsewhere the published
    127.0.0.1 port when it is not the server's own 3001 (sim: 127.0.0.1:13001)."""
    if cfg.get("public"):
        if not cfg.get("domain"):
            raise DeployError("site %s is public but has no domain" % cfg["site"])
        return cfg["domain"]
    if int(pt["dashboard"]) == DASH_PORT:
        return ""
    return "127.0.0.1:%d,localhost:%d" % (pt["dashboard"], pt["dashboard"])


def check_dashboard_image(base_text, img):
    """base.yml writes the dashboard's image out (build_dashboard.py reads it there); it must be the pin."""
    m = re.search(r"^  dashboard:\n(?:(?:    .*)?\n)*?    image: (\S+)", base_text, re.M)
    if not m or m.group(1) != img["python"]:
        raise DeployError("deploy/compose/base.yml's dashboard image %s is not deploy/images.json's python pin %s"
                          % (m.group(1) if m else None, img["python"]))


def _sub(text, mapping):
    for k, v in mapping.items():
        text = text.replace("@@%s@@" % k, str(v))
    left = re.findall(r"@@[A-Z0-9_]+@@", text)
    if left:
        raise DeployError("template placeholder not filled: %s" % ", ".join(sorted(set(left))))
    return text


def _read(name):
    with io.open(os.path.join(TEMPLATES, name), encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------------------------------------
def render(site, ensure_secrets=True):
    """Returns {filename: (text, private)} for the site. Pure apart from generating missing secrets."""
    cfg, tids = site_tenants(site)
    img = images()
    pt = sites.ports(cfg)
    if ensure_secrets:
        ensure_base_secrets(site)
        for tid in tids:
            ensure_tenant_secrets(tid)
    bsec = base_secrets(site)
    for k in BASE_GENERATED:
        if not bsec.get(k):
            raise DeployError("base secret %s missing for site %s (%s)" % (k, site, base_secrets_path(site)))
    sink = uses_sink(cfg, tids)
    out = {}
    manifest = {"site": site, "prefix": cfg["prefix"], "public": bool(cfg.get("public")),
                "profiles": profiles(cfg, tids), "ports": pt, "base_project": sites.base_project(cfg),
                "base_network": sites.base_network(cfg), "tenants": {}}

    pg_nets, sink_nets, decls = [], [], []
    # The dashboard's one secrets file (dashboard/README.md "The secret interface"): these keys and no others.
    dash_env = [("SCOUT_DASH_AUTH_PASSWORD", bsec["SCOUT_DASH_AUTH_PASSWORD"]),
                ("SCOUT_DASHBOARD_SESSION_KEY", bsec["SCOUT_DASHBOARD_SESSION_KEY"])]
    base_env = [("COMPOSE_PROFILES", ",".join(manifest["profiles"]))]
    for k in ("SCOUT_PG_SUPERUSER",) + BASE_GENERATED:
        if k not in DASH_ONLY:
            base_env.append((k, bsec[k]))
    for tid in tids:
        t = tenant.load(tid, site=site)
        sec = tenant.secrets(tid)
        check_dry(t, sec)
        net = sites.tenant_network(cfg, tid)
        key = "t_" + tid
        pg_nets.append("      %s: {}" % key)
        if tenant.is_dry(tid) and sink:
            sink_nets.append("      %s: {}" % key)
        decls.append("  %s:\n    name: %s\n    external: true" % (key, net))
        dash_env.append(("TENANT_%s_DB_DASH_PASSWORD" % tid.upper(), sec["DB_DASH_PASSWORD"]))

        mb = mailbox(t)
        dry = tenant.is_dry(tid)
        if dry:
            mb.update(imap_host="", smtp_host=SINK_HOST, smtp_port=SINK_PORT)
        names = tenant.db_names(tid)
        prefix = "TENANT_%s_" % tid.upper()
        project = sites.tenant_project(cfg, tid)
        tmap = {
            "PROJECT": project, "IMG_N8N": img["n8n"], "IMG_PYTHON": img["python"], "REPO": posix(REPO),
            "DB_N8N": names["n8n"], "ROLE_OWNER": names["owner"], "ENV_PREFIX": prefix,
            "PORT_N8N": sites.n8n_port(t, cfg), "NET_TENANT": net, "N8N_MEM_LIMIT": cfg.get("n8n_mem_limit", "2g"),
            "MAILBOX_ADDRESS": mb["address"], "IMAP_HOST": mb["imap_host"], "IMAP_PORT": mb["imap_port"],
            "SMTP_HOST": mb["smtp_host"], "SMTP_PORT": mb["smtp_port"], "SENDER_NAME": t["sender"]["name"],
        }
        for v in (mb["address"], t["sender"]["name"]):
            if '"' in v or "\\" in v or "$" in v:
                raise DeployError("tenant %s: %r cannot go into a compose file" % (tid, v))
        out["t-%s.compose.yml" % tid] = (_sub(_read("tenant.yml"), tmap), False)
        tenv = [(prefix + "DB_OWNER_PASSWORD", sec["DB_OWNER_PASSWORD"]),
                (prefix + "N8N_ENCRYPTION_KEY", sec["N8N_ENCRYPTION_KEY"]),
                (prefix + "MAILBOX_PASSWORD", DRY_MAILBOX_PASSWORD if dry else sec.get("MAILBOX_PASSWORD", ""))]
        out["t-%s.env" % tid] = (env_text(tenv, "tenant %s on site %s" % (tid, site)), True)
        manifest["tenants"][tid] = {"project": project, "network": net, "n8n_port": tmap["PORT_N8N"],
                                    "slot": t["slot"], "kind": t["kind"], "dry": dry, "databases": names,
                                    "mailbox": {k: v for k, v in mb.items() if k != "address"}}
    if tenant.LEGACY_TENANT in tids:
        base_env.append(("SCOUT_GRAFANA_DB_PASSWORD", tenant.secrets(tenant.LEGACY_TENANT)["DB_DASH_PASSWORD"]))
    else:
        base_env.append(("SCOUT_GRAFANA_DB_PASSWORD", ""))

    bmap = {
        "PROJECT": sites.base_project(cfg), "SITE": site, "TENANT_IDS": ",".join(tids), "REPO": posix(REPO),
        "IMG_POSTGRES": img["postgres"], "IMG_PYTHON": img["python"], "IMG_NOCODB": img["nocodb"],
        "IMG_GRAFANA": img["grafana"], "IMG_CADDY": img["caddy"], "IMG_N8N": img["n8n"],
        "PORT_POSTGRES": pt["postgres"], "PORT_DASHBOARD": pt["dashboard"], "PORT_NOCODB": pt["nocodb"],
        "PORT_GRAFANA": pt["grafana"], "PORT_SINK": pt["sink"], "DOMAIN": cfg.get("domain") or "",
        "NET_BASE": sites.base_network(cfg),
        "POSTGRES_TENANT_NETWORKS": "\n".join(pg_nets), "SINK_TENANT_NETWORKS": "\n".join(sink_nets),
        "TENANT_NETWORK_DECLS": "\n".join(decls),
        "DASH_TLS": "1" if cfg.get("public") else "0", "DASH_TRUST_PROXY": "1" if cfg.get("public") else "0",
        "DASH_ALLOWED_HOSTS": dashboard_hosts(cfg, pt), "DASH_SECRETS_DIR": posix(dash_secrets_dir(site)),
    }
    btext = _read("base.yml")
    check_dashboard_image(btext, img)
    if not cfg.get("public"):
        # Caddy exists only on the public site: not merely profile-gated, absent from the file.
        btext = re.sub(r"(?ms)^  # >>> public site only.*?^  # <<< public site only\n", "", btext)
    out["base.compose.yml"] = (_sub(btext, bmap), False)
    out["base.env"] = (env_text(base_env, "base services on site %s" % site), True)
    out[DASH_SECRETS] = (env_text(dash_env, "the dashboard's secrets on site %s (dashboard/README.md)" % site), "shared")
    out["manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n", False)
    guard.check_site_files(out, bool(cfg.get("public")))   # refuses to write a compose file that breaks a rule
    return out


def generate(site, ensure_secrets=True):
    """Write the rendered files; returns the list of files that changed (empty on a second run)."""
    files = render(site, ensure_secrets=ensure_secrets)
    d = state_dir(site)
    changed = []
    for name, (text, private) in sorted(files.items()):
        if write_if_changed(os.path.join(d, name), text, private=private):
            changed.append(name)
    # A tenant that left the site leaves its files behind only until the next generate.
    keep = set(files)
    for name in os.listdir(d):
        if (name.startswith("t-") and name.endswith((".compose.yml", ".env"))) and name not in keep:
            os.remove(os.path.join(d, name))
            changed.append("-" + name)
    return changed


def manifest(site):
    path = os.path.join(state_dir(site), "manifest.json")
    if not os.path.isfile(path):
        generate(site)
    with io.open(path, encoding="utf-8") as fh:
        return json.load(fh)
