"""Generate the WireGuard tunnel between the cloud server and the operator's PC (W4, docs/CLOUD_PLAN.md section 5).

    python deploy/wireguard/generate.py [--endpoint HOST_OR_IP] [--rotate]

Reads the addresses from the site config (deploy/sites/cloud.json "wireguard": server 10.77.0.1, PC 10.77.0.2,
UDP 51820) and writes:

    deploy/wireguard/keys/       server.key, pc.key, psk.key  (base64; NOT committed -- .gitignore)
    deploy/wireguard/generated/  wg0.conf    the server's /etc/wireguard/wg0.conf      (NOT committed)
                                 scout.conf  the PC's tunnel, imported into the WireGuard app (NOT committed)

Keys are made once and reused, so re-running regenerates the same configs (a new key would cut the tunnel until
both ends are updated). --rotate makes new ones. Nothing secret is printed: public keys only.

Shape, and why:
  - The PC DIALS OUT (Endpoint + PersistentKeepalive 25 on the PC; no Endpoint for the PC on the server), so a home
    router's NAT needs no port forward and the PC's address may change at will.
  - Split tunnel: the PC routes only 10.77.0.1/32 into the tunnel (its internet stays its own); the server accepts
    only 10.77.0.2/32 from the PC. A preshared key on top of the key pair.
  - No DNS line, no forwarding: the tunnel carries the cloud's Ollama calls to the PC (10.77.0.2:11434) and the
    PC's operator access to the server (10.77.0.1), nothing else.
  - Tailscale is not used: its free plan is for non-commercial use (docs/CLOUD_PLAN.md section 5).

The endpoint defaults to the cloud site's domain (deploy/sites/cloud.json "domain"), which DNS points at the VPS
(docs/CLOUD_PLAN.md section 8 step 5). The VPS's IP is safer if that name may ever be proxied (a CDN will not
carry WireGuard's UDP): --endpoint 203.0.113.7.
"""
import argparse
import io
import os
import re
import stat
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, REPO)
sys.path.insert(0, HERE)
from tenants import tenant as _tenant  # noqa: E402
import x25519  # noqa: E402

KEEPALIVE_S = 25
TUNNEL_NAME = "scout"  # WireGuard for Windows names the tunnel (and its adapter) after the file: scout.conf


def write_private(path, text):
    """Write a secret file readable by its owner only (0600 on Linux; on Windows the user profile's ACL)."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.exists(path):
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with io.open(fd, "w", encoding="ascii", newline="\n") as fh:
        fh.write(text)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def load_or_make(path, make, rotate):
    if os.path.isfile(path) and not rotate:
        with io.open(path, encoding="ascii") as fh:
            return x25519.unb64(fh.read())
    raw = make()
    write_private(path, x25519.b64(raw) + "\n")
    return raw


def wg_settings(site):
    cfg = _tenant.site_config(site)
    wg = cfg["wireguard"]
    for k in ("server_ip", "pc_ip"):
        assert re.fullmatch(r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}", wg[k]), "%s %r: expected a 10.x address" % (k, wg[k])
    assert wg["server_ip"].rsplit(".", 1)[0] == wg["pc_ip"].rsplit(".", 1)[0], "server and PC must share a /24"
    assert 1024 <= int(wg["port"]) <= 65535
    return cfg, wg


def server_conf(wg, server_priv, pc_pub, psk):
    return (
        "# Scout WireGuard -- the cloud server's end (deploy/wireguard/generate.py). SECRET: holds the server's\n"
        "# private key. Install as /etc/wireguard/wg0.conf, mode 600 (deploy/wireguard/install_server.sh).\n"
        "[Interface]\n"
        "Address = %(server_ip)s/24\n"
        "ListenPort = %(port)d\n"
        "PrivateKey = %(priv)s\n"
        "\n"
        "# The operator's PC (Ollama on %(pc_ip)s:11434). It dials in; no Endpoint here.\n"
        "[Peer]\n"
        "PublicKey = %(pc_pub)s\n"
        "PresharedKey = %(psk)s\n"
        "AllowedIPs = %(pc_ip)s/32\n"
    ) % {"server_ip": wg["server_ip"], "port": int(wg["port"]), "priv": x25519.b64(server_priv),
         "pc_ip": wg["pc_ip"], "pc_pub": x25519.b64(pc_pub), "psk": x25519.b64(psk)}


def pc_conf(wg, pc_priv, server_pub, psk, endpoint):
    return (
        "# Scout WireGuard -- the operator PC's end (deploy/wireguard/generate.py). SECRET: holds the PC's\n"
        "# private key. Import into the WireGuard app (pc/README.md); delete this copy afterwards if you like.\n"
        "[Interface]\n"
        "PrivateKey = %(priv)s\n"
        "Address = %(pc_ip)s/32\n"
        "\n"
        "# The cloud server. Only its tunnel address is routed here; the PC's own internet is untouched.\n"
        "[Peer]\n"
        "PublicKey = %(server_pub)s\n"
        "PresharedKey = %(psk)s\n"
        "AllowedIPs = %(server_ip)s/32\n"
        "Endpoint = %(endpoint)s:%(port)d\n"
        "PersistentKeepalive = %(keepalive)d\n"
    ) % {"priv": x25519.b64(pc_priv), "pc_ip": wg["pc_ip"], "server_pub": x25519.b64(server_pub),
         "psk": x25519.b64(psk), "server_ip": wg["server_ip"], "endpoint": endpoint, "port": int(wg["port"]),
         "keepalive": KEEPALIVE_S}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--site", default="cloud", help="site config holding the wireguard block (default cloud)")
    ap.add_argument("--endpoint", help="the server's public name or IP (default: the site's domain)")
    ap.add_argument("--keys-dir", default=os.path.join(HERE, "keys"))
    ap.add_argument("--out", default=os.path.join(HERE, "generated"))
    ap.add_argument("--rotate", action="store_true", help="make new keys (both ends must then be updated)")
    a = ap.parse_args(argv)

    cfg, wg = wg_settings(a.site)
    endpoint = a.endpoint or cfg.get("domain")
    if not endpoint or not re.fullmatch(r"[A-Za-z0-9.\-]+|\[[0-9A-Fa-f:]+\]", endpoint):
        raise SystemExit("no usable endpoint (%r): pass --endpoint <the VPS's IP or DNS name>" % (endpoint,))

    server_priv = load_or_make(os.path.join(a.keys_dir, "server.key"), x25519.private_key, a.rotate)
    pc_priv = load_or_make(os.path.join(a.keys_dir, "pc.key"), x25519.private_key, a.rotate)
    psk = load_or_make(os.path.join(a.keys_dir, "psk.key"), x25519.preshared_key, a.rotate)
    server_pub, pc_pub = x25519.public_key(server_priv), x25519.public_key(pc_priv)

    write_private(os.path.join(a.out, "wg0.conf"), server_conf(wg, server_priv, pc_pub, psk))
    write_private(os.path.join(a.out, TUNNEL_NAME + ".conf"), pc_conf(wg, pc_priv, server_pub, psk, endpoint))
    print("wrote %s and %s" % (os.path.join(a.out, "wg0.conf"), os.path.join(a.out, TUNNEL_NAME + ".conf")))
    print("  server %s:%d  public key %s" % (wg["server_ip"], int(wg["port"]), x25519.b64(server_pub)))
    print("  pc     %s     public key %s  (dials %s:%d, keepalive %ds)"
          % (wg["pc_ip"], x25519.b64(pc_pub), endpoint, int(wg["port"]), KEEPALIVE_S))
    return 0


if __name__ == "__main__":
    sys.exit(main())
