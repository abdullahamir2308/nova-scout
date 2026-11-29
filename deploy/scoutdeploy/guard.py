"""The build guard over generated compose files -- the deploy/ equivalent of dashboard/build_dashboard.py's
"every published port is 127.0.0.1" check (Master Ref Section 3, "Published ports").

Refuses, in any compose file deploy/ renders:
  * a published port not bound to 127.0.0.1 -- except Caddy's 80 and 443, and only on a public site;
  * any published port on imap-health or smtp-send (they log in to / send from the mailbox, unauthenticated);
  * a port range, a bare container port (Docker would bind 0.0.0.0), a UDP port, network_mode host, privileged;
  * an image without an exact tag and a sha256 digest, or one that is not in deploy/images.json.
WireGuard runs on the host (deploy/wireguard, W4), not in a compose file, so no container publishes its port.
"""
import re

from .common import DeployError, images

NO_PORTS = ("imap-health", "smtp-send")
PUBLIC_ALLOWED = {"caddy": {"80:80", "443:443"}}


def services(text):
    """{service: block text} of a compose file's top-level `services:` mapping (2-space indented, as rendered)."""
    m = re.search(r"^services:\n(.*?)(?=^\S)", text + "\nEND\n", re.S | re.M)
    if not m:
        raise DeployError("no services: block")
    body = m.group(1)
    out = {}
    for sm in re.finditer(r"^  ([A-Za-z0-9_-]+):\n((?:(?:    .*)?\n)*)", body, re.M):
        out[sm.group(1)] = sm.group(2)
    return out


def ports_of(block):
    m = re.search(r"^    ports:\n((?:      - .*\n)+)", block, re.M)
    if not m:
        return []
    return [p.strip().strip('"').strip("'") for p in re.findall(r"^      - (.*)$", m.group(1), re.M)]


def check(text, public, where="compose"):
    pinned = set(images().values())
    problems = []
    svcs = services(text)
    for name, block in svcs.items():
        for p in ports_of(block):
            if "/udp" in p or "-" in p.split(":")[-1]:
                problems.append("%s: %s publishes %s (no UDP, no ranges)" % (where, name, p))
            elif name in NO_PORTS:
                problems.append("%s: %s must publish no port, publishes %s" % (where, name, p))
            elif p.startswith("127.0.0.1:") and p.count(":") == 2:
                pass
            elif public and p in PUBLIC_ALLOWED.get(name, ()):
                pass
            else:
                problems.append("%s: %s publishes %s beyond 127.0.0.1 (only Caddy's 80/443 on the public site may)"
                                % (where, name, p))
        if re.search(r"^    network_mode:\s*['\"]?host", block, re.M):
            problems.append("%s: %s uses the host network" % (where, name))
        if re.search(r"^    privileged:\s*true", block, re.M):
            problems.append("%s: %s is privileged" % (where, name))
        im = re.search(r"^    image:\s*(\S+)", block, re.M)
        if not im:
            problems.append("%s: %s has no image" % (where, name))
        elif not re.match(r"^[a-z0-9./_-]+:[0-9][A-Za-z0-9._-]*@sha256:[0-9a-f]{64}$", im.group(1)) \
                or im.group(1) not in pinned:
            problems.append("%s: %s image %s is not an exact version+digest from deploy/images.json"
                            % (where, name, im.group(1)))
    if problems:
        raise DeployError("port/image guard refused:\n  " + "\n  ".join(problems))
    return svcs


def check_site_files(files, public):
    """files: {name: (text, private)} as generate.render returns."""
    n = 0
    for name, (text, _) in files.items():
        if name.endswith(".compose.yml"):
            check(text, public, where=name)
            n += 1
    return n
