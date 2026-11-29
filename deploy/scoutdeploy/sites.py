"""A site: its config (deploy/sites/<site>.json, docs/tenancy.md section 7), its ports, names and how to reach
its Docker daemon.

Frozen keys of the site config are read as tenancy.md section 7 defines them. W1 adds optional keys, each with a
default that keeps the frozen behaviour:

  ports      {postgres, dashboard, nocodb, grafana, n8n_base, sink}: explicit host ports; default = the
             tenancy.md table (base port + port_offset). The sandbox uses it to fit a whole site into a
             1000-port range.
  grafana    bool, default false: run the operator-only Grafana (profile `grafana`). pc.json sets true.
  n8n_mem_limit  default "2g".

How a site's Docker daemon is reached (never committed; the cloud's address is not in the public repo):
  env SCOUT_SITE_<SITE>_DOCKER_HOST, else deploy/secrets/sites.json {"<site>": {"docker_host": ...,
  "ssh": "deploy@10.77.0.1", "repo": "/opt/scout"}}, else the local daemon. `docker_host` is any DOCKER_HOST
  value, e.g. ssh://deploy@10.77.0.1 -- every docker call then runs on that server.
"""
import io
import json
import os

from .common import DeployError, clean_env, run, secrets_dir, tenant

BASE_PORTS = {"postgres": 5432, "dashboard": 3001, "nocodb": 8080, "grafana": 3000, "n8n_base": 5678, "sink": 2525}


def config(site):
    return tenant.site_config(site)


def ports(cfg):
    off = int(cfg.get("port_offset", 0))
    out = {k: v + off for k, v in BASE_PORTS.items()}
    for k, v in (cfg.get("ports") or {}).items():
        if k not in BASE_PORTS:
            raise DeployError("site %s: unknown port key %r" % (cfg["site"], k))
        out[k] = int(v)
    return out


def n8n_port(t, cfg):
    if not (cfg.get("ports") or {}).get("n8n_base"):
        return tenant.ports(t, cfg)["n8n"]      # the frozen formula, 5678 + port_offset + slot
    return ports(cfg)["n8n_base"] + int(t["slot"])


def base_project(cfg):
    return "%s-base" % cfg["prefix"]


def tenant_project(cfg, tid):
    return "%s-t-%s" % (cfg["prefix"], tid)


def base_network(cfg):
    return "%s_base" % cfg["prefix"]


def tenant_network(cfg, tid):
    return "%s_t_%s" % (cfg["prefix"], tid)


def container(project, service):
    return "%s-%s-1" % (project, service)


def pg_container(cfg):
    return container(base_project(cfg), "postgres")


def n8n_container(cfg, tid):
    return container(tenant_project(cfg, tid), "n8n")


def endpoints():
    path = os.path.join(secrets_dir(), "sites.json")
    if os.path.isfile(path):
        with io.open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def endpoint(site):
    ep = dict(endpoints().get(site) or {})
    env = os.environ.get("SCOUT_SITE_%s_DOCKER_HOST" % site.upper())
    if env:
        ep["docker_host"] = env
    return ep


def docker_host(site):
    return endpoint(site).get("docker_host") or None


def is_remote(site):
    return bool(docker_host(site))


def docker(site, args, **kw):
    """`docker <args>` against the site's daemon (local, or DOCKER_HOST=ssh://... for the cloud)."""
    env = clean_env(kw.pop("env_extra", None), docker_host=docker_host(site))
    return run(["docker"] + list(args), env=env, **kw)


def reachable(site, timeout=15):
    try:
        p = docker(site, ["version", "--format", "{{.Server.Version}}"], check=False, timeout=timeout)
        return p.returncode == 0 and bool(p.stdout.strip())
    except Exception:  # noqa: BLE001 -- unreachable is an answer
        return False


def role_peer(site):
    """The other site of the pair, honouring SCOUT_CLOUD_SITE (W7 runs 'cloud' as the sim site on this PC)."""
    cloud = os.environ.get("SCOUT_CLOUD_SITE") or "cloud"
    if site == "pc":
        return cloud
    if site == cloud:
        return "pc"
    return config(site).get("peer_site") or "pc"
