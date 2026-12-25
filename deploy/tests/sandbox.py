"""The W1 Docker sandbox for deploy/'s tests: two sites on this PC, named for the site roles they play.

  site "pc"   prefix w1ta  ("w1t-a")  127.0.0.1:21000-21099 + n8n 21678+slot
  site "sim"  prefix w1tb  ("w1t-b")  127.0.0.1:21100-21199 + n8n 21778+slot
  "cloud" exists: false, so the sandbox's pc starts active; SCOUT_CLOUD_SITE=sim makes sim pc's peer.

Everything lives in a temp dir: tenants (one dry tenant `drytest`), site configs, deploy secrets, deploy
state, backups. The root .env is replaced by an empty file and every credential variable the shell exports is
blanked BEFORE anything is imported (docs/tenancy.md section 8f): nothing here can reach a real mailbox.
Every container, volume and network is prefixed w1t and removed by teardown().
"""
import json
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEPLOY = os.path.dirname(HERE)
REPO = os.path.dirname(DEPLOY)

PREFIXES = {"pc": "w1ta", "sim": "w1tb"}
PORTS = {
    "pc": {"postgres": 21432, "dashboard": 21001, "nocodb": 21080, "grafana": 21000, "n8n_base": 21678, "sink": 21525},
    "sim": {"postgres": 21532, "dashboard": 21101, "nocodb": 21180, "grafana": 21100, "n8n_base": 21778,
            "sink": 21625},
}
DRY = "drytest"
DRY_PUBLISHED = ["send0001", "followup0001", "mailwatch0001", "digest0001", "enrichment01", "drafting0001",
                 "imaphealth0001"]


def blank_credentials():
    for k in list(os.environ):
        if k.startswith(("NOVASCOUT_", "TENANT_", "ANTHROPIC_", "APOLLO_", "N8N_", "POSTGRES_", "SCOUT_")):
            os.environ[k] = ""
    for k in [k for k in os.environ if os.environ[k] == ""]:
        del os.environ[k]


def setup(root=None):
    blank_credentials()
    root = root or tempfile.mkdtemp(prefix="w1t-sandbox-")
    env_file = os.path.join(root, "empty-root.env")
    open(env_file, "w").close()
    sites_dir = os.path.join(root, "sites")
    os.makedirs(sites_dir, exist_ok=True)
    for name in ("pc", "sim", "cloud"):
        with open(os.path.join(DEPLOY, "sites", name + ".json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        if name in PREFIXES:
            cfg.update(prefix=PREFIXES[name], ports=PORTS[name], grafana=False, n8n_mem_limit="1g")
        if name == "pc":
            cfg["peer_site"] = "sim"
        if name in ("cloud", "sim"):
            # No "cloud" exists until cloud_up runs (here: against sim), so the sandbox pc starts active.
            cfg["exists"] = False
        with open(os.path.join(sites_dir, name + ".json"), "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
    tdir = os.path.join(root, "tenants")
    os.makedirs(os.path.join(tdir, DRY), exist_ok=True)
    with open(os.path.join(REPO, "tenants", "_template", "tenant.json"), encoding="utf-8") as fh:
        t = json.load(fh)
    # market clinical: the template is b2b, but a b2b tenant may only use csv/overture sources (W6) and new-tenant
    # now seeds a b2b tenant's claims. A clinical dry client with the `sites` source is what this test needs.
    t.update(id=DRY, display_name="Dry Test", slot=1, sites=["pc", "sim"], lead_sources=[{"type": "sites"}],
             claims=None, market="clinical")
    t["workflows"] = {"published": DRY_PUBLISHED}
    t["mailbox"] = {"address": "outreach@dryrun.invalid", "zoho_region": "eu"}
    with open(os.path.join(tdir, DRY, "tenant.json"), "w", encoding="utf-8") as fh:
        json.dump(t, fh, indent=2)
    os.environ.update({
        "NOVASCOUT_ENV_FILE": env_file,
        "SCOUT_TENANTS_DIR": tdir,
        "SCOUT_SITES_DIR": sites_dir,
        "SCOUT_DEPLOY_STATE_DIR": os.path.join(root, "state"),
        "SCOUT_DEPLOY_SECRETS_DIR": os.path.join(root, "secrets"),
        "SCOUT_BACKUP_DIR": os.path.join(root, "backups"),
        "SCOUT_CLOUD_SITE": "sim",
        "SCOUT_DEPLOY_QUIET": os.environ.get("SCOUT_DEPLOY_QUIET", ""),
    })
    if DEPLOY not in sys.path:
        sys.path.insert(0, DEPLOY)
    return root


def stub_workflows(root, ids=DRY_PUBLISHED):
    """One tiny workflow per id: a 1-minute Schedule Trigger and a NoOp -- enough to prove a publish really
    registers a trigger (an execution with mode=trigger) and an unpublish really stops it, with no Postgres,
    SMTP or HTTP node that could reach anything."""
    d = os.path.join(root, "workflows")
    os.makedirs(d, exist_ok=True)
    for i in ids:
        wf = {"id": i, "name": "stub " + i, "active": False, "settings": {"executionOrder": "v1"},
              "nodes": [{"id": i + "-t", "name": "Every Minute", "type": "n8n-nodes-base.scheduleTrigger",
                         "typeVersion": 1.2, "position": [0, 0],
                         "parameters": {"rule": {"interval": [{"field": "minutes", "minutesInterval": 1}]}}},
                        {"id": i + "-n", "name": "NoOp", "type": "n8n-nodes-base.noOp", "typeVersion": 1,
                         "position": [220, 0], "parameters": {}}],
              "connections": {"Every Minute": {"main": [[{"node": "NoOp", "type": "main", "index": 0}]]}}}
        with open(os.path.join(d, i + ".json"), "w", encoding="utf-8") as fh:
            json.dump(wf, fh, indent=2)
    return d


def settings_table(pg, tid=DRY):
    """W2's runner postgres/migrate.py is not in this worktree: stand in for it the way dashboard/
    test_tenants_e2e.py does -- migrations 001-033 as the superuser, then what W2 adds and fixes (the
    `site_state` settings key; 033's cluster-wide nova_dashboard loses CONNECT, t_<id>_dash gets the metrics
    views), so site_state has somewhere to go and the dashboard has real views to read."""
    db = "db_" + tid
    if pg.scalar("SELECT to_regclass('metrics.niche_list') IS NOT NULL;", db=db) == "t":
        return
    mig = os.path.join(REPO, "postgres", "migrations")
    sql = "".join(open(os.path.join(mig, f), encoding="utf-8").read() + "\n"
                  for f in sorted(os.listdir(mig)) if f.endswith(".sql") and f[:3] <= "033")
    pg.psql(sql, db=db)
    pg.psql("ALTER TABLE settings DROP CONSTRAINT IF EXISTS settings_key_check;\n"
            "GRANT USAGE ON SCHEMA metrics TO t_{t}_dash;\n"
            "GRANT SELECT ON ALL TABLES IN SCHEMA metrics TO t_{t}_dash;\n"
            "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA metrics_private TO t_{t}_dash;\n"
            # nothing of the cluster-wide role stays in a tenant DB (and so in its dumps: the other site has
            # no nova_dashboard to restore grants to)
            "DROP OWNED BY nova_dashboard;\n".format(t=tid), db=db)
    pg.psql("REVOKE ALL ON DATABASE %s FROM nova_dashboard;" % db)


def teardown(root=None):
    """Remove every w1t container, volume and network this sandbox made. Only names that start with w1t."""
    import subprocess
    env = dict(os.environ, MSYS_NO_PATHCONV="1")

    def names(args):
        return [x for x in subprocess.run(args, capture_output=True, text=True, env=env).stdout.split()
                if x.startswith("w1t")]

    for c in names(["docker", "ps", "-a", "--format", "{{.Names}}"]):
        subprocess.run(["docker", "rm", "-f", "-v", c], capture_output=True, env=env)
    for v in names(["docker", "volume", "ls", "--format", "{{.Name}}"]):
        subprocess.run(["docker", "volume", "rm", v], capture_output=True, env=env)
    for n in names(["docker", "network", "ls", "--format", "{{.Name}}"]):
        subprocess.run(["docker", "network", "rm", n], capture_output=True, env=env)
    if root and os.path.isdir(root) and os.path.basename(root).startswith("w1t-sandbox-"):
        shutil.rmtree(root, ignore_errors=True)
