"""One tenant's n8n on a site: owner setup, credentials, workflow import, publish/unpublish -- all headless and
all idempotent (a second run with nothing new changes nothing: no import, no re-publish, no credential write).

Publishing is n8n's own REST API called from inside the container (n8n_rest.js says why, and what was measured).
Workflow state is read from the tenant's n8n database (workflow_entity), which is what n8n itself trusts.
"""
import hashlib
import io
import json
import os

from . import sites
from .common import DEPLOY, DeployError, log, tenant, wait_for
from .pg import Pg, lit

REST_JS = os.path.join(DEPLOY, "scoutdeploy", "n8n_rest.js")


class N8n(object):
    def __init__(self, site, tid, cfg=None, pg=None):
        self.site, self.tid = site, tid
        self.cfg = cfg or sites.config(site)
        self.container = sites.n8n_container(self.cfg, tid)
        self.pg = pg or Pg(site, self.cfg)
        self.db = tenant.db_names(tid)["n8n"]
        sec = tenant.secrets(tid)
        self.email = sec.get("N8N_OWNER_EMAIL") or "owner@%s.scout.invalid" % tid
        self.password = sec.get("N8N_OWNER_PASSWORD") or ""

    # -------------------------------------------------------------------------------------------------
    def running(self):
        p = sites.docker(self.site, ["inspect", "-f", "{{.State.Running}}", self.container], check=False, timeout=30)
        return p.returncode == 0 and p.stdout.strip() == "true"

    def healthy(self):
        p = sites.docker(self.site, ["exec", self.container, "node", "-e",
                                     "fetch('http://127.0.0.1:5678/healthz').then(r=>process.exit(r.ok?0:1))"
                                     ".catch(()=>process.exit(1))"], check=False, timeout=30)
        return p.returncode == 0

    def wait_healthy(self, timeout=240):
        wait_for(self.healthy, timeout, interval=2, what="n8n of %s on %s" % (self.tid, self.site))

    def rest(self, ops, login=True):
        if not self.password:
            raise DeployError("tenant %s has no N8N_OWNER_PASSWORD" % self.tid)
        with io.open(REST_JS, encoding="utf-8") as fh:
            js = fh.read()
        if login:
            ops = [{"op": "login"}] + list(ops)
        src = "const INPUT = %s;\n%s" % (json.dumps({"email": self.email, "password": self.password, "ops": ops}), js)
        p = sites.docker(self.site, ["exec", "-i", self.container, "node", "-"], input=src, check=False, timeout=120)
        try:
            out = json.loads(p.stdout)
        except ValueError:
            raise DeployError("n8n REST helper on %s/%s printed no JSON: %s %s" % (self.site, self.tid,
                                                                                  p.stdout[-300:], p.stderr[-300:]))
        if not out.get("ok"):
            raise DeployError("n8n REST on %s/%s failed: %s" % (self.site, self.tid,
                                                                json.dumps(out.get("results") or out)[-800:]))
        return out["results"][1:] if login else out["results"]

    def owner_ready(self):
        # /healthz answers before n8n has created its tables on a first start: no table yet = not ready.
        if self.pg.scalar("SELECT to_regclass('public.\"user\"') IS NOT NULL;", db=self.db) != "t":
            return False
        return self.pg.scalar("SELECT count(*) FROM \"user\" WHERE \"roleSlug\" = 'global:owner' AND password IS "
                              "NOT NULL;", db=self.db) not in (None, "0")

    def ensure_owner(self):
        """The owner account (operator only), set up through n8n's own setup call. Judged by the database, not by
        /rest/settings: right after start n8n can report setup as not needed before it has seeded the owner
        shell (measured on the first sandbox run)."""
        if self.owner_ready():
            return []

        def attempt():
            self.rest([{"op": "setup"}], login=False)
            return self.owner_ready()
        wait_for(attempt, 120, interval=3, what="n8n owner setup on %s/%s" % (self.site, self.tid))
        return ["n8n owner set up for %s" % self.tid]

    # -------------------------------------------------------------------------------------------------
    def workflows(self):
        """{id: {active, versionId, activeVersionId, sha}} from the tenant's n8n database."""
        if not self.pg.db_exists(self.db):
            return {}
        if self.pg.scalar("SELECT to_regclass('public.workflow_entity') IS NOT NULL;", db=self.db) != "t":
            return {}
        rows = self.pg.rows("SELECT id, active, \"versionId\", coalesce(\"activeVersionId\", ''), "
                            "coalesce(meta::jsonb->>'scoutSha', '') FROM workflow_entity WHERE NOT \"isArchived\";",
                            db=self.db)
        return {r[0]: {"active": r[1] == "t", "versionId": r[2], "activeVersionId": r[3] or None, "sha": r[4]}
                for r in rows}

    def published(self):
        """Ids whose published version is the current one (what a UI publish leaves)."""
        return sorted(i for i, w in self.workflows().items() if w["active"] and w["activeVersionId"])

    def import_workflows(self, files):
        """Import each workflow JSON file whose content n8n does not already hold. The file's sha256 is kept in
        the workflow's meta.scoutSha (n8n stores meta as given), so an unchanged file is never re-imported --
        an import unpublishes (n8n 2.44.6 stops the triggers), so not importing is what keeps a second run
        from touching anything. Returns the ids imported."""
        have = self.workflows()
        batch = []
        for path in files:
            with io.open(path, encoding="utf-8") as fh:
                raw = fh.read()
            wf = json.loads(raw)
            sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            if not wf.get("id"):
                raise DeployError("%s has no workflow id" % path)
            if have.get(wf["id"], {}).get("sha") == sha:
                continue
            wf.setdefault("meta", {})
            wf["meta"] = dict(wf["meta"] or {}, scoutSha=sha)
            wf["active"] = False
            batch.append(wf)
        if not batch:
            return []
        name = "/tmp/scout_import_%s.json" % hashlib.sha1(os.urandom(8)).hexdigest()[:10]
        sites.docker(self.site, ["exec", "-i", self.container, "sh", "-c", "umask 077 && cat > " + name],
                     input=json.dumps(batch))
        try:
            sites.docker(self.site, ["exec", self.container, "n8n", "import:workflow", "--input=" + name], timeout=300)
        finally:
            sites.docker(self.site, ["exec", self.container, "rm", "-f", name], check=False)
        ids = [w["id"] for w in batch]
        log("  imported %d workflow(s) into %s/%s: %s" % (len(ids), self.site, self.tid, ", ".join(ids)))
        return ids

    def apply_published(self, want):
        """Make exactly `want` published (ids not present are reported, not invented). Unpublish first, so a
        mistake can only ever leave less running. Returns (changes, missing)."""
        have = self.workflows()
        want = list(want)
        missing = [i for i in want if i not in have]
        ops = []
        for i, w in sorted(have.items()):
            if i not in want and w["active"]:
                ops.append({"op": "deactivate", "id": i})
        for i in want:
            w = have.get(i)
            if w and not (w["active"] and w["activeVersionId"] == w["versionId"]):
                ops.append({"op": "activate", "id": i})
        if ops:
            res = self.rest(ops)
            bad = [r for r in res if (r["op"] == "activate" and not r.get("active")) or
                   (r["op"] == "deactivate" and r.get("active"))]
            if bad:
                raise DeployError("n8n %s/%s: %s" % (self.site, self.tid, json.dumps(bad)[:600]))
        after = self.published()
        if sorted(set(want) - set(missing)) != after:
            raise DeployError("n8n %s/%s published %s, wanted %s" % (self.site, self.tid, after,
                                                                    sorted(set(want) - set(missing))))
        return ["%s %s" % (o["op"], o["id"]) for o in ops], missing

    def unpublish(self, ids):
        have = self.workflows()
        ops = [{"op": "deactivate", "id": i} for i in ids if have.get(i, {}).get("active")]
        if ops:
            self.rest(ops)
        still = [i for i in ids if self.workflows().get(i, {}).get("active")]
        if still:
            raise DeployError("n8n %s/%s: still published after unpublish: %s" % (self.site, self.tid, still))
        return ["deactivate %s" % o["id"] for o in ops]

    def running_executions(self, ids):
        if not ids or self.pg.scalar("SELECT to_regclass('public.execution_entity') IS NOT NULL;", db=self.db) != "t":
            return 0
        return int(self.pg.scalar("SELECT count(*) FROM execution_entity WHERE status = 'running' AND "
                                  "\"workflowId\" IN (%s);" % ",".join(lit(i) for i in ids), db=self.db) or 0)

    # -------------------------------------------------------------------------------------------------
    def export_credential(self, cid):
        name = "/tmp/scout_cred_%s.json" % hashlib.sha1(os.urandom(8)).hexdigest()[:10]
        p = sites.docker(self.site, ["exec", self.container, "n8n", "export:credentials", "--id=" + cid,
                                     "--decrypted", "--output=" + name], check=False, timeout=120)
        try:
            if p.returncode != 0:
                return None
            q = sites.docker(self.site, ["exec", self.container, "cat", name], check=False)
            if q.returncode != 0:
                return None
            d = json.loads(q.stdout)
            return d[0] if isinstance(d, list) and d else (d if isinstance(d, dict) else None)
        finally:
            sites.docker(self.site, ["exec", self.container, "rm", "-f", name], check=False)

    def ensure_credentials(self, creds):
        """Import the credentials whose stored (decrypted) data differs from what is wanted. Returns ids written."""
        todo = []
        for c in creds:
            cur = self.export_credential(c["id"])
            if cur and cur.get("type") == c["type"] and cur.get("name") == c["name"] and \
                    all(cur.get("data", {}).get(k) == v for k, v in c["data"].items()):
                continue
            todo.append(c)
        if not todo:
            return []
        name = "/tmp/scout_creds_%s.json" % hashlib.sha1(os.urandom(8)).hexdigest()[:10]
        sites.docker(self.site, ["exec", "-i", self.container, "sh", "-c", "umask 077 && cat > " + name],
                     input=json.dumps(todo))
        try:
            sites.docker(self.site, ["exec", self.container, "n8n", "import:credentials", "--input=" + name],
                         timeout=180)
        finally:
            sites.docker(self.site, ["exec", self.container, "rm", "-f", name], check=False)
        return [c["id"] for c in todo]


def credentials_for(t, sec, mb, dry):
    """The n8n credentials the workflows reference by id (n8n/sendtrack/provision_credentials.py's set, plus
    Anthropic and Apollo when the tenant has keys), for this tenant. A dry tenant's SMTP is the site's sink,
    its IMAP an address that cannot resolve; it never holds a mailbox password."""
    names = tenant.db_names(t["id"])
    out = [{"id": "novascoutPg01", "name": "Postgres - %s" % names["data"], "type": "postgres",
            "data": {"host": "postgres", "database": names["data"], "user": names["owner"],
                     "password": sec["DB_OWNER_PASSWORD"], "port": 5432, "ssl": "disable", "sshTunnel": False}}]
    if dry:
        out.append({"id": "novascoutSmtp01", "name": "SMTP - dry-run sink (never delivers)", "type": "smtp",
                    "data": {"user": "dryrun", "password": "dryrun", "host": "smtp-sink", "port": 2525,
                             "secure": False, "disableStartTls": True, "hostName": ""}})
        out.append({"id": "novascoutImap01", "name": "IMAP - dry-run (no mailbox)", "type": "imap",
                    "data": {"user": mb["address"], "password": "dryrun", "host": "imap.dryrun.invalid",
                             "port": 993, "secure": True, "allowUnauthorizedCerts": False}})
        return out
    if sec.get("MAILBOX_PASSWORD"):
        out.append({"id": "novascoutSmtp01", "name": "SMTP - outreach mailbox", "type": "smtp",
                    "data": {"user": mb["address"], "password": sec["MAILBOX_PASSWORD"], "host": mb["smtp_host"],
                             "port": mb["smtp_port"], "secure": mb["smtp_port"] == 465, "disableStartTls": False,
                             "hostName": ""}})
        out.append({"id": "novascoutImap01", "name": "IMAP - outreach mailbox", "type": "imap",
                    "data": {"user": mb["address"], "password": sec["MAILBOX_PASSWORD"], "host": mb["imap_host"],
                             "port": mb["imap_port"], "secure": True, "allowUnauthorizedCerts": False}})
    if sec.get("ANTHROPIC_API_KEY"):
        out.append({"id": "novascoutAnthropic01", "name": "Anthropic - Nova Scout", "type": "anthropicApi",
                    "data": {"apiKey": sec["ANTHROPIC_API_KEY"], "url": "https://api.anthropic.com", "header": False}})
    if sec.get("APOLLO_KEY"):
        out.append({"id": "novascoutApollo01", "name": "Apollo - x-api-key", "type": "httpHeaderAuth",
                    "data": {"name": "x-api-key", "value": sec["APOLLO_KEY"]}})
    return out
