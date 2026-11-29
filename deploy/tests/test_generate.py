"""The generator and the port/image guard, without Docker (python deploy/tests/test_generate.py).

Renders pc, sim and cloud for a dry tenant and client zero into temp dirs and checks: image pins equal the root
docker-compose.yml's; the guard passes, and refuses every kind of public port; Caddy only on the public site;
network isolation; the sidecars' containment; no secret in a compose file; T7 (no NOVASCOUT_* value reaches a
non-amitrix tenant's files); a dry tenant refuses a mailbox password; slot collisions refused; idempotent writes.
"""
import io
import json
import os
import re
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sandbox  # noqa: E402

FAKE = "W1T-AMBIENT-SHOULD-NEVER-APPEAR"
N = [0]


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)
    N[0] += 1


def main():
    root = tempfile.mkdtemp(prefix="w1t-gen-")
    try:
        sandbox.setup(root)
        # The ambient trap, on purpose: the shell and the root .env both carry identity and credentials.
        for k in ("NOVASCOUT_SENDER_NAME", "NOVASCOUT_MAILBOX_PASSWORD", "NOVASCOUT_MAILBOX_ADDRESS",
                  "NOVASCOUT_SMTP_HOST", "NOVASCOUT_IMAP_HOST", "NOVASCOUT_OPERATOR_EMAIL"):
            os.environ[k] = FAKE + "-" + k
        with open(os.environ["NOVASCOUT_ENV_FILE"], "w") as fh:
            fh.write("NOVASCOUT_MAILBOX_PASSWORD=%s-file\nNOVASCOUT_SENDER_NAME=%s-file\n" % (FAKE, FAKE))
        shutil.copytree(os.path.join(sandbox.REPO, "tenants", "amitrix"),
                        os.path.join(os.environ["SCOUT_TENANTS_DIR"], "amitrix"))
        from scoutdeploy import generate, guard, sites
        from scoutdeploy.common import DeployError, images, tenant
        import importlib.util
        spec = importlib.util.spec_from_file_location("w1t_build_dashboard",
                                                      os.path.join(sandbox.REPO, "dashboard", "build_dashboard.py"))
        bd = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bd)

        # -- image pins
        with io.open(os.path.join(sandbox.REPO, "docker-compose.yml"), encoding="utf-8") as fh:
            root_imgs = set(re.findall(r"^\s+image:\s*(\S+)", fh.read(), re.M))
        imgs = images()
        check(root_imgs <= set(imgs.values()), "deploy/images.json lacks a root pin: %s" % (root_imgs - set(imgs.values())))
        check(re.match(r"^caddy:2\.\d+\.\d+-alpine@sha256:[0-9a-f]{64}$", imgs["caddy"]), "caddy pin")

        rendered = {}
        for site in ("pc", "sim", "cloud"):
            files = generate.render(site)
            rendered[site] = files
            public = bool(sites.config(site).get("public"))
            check(guard.check_site_files(files, public) >= 2, "guard ran on %s" % site)
            base = files["base.compose.yml"][0]
            svcs = guard.services(base)
            check(("caddy" in svcs) == public, "caddy present iff public (%s)" % site)
            if public:
                check(guard.ports_of(svcs["caddy"]) == ["80:80", "443:443"], "caddy ports")
            for name, (text, _) in files.items():
                if name.endswith(".compose.yml"):
                    for img in re.findall(r"^    image:\s*(\S+)", text, re.M):
                        check(img in imgs.values(), "%s/%s: image %s pinned" % (site, name, img))
            tids = tenant.list_tenants(site)
            pg_block = svcs["postgres"]
            for tid in tids:
                check("      t_%s: {}" % tid in pg_block, "postgres joins %s's network on %s" % (tid, site))
                tt = files["t-%s.compose.yml" % tid][0]
                ts = guard.services(tt)
                check(sorted(ts) == ["imap-health", "n8n", "smtp-send"], "tenant services %s" % sorted(ts))
                for s in ("imap-health", "smtp-send"):
                    b = ts[s]
                    check('user: "65534:65534"' in b and "read_only: true" in b and ":ro" in b and
                          not guard.ports_of(b) and "mem_limit" in b, "%s containment on %s" % (s, site))
                check(re.findall(r"^  (\w+):\n    name: (\S+)", tt.split("\nnetworks:\n", 1)[1], re.M) ==
                      [("tenant", sites.tenant_network(sites.config(site), tid))], "tenant network only")
                check(tt.count("- tenant") == 3, "every tenant service on the tenant network only")
                names = tenant.db_names(tid)
                check("DB_POSTGRESDB_DATABASE: %s" % names["n8n"] in tt and
                      "DB_POSTGRESDB_USER: %s" % names["owner"] in tt, "n8n db/user")
                t = tenant.load(tid, site=site)
                check('"127.0.0.1:%d:5678"' % sites.n8n_port(t, sites.config(site)) in tt, "n8n port")
                # no secret value in any compose file
                sec = tenant.secrets(tid)
                for k in ("DB_OWNER_PASSWORD", "N8N_ENCRYPTION_KEY", "DB_DASH_PASSWORD", "N8N_OWNER_PASSWORD"):
                    check(sec[k] not in tt and sec[k] not in base, "%s of %s not in a compose file" % (k, tid))
                env = files["t-%s.env" % tid][0]
                check(files["t-%s.env" % tid][1] is True, "tenant env file private")
                check(("TENANT_%s_DB_DASH_PASSWORD" % tid.upper()) not in env, "dash password not in tenant env")
                if tenant.is_dry(tid):
                    check('NOVASCOUT_SMTP_HOST: "smtp-sink"' in tt and 'NOVASCOUT_IMAP_HOST: ""' in tt,
                          "dry tenant -> sink, no IMAP")
                    check("      t_%s: {}" % tid in svcs["smtp-sink"], "sink joins the dry tenant's network")
                    for name, (text, _) in files.items():
                        if tid in name:
                            check(FAKE not in text, "T7: no ambient value in %s/%s" % (site, name))
                else:
                    check("smtp-sink" not in svcs or ("      t_%s: {}" % tid) not in svcs["smtp-sink"],
                          "the sink never joins a real tenant's network")
            dash = svcs["dashboard"]
            check("OWNER_PASSWORD" not in dash and "MAILBOX" not in dash and "SUPERUSER" not in dash and
                  "SCOUT_CONTROL_DB_PASSWORD" not in dash, "dashboard gets no owner/mailbox/superuser secret")
            check('user: "65534:65534"' in dash and "read_only: true" in dash and "mem_limit: 128m" in dash,
                  "dashboard containment")
            # W5's interface (dashboard/README.md "The secret interface"), checked by W5's own guard too.
            bd.check_tenant_service(dash, imgs["python"])
            check("SCOUT_DASHBOARD_MODE: tenants" in dash and "SCOUT_DASH_SECRETS_FILE: /run/scout-dash/secrets.env"
                  in dash and "${" not in dash, "dashboard: tenants mode, one secrets file, no interpolated secret")
            want = ({"tls": "1", "proxy": "1", "hosts": "app.amitrixlabs.com"} if public else
                    {"tls": "0", "proxy": "0", "hosts": "127.0.0.1:%d,localhost:%d" % ((sites.ports(sites.config(site))
                                                                                     ["dashboard"],) * 2)})
            check('SCOUT_DASHBOARD_TLS: "%s"' % want["tls"] in dash and 'SCOUT_DASHBOARD_TRUST_PROXY: "%s"' %
                  want["proxy"] in dash and 'SCOUT_DASHBOARD_ALLOWED_HOSTS: "%s"' % want["hosts"] in dash,
                  "dashboard TLS/proxy/hosts on %s" % site)
            dsec = files[generate.DASH_SECRETS]
            keys = [ln.split("=", 1)[0] for ln in dsec[0].splitlines() if ln and not ln.startswith("#")]
            check(dsec[1] == "shared" and sorted(keys) == sorted(
                ["SCOUT_DASH_AUTH_PASSWORD", "SCOUT_DASHBOARD_SESSION_KEY"] +
                ["TENANT_%s_DB_DASH_PASSWORD" % x.upper() for x in tids]), "dashboard secrets file keys: %r" % keys)
            for x in tids:
                check("TENANT_%s_DB_DASH_PASSWORD" % x.upper() not in files["base.env"][0], "dash pw not in base.env")
            m = json.loads(files["manifest.json"][0])
            check(("sink" in m["profiles"]) == generate.uses_sink(sites.config(site), tids), "sink profile")
            # sandbox port ranges
            if site in sandbox.PORTS:
                for p in re.findall(r'"127\.0\.0\.1:(\d+):', "".join(t for t, _ in files.values())):
                    check(21000 <= int(p) <= 21999, "sandbox port %s in range" % p)

        # -- the real committed site configs keep the tenancy.md port table
        os.environ["SCOUT_SITES_DIR"] = os.path.join(sandbox.REPO, "deploy", "sites")
        check(sites.ports(sites.config("pc"))["postgres"] == 5432 and sites.ports(sites.config("sim"))["n8n_base"]
              == 15678, "tenancy.md port table")
        check(sites.n8n_port({"slot": 0}, sites.config("pc")) == 5678, "amitrix n8n stays on 5678")
        hosts = {s: generate.dashboard_hosts(sites.config(s), sites.ports(sites.config(s))) for s in ("pc", "sim", "cloud")}
        check(hosts == {"pc": "", "sim": "127.0.0.1:13001,localhost:13001", "cloud": "app.amitrixlabs.com"},
              "dashboard allowed hosts per committed site: %r" % hosts)
        check(bd.check_deploy_services() >= 1, "build_dashboard.py accepts deploy/compose/base.yml's dashboard")
        os.environ["SCOUT_SITES_DIR"] = os.path.join(root, "sites")

        # -- the guard refuses
        good = rendered["pc"]["t-%s.compose.yml" % sandbox.DRY][0]
        bad_cases = {
            "0.0.0.0 bind": good.replace('"127.0.0.1:21679:5678"', '"0.0.0.0:21679:5678"'),
            "bare port": good.replace('"127.0.0.1:21679:5678"', '"5678"'),
            "host:container without ip": good.replace('"127.0.0.1:21679:5678"', '"21679:5678"'),
            "sidecar port": good.replace("    command: [\"python\", \"-u\", \"/opt/novascout/sendtrack/smtp_send_server.py\"]",
                                         "    ports:\n      - \"127.0.0.1:21999:8766\"\n    command: [\"python\"]"),
            "unpinned image": good.replace(imgs["n8n"], "n8nio/n8n:latest"),
            "udp": good.replace('"127.0.0.1:21679:5678"', '"127.0.0.1:21679:5678/udp"'),
        }
        for what, text in bad_cases.items():
            check(text != good, "mutation applied: %s" % what)
            try:
                guard.check(text, public=True, where=what)
                raise AssertionError("guard accepted: %s" % what)
            except DeployError:
                N[0] += 1
        cloud_base = rendered["cloud"]["base.compose.yml"][0]
        try:
            guard.check(cloud_base, public=False, where="caddy on a non-public site")
            raise AssertionError("guard accepted caddy 80/443 on a non-public site")
        except DeployError:
            N[0] += 1

        # -- dry tenant + mailbox password refused; slot collision refused
        sec_path = os.path.join(os.environ["SCOUT_TENANTS_DIR"], sandbox.DRY, "secrets.env")
        with open(sec_path, "a") as fh:
            fh.write("TENANT_%s_MAILBOX_PASSWORD=not-allowed\n" % sandbox.DRY.upper())
        try:
            generate.render("pc")
            raise AssertionError("dry tenant with a mailbox password rendered")
        except DeployError as e:
            check("dry-run tenant" in str(e), str(e))
        lines = [ln for ln in open(sec_path) if "MAILBOX_PASSWORD" not in ln]
        open(sec_path, "w").writelines(lines)
        d2 = os.path.join(os.environ["SCOUT_TENANTS_DIR"], "drytwo")
        os.makedirs(d2)
        t2 = json.load(open(os.path.join(os.environ["SCOUT_TENANTS_DIR"], sandbox.DRY, "tenant.json")))
        t2["id"] = "drytwo"
        json.dump(t2, open(os.path.join(d2, "tenant.json"), "w"))
        try:
            generate.render("pc")
            raise AssertionError("slot collision rendered")
        except DeployError as e:
            check("slot" in str(e), str(e))
        shutil.rmtree(d2)

        # -- idempotent writes
        first = generate.generate("pc")
        second = generate.generate("pc")
        check(first and second == [], "second generate writes nothing (%r)" % second)
        if os.name != "nt":
            check(oct(os.stat(os.path.join(os.environ["SCOUT_DEPLOY_STATE_DIR"], "pc", "base.env")).st_mode & 0o777)
                  == "0o600", "env file mode 600")
        print("generate + guard: %d checks passed" % N[0])
        return 0
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
