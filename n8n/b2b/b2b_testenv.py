"""Test helpers: a temp tenants dir with the dry fixture tenant, a temp sites dir, and a builder subprocess.

Never a real tenant: the fixture is `drywsix` (docs/tenancy.md section 2, `dry...` ids), copied from
n8n/b2b/fixtures/ into a temp SCOUT_TENANTS_DIR; the site configs are copies of deploy/sites/ (optionally with
another ollama_base_url, as the e2e uses).
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
FIXTURE = os.path.join(HERE, "fixtures", "drywsix")


def make_tenants(tmp, tid="drywsix", edit=None, ollama_base_url=None):
    tdir = os.path.join(tmp, "tenants")
    sdir = os.path.join(tmp, "sites")
    os.makedirs(tdir, exist_ok=True)
    if not os.path.isdir(sdir):
        shutil.copytree(os.path.join(REPO, "deploy", "sites"), sdir)
        if ollama_base_url:
            for name in os.listdir(sdir):
                p = os.path.join(sdir, name)
                with io.open(p, encoding="utf-8") as fh:
                    cfg = json.load(fh)
                cfg["ollama_base_url"] = ollama_base_url
                with io.open(p, "w", encoding="utf-8") as fh:
                    json.dump(cfg, fh, indent=2)
    dest = os.path.join(tdir, tid)
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.copytree(FIXTURE, dest)
    p = os.path.join(dest, "tenant.json")
    with io.open(p, encoding="utf-8") as fh:
        doc = json.load(fh)
    doc["id"] = tid
    if edit:
        edit(doc)
    with io.open(p, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, ensure_ascii=False)
    return tdir, sdir


def run_build(tmp, tid="drywsix", site="sim", extra_env=None, out=None):
    env = dict(os.environ)
    env.update({"SCOUT_TENANTS_DIR": os.path.join(tmp, "tenants"), "SCOUT_SITES_DIR": os.path.join(tmp, "sites"),
                "SCOUT_TENANT": tid, "SCOUT_SITE": site,
                "SCOUT_BUILD_OUT": out or os.path.join(tmp, "build", site, tid, "workflows")})
    env.update(extra_env or {})
    p = subprocess.run([sys.executable, os.path.join(HERE, "build_workflow.py")], env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    return p.returncode, p.stdout + p.stderr, env["SCOUT_BUILD_OUT"]


def tmpdir(prefix):
    return tempfile.mkdtemp(prefix=prefix)
