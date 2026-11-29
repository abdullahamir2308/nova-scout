"""Bring a site's compose projects up and down: networks, the base project, one project per tenant.

Every compose call names its project (-p) and its file (-f) explicitly, and the env file holding its secrets.
Compose runs where the files are: on this machine for pc/sim; for a remote site (the cloud) deploy/scout.py is
run on the server itself (cloud_up installs it there; `scout.py --site cloud ...` from the PC forwards over SSH).
"""
import os
import shlex
import subprocess

from . import sites
from .common import DeployError, clean_env, log, run, state_dir, tenant, wait_for
from .pg import Pg


def _local(site):
    if sites.is_remote(site):
        raise DeployError("site %s is remote: run this on its server (deploy/scout.py forwards it over SSH)" % site)


def compose(site, project, name, args, check=True, timeout=900):
    _local(site)
    d = state_dir(site)
    f = os.path.join(d, name + ".compose.yml")
    e = os.path.join(d, name + ".env")
    if not os.path.isfile(f):
        raise DeployError("%s not generated (deploy/scout.py generate --site %s)" % (f, site))
    return run(["docker", "compose", "-p", project, "-f", f, "--env-file", e] + list(args), check=check,
               timeout=timeout)


def ensure_network(site, name, label):
    p = sites.docker(site, ["network", "inspect", name, "-f", "{{.Name}}"], check=False)
    if p.returncode == 0:
        return []
    sites.docker(site, ["network", "create", "--driver", "bridge", "--label", "scout.site=" + site,
                        "--label", "scout.role=" + label, name])
    return ["network " + name]


def remove_network(site, name):
    p = sites.docker(site, ["network", "inspect", name, "-f", "{{.Name}}"], check=False)
    if p.returncode == 0:
        sites.docker(site, ["network", "rm", name])
        return True
    return False


def connect(site, network, container_name):
    """Attach a running base container (postgres, the sink) to a tenant network now, so a new tenant does not
    need postgres recreated; the base compose file lists the network too, so the next `up` keeps it."""
    p = sites.docker(site, ["inspect", "-f", "{{json .NetworkSettings.Networks}}", container_name], check=False)
    if p.returncode != 0:
        return []
    if ('"%s"' % network) in p.stdout:
        return []
    alias = container_name.split("-")[-2] if container_name.count("-") >= 2 else container_name
    alias = "smtp-sink" if container_name.endswith("smtp-sink-1") else alias
    sites.docker(site, ["network", "connect", "--alias", alias, network, container_name])
    return ["%s joined %s" % (container_name, network)]


def running_containers(site, project):
    p = sites.docker(site, ["ps", "--filter", "label=com.docker.compose.project=" + project, "--format",
                            "{{.Names}}\t{{.ID}}\t{{.Status}}"], check=False)
    out = {}
    for ln in p.stdout.splitlines():
        if ln.strip():
            n, i, s = ln.split("\t")
            out[n] = {"id": i, "status": s}
    return out


def base_up(site):
    _local(site)
    cfg = sites.config(site)
    changed = ensure_network(site, sites.base_network(cfg), "base")
    for tid in tenant.list_tenants(site):
        changed += ensure_network(site, sites.tenant_network(cfg, tid), "tenant")
    before = running_containers(site, sites.base_project(cfg))
    compose(site, sites.base_project(cfg), "base", ["up", "-d", "--remove-orphans"])
    pg = Pg(site, cfg)
    wait_for(pg.ready, 120, what="postgres on %s" % site)
    after = running_containers(site, sites.base_project(cfg))
    if {k: v["id"] for k, v in before.items()} != {k: v["id"] for k, v in after.items()}:
        changed.append("base containers (re)created on %s" % site)
    return changed


def tenant_up(site, tid):
    _local(site)
    cfg = sites.config(site)
    proj = sites.tenant_project(cfg, tid)
    before = running_containers(site, proj)
    compose(site, proj, "t-" + tid, ["up", "-d", "--remove-orphans"])
    after = running_containers(site, proj)
    if {k: v["id"] for k, v in before.items()} != {k: v["id"] for k, v in after.items()}:
        return ["tenant %s containers (re)created on %s" % (tid, site)]
    return []


def tenant_down(site, tid, volumes=False):
    _local(site)
    cfg = sites.config(site)
    args = ["down", "--remove-orphans"] + (["-v"] if volumes else [])
    compose(site, sites.tenant_project(cfg, tid), "t-" + tid, args, check=False)


def base_down(site, volumes=False):
    _local(site)
    cfg = sites.config(site)
    compose(site, sites.base_project(cfg), "base", ["down", "--remove-orphans"] + (["-v"] if volumes else []),
            check=False)


def stop_container(site, name):
    sites.docker(site, ["stop", "-t", "30", name], check=False, timeout=120)


def start_container(site, name):
    sites.docker(site, ["start", name], timeout=120)


def remote_scout(site, argv):
    """Run deploy/scout.py with argv on the site's server over SSH (deploy/secrets/sites.json `ssh`, `repo`)."""
    ep = sites.endpoint(site)
    if not ep.get("ssh"):
        raise DeployError("site %s has no ssh endpoint in deploy/secrets/sites.json" % site)
    cmd = "cd %s && python3 deploy/scout.py %s" % (shlex.quote(ep.get("repo", "/opt/scout")),
                                                    " ".join(shlex.quote(a) for a in argv))
    log("  [%s] ssh %s %s" % (site, ep["ssh"], cmd))
    return subprocess.call(["ssh", "-o", "BatchMode=yes", ep["ssh"], cmd], env=clean_env())
