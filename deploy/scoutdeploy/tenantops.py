"""new-tenant and remove-tenant (docs/CLOUD_PLAN.md W1; docs/tenancy.md sections 2-7).

new_tenant is idempotent: every step checks before it writes (secrets are only ever added, roles keep a
matching password, compose leaves running containers alone, workflows already in n8n are not re-imported,
published ones are not re-published, credentials equal to what is wanted are not rewritten), and it returns the
list of what it changed -- empty on a second run, which deploy/tests/test_sandbox_e2e.py proves.
"""
import glob
import os
import shutil
import sys

from . import control, sites, stack
from .common import REPO, DeployError, clean_env, log, run, state_dir, tenant
from .generate import (base_secrets, check_dry, ensure_tenant_secrets, generate, mailbox, uses_sink)
from .n8n import N8n, credentials_for
from .pg import Pg, lit

MIGRATE = os.path.join(REPO, "postgres", "migrate.py")          # W2
BUILD_TENANT = os.path.join(REPO, "n8n", "build_tenant.py")     # W2
SYNC_SETTINGS = os.path.join(REPO, "n8n", "sendtrack", "sync_settings.py")   # W2: tenant.json -> settings
SEED_B2B = os.path.join(REPO, "n8n", "b2b", "seed_tenant.py")                 # W6: b2b niche + claims
STANDBY_OFF = set(tenant.SENDING_SET) | set(tenant.PIPELINE_SET)


def desired_published(t, state):
    """docs/tenancy.md section 6: active -> exactly tenant.workflows.published; anything else -> the same minus
    SENDING_SET and PIPELINE_SET (imaphealth0001 stays on both)."""
    pub = list(t["workflows"]["published"])
    return pub if state == "active" else [w for w in pub if w not in STANDBY_OFF]


def site_state_value(state):
    return "active" if state == "active" else "standby"


def write_site_state(pg, tid, state):
    """settings.site_state in the tenant database (W3's guards read it; a missing row refuses). Written only
    here. Returns what changed; reports, without failing, a database that has no settings table yet."""
    db = tenant.db_names(tid)["data"]
    if pg.scalar("SELECT to_regclass('public.settings') IS NOT NULL;", db=db) != "t":
        log("  WARN %s has no settings table yet (migrations not applied): site_state not written -- W3's "
            "guards fail closed on a missing row" % db)
        return []
    v = site_state_value(state)
    r = pg.psql("INSERT INTO settings (key, value) VALUES ('site_state', %s) ON CONFLICT (key) DO UPDATE SET "
                "value = EXCLUDED.value, updated_at = now() WHERE settings.value IS DISTINCT FROM EXCLUDED.value "
                "RETURNING 1;" % lit(v), db=db).stdout.strip()
    return ["settings.site_state=%s in %s" % (v, db)] if r else []


def read_site_state(pg, tid):
    db = tenant.db_names(tid)["data"]
    if not pg.db_exists(db) or pg.scalar("SELECT to_regclass('public.settings') IS NOT NULL;", db=db) != "t":
        return None
    return pg.scalar("SELECT value FROM settings WHERE key = 'site_state';", db=db)


def own_state(site, pg):
    lk = control.get_lock(pg)
    return lk["state"] if lk else "standby"


def initial_state(site):
    """The state a site's lock starts in: the PC is active while no cloud exists (tenancy.md section 6);
    everything else starts standby and becomes active only through a switch."""
    if site == "pc":
        peer = sites.role_peer("pc")
        try:
            if not sites.config(peer).get("exists"):
                return "active"
        except (OSError, ValueError):
            return "active"
    return "standby"


def ensure_base(site):
    """Base services up, control DB migrated, this site's lock row present. Returns (pg, changes)."""
    if sites.is_remote(site):
        raise DeployError("site %s is remote: run deploy/scout.py on its server" % site)
    changed = generate(site)
    changed += stack.base_up(site)
    pg = Pg(site)
    changed += control.ensure(pg, base_secrets(site))
    changed += control.init_lock(pg, initial_state(site), sites.role_peer(site), "initial state")
    return pg, changed


def run_optional(script, argv, what, env_extra):
    if not os.path.isfile(script):
        log("  SKIP %s: %s does not exist yet (W2 writes it) -- run `python %s %s` when it does"
            % (what, os.path.relpath(script, REPO), os.path.relpath(script, REPO), " ".join(argv)))
        return None
    p = run([sys.executable, script] + argv, env=clean_env(env_extra), check=False, timeout=1800)
    tail = (p.stdout + p.stderr).strip().splitlines()[-3:]
    if p.returncode != 0:
        raise DeployError("%s failed (%d):\n%s" % (what, p.returncode, "\n".join(tail)))
    log("  %s: %s" % (what, tail[-1] if tail else "ok"))
    return p


def child_env(site, tid, cfg, superuser):
    """The environment new-tenant's child scripts (migrate, settings sync, b2b seed, build) run with. The
    NOVASCOUT_* pair matters for amitrix only: its scripts default to the pre-tenancy container AND database
    (nova-scout-postgres-1 / novascout); on a deploy/ site both must be the site's (W7 cutover: without
    NOVASCOUT_DB the settings sync looked for `novascout` in the new container). Other tenants never read
    them (rule T7)."""
    env = {"SCOUT_TENANT": tid, "SCOUT_SITE": site, "SCOUT_PG_CONTAINER": sites.pg_container(cfg),
           "NOVASCOUT_PG_CONTAINER": sites.pg_container(cfg), "NOVASCOUT_DB": tenant.db_names(tid)["data"],
           "SCOUT_PG_SUPERUSER": superuser}
    for k in ("SCOUT_TENANTS_DIR", "SCOUT_SITES_DIR"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


def new_tenant(site, tid, workflows_dir=None, import_workflows=True, publish=True, migrate=True):
    tenant.validate_id(tid)
    t = tenant.load(tid, site=site)
    dry = tenant.is_dry(tid)
    added = ensure_tenant_secrets(tid)
    for k, n in sorted(added.items()):
        log("  generated TENANT_%s_%s (%d characters)" % (tid.upper(), k, n))
    sec = tenant.secrets(tid)
    check_dry(t, sec)
    if not dry and not sec.get("MAILBOX_PASSWORD"):
        log("  WARN no TENANT_%s_MAILBOX_PASSWORD yet: the sidecars and SMTP/IMAP credentials stay unconfigured "
            "(fail closed) until it is in tenants/%s/secrets.env" % (tid.upper(), tid))
    changed = ["secret " + k for k in added]

    pg, ch = ensure_base(site)
    changed += ch
    cfg = sites.config(site)
    names = tenant.db_names(tid)
    changed += pg.ensure_role(names["owner"], sec["DB_OWNER_PASSWORD"])
    changed += pg.ensure_role(names["dash"], sec["DB_DASH_PASSWORD"],
                              attrs="LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT",
                              settings={"default_transaction_read_only": "on", "statement_timeout": "15s"})
    changed += pg.ensure_db(names["data"], names["owner"], connect=(names["dash"],))
    changed += pg.ensure_db(names["n8n"], names["owner"])
    changed += control.register(pg, t, sites.n8n_port(t, cfg), dry)

    net = sites.tenant_network(cfg, tid)
    changed += stack.ensure_network(site, net, "tenant")
    changed += stack.connect(site, net, sites.pg_container(cfg))
    if dry and uses_sink(cfg, [tid]):
        changed += stack.connect(site, net, sites.container(sites.base_project(cfg), "smtp-sink"))
    changed += stack.tenant_up(site, tid)

    env_extra = child_env(site, tid, cfg, pg.superuser)
    if migrate:
        run_optional(MIGRATE, ["--tenant", tid, "--site", site], "migrations", env_extra)
        # W7: the runtime settings (operator address, opt-out line, caps, GPU gate...) -- without them a client
        # tenant's Send refuses every email (fail-closed) -- and, for a b2b tenant, its niche and claims library.
        # Both are idempotent (an unchanged re-run writes nothing). site_state is written below, never by the sync.
        run_optional(SYNC_SETTINGS, ["--tenant", tid, "--site", site], "settings sync", env_extra)
        if t.get("market") == "b2b":
            run_optional(SEED_B2B, ["--tenant", tid, "--container", pg.container,
                                    "--db", tenant.db_names(tid)["data"], "--user", pg.superuser],
                         "b2b niche + claims seed", env_extra)

    state = own_state(site, pg)
    changed += write_site_state(pg, tid, state)

    n = N8n(site, tid, cfg, pg)
    n.wait_healthy()
    changed += n.ensure_owner()
    written = n.ensure_credentials(credentials_for(t, sec, mailbox(t), dry))
    changed += ["credential " + c for c in written]

    if import_workflows:
        wdir = workflows_dir
        if wdir is None:
            wdir = os.path.join(REPO, "build", site, tid, "workflows")
            run_optional(BUILD_TENANT, ["--tenant", tid, "--site", site], "workflow build", env_extra)
        files = sorted(glob.glob(os.path.join(wdir, "*.json")))
        if not files:
            log("  SKIP import: no workflow files in %s" % wdir)
        changed += ["import " + i for i in n.import_workflows(files)]
    if publish:
        want = desired_published(t, state)
        ch, missing = n.apply_published(want)
        changed += ch
        if missing:
            log("  WARN tenant.workflows.published names %s, not in this n8n (not built/imported?)"
                % ", ".join(missing))
    log("new-tenant %s on %s: %s" % (tid, site, "%d change(s)" % len(changed) if changed else "nothing to change"))
    for c in changed:
        log("  changed: " + c)
    return changed


def remove_tenant(site, tid, keep_files=False):
    """Dry-run tenants only: containers, volumes, network, databases, roles, registry row, state files and (unless
    keep_files) tenants/<id>/. Refuses any id that does not start with `dry`."""
    tenant.validate_id(tid)
    if not tenant.is_dry(tid):
        raise DeployError("remove-tenant refuses %r: only dry-run tenants (id starting with 'dry') can be removed "
                          "by script; a real tenant's data is removed by hand, deliberately" % tid)
    cfg = sites.config(site)
    pg = Pg(site, cfg)
    names = tenant.db_names(tid)
    if os.path.isfile(os.path.join(state_dir(site), "t-%s.compose.yml" % tid)):
        stack.tenant_down(site, tid, volumes=True)
    net = sites.tenant_network(cfg, tid)
    for c in (sites.pg_container(cfg), sites.container(sites.base_project(cfg), "smtp-sink")):
        sites.docker(site, ["network", "disconnect", "-f", net, c], check=False)
    stack.remove_network(site, net)
    if pg.ready():
        # the databases and every copy a restore or a verify left beside them (<db>__prev, __incoming, __verify):
        # the owner role cannot be dropped while it owns any of them
        for db in [r[0] for r in pg.rows("SELECT datname FROM pg_database ORDER BY 1;")]:
            if db.split("__", 1)[0] in (names["data"], names["n8n"]):
                pg.drop_db(db)
        pg.drop_role(names["owner"])
        pg.drop_role(names["dash"])
        if pg.db_exists(control.CONTROL_DB):
            control.unregister(pg, tid)
    d = tenant.tenant_dir(tid)
    if not keep_files and os.path.isdir(d):
        shutil.rmtree(d)
    if not keep_files:
        generate(site, ensure_secrets=False)
    log("removed dry tenant %s from %s" % (tid, site))
