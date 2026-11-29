"""Tests for deploy/wireguard (W4): key maths, config shape, idempotence, and no private key ever committed.

    python deploy/wireguard/test_wireguard.py

Everything is generated into a temp dir; the real keys/ and generated/ directories are never written.
"""
import base64
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, HERE)
import x25519  # noqa: E402
import generate  # noqa: E402

FAILS = []


def check(name, ok, got=None):
    print("  %s %s%s" % ("ok  " if ok else "FAIL", name, "" if ok or got is None else "  -- got %r" % (got,)))
    if not ok:
        FAILS.append(name)


def parse(text):
    """INI-ish WireGuard config -> [(section, {key: value})]."""
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        if ln.startswith("["):
            out.append((ln.strip("[]"), {}))
        else:
            k, v = [p.strip() for p in ln.split("=", 1)]
            out[-1][1][k] = v
    return out


def read(p):
    with io.open(p, encoding="utf-8", newline="") as fh:
        return fh.read()


print("deploy/wireguard\n")

# RFC 7748 section 5.2 vectors, and section 6.1 (Alice/Bob) for the public-key derivation.
k = bytes.fromhex("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4")
u = bytes.fromhex("e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c")
check("RFC 7748 5.2 vector 1", x25519.x25519(k, u).hex() ==
      "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552")
alice = bytes.fromhex("77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
bob = bytes.fromhex("5dab087e624a8a4b79e17f8b83800ee66f3bb1292618b6fd1c2f8b27ff88e0eb")
check("RFC 7748 6.1 Alice's public key", x25519.public_key(alice).hex() ==
      "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a")
check("RFC 7748 6.1 Bob's public key", x25519.public_key(bob).hex() ==
      "de9edb7d7b7dc1b4d35b61c2ece435373f8343c85b78674dadfc7e146f882b4f")
check("RFC 7748 6.1 both sides agree on the shared secret",
      x25519.x25519(alice, x25519.public_key(bob)) == x25519.x25519(bob, x25519.public_key(alice)))
check("RFC 7748 5.2 iterated vector, 1 iteration", x25519.x25519(x25519.BASE, x25519.BASE).hex() ==
      "422c8e7a6227d7bca1350b3e2bb7279f7897b87bb6854b783c60e80311ae3079")
pk = x25519.private_key()
check("a private key is 32 bytes, clamped like `wg genkey`", len(pk) == 32 and pk[0] & 7 == 0 and pk[31] & 128 == 0
      and pk[31] & 64 == 64)

tmp = tempfile.mkdtemp(prefix="w4t-wg-")
try:
    keys, out = os.path.join(tmp, "keys"), os.path.join(tmp, "generated")
    rc = generate.main(["--keys-dir", keys, "--out", out, "--endpoint", "203.0.113.7"])
    srv_text, pc_text = read(os.path.join(out, "wg0.conf")), read(os.path.join(out, "scout.conf"))
    srv, pc = dict(parse(srv_text)), dict(parse(pc_text))
    wg = generate.wg_settings("cloud")[1]
    check("generator exits 0", rc == 0)
    check("server: 10.77.0.1/24 on UDP 51820 (deploy/sites/cloud.json)",
          srv["Interface"]["Address"] == "%s/24" % wg["server_ip"] == "10.77.0.1/24"
          and srv["Interface"]["ListenPort"] == str(wg["port"]) == "51820")
    check("server: the one peer is the PC, 10.77.0.2/32 only, no Endpoint (the PC dials out)",
          srv["Peer"]["AllowedIPs"] == "10.77.0.2/32" and "Endpoint" not in srv["Peer"])
    check("pc: 10.77.0.2, routes only the server's /32 (split tunnel), no DNS",
          pc["Interface"]["Address"] == "10.77.0.2/32" and pc["Peer"]["AllowedIPs"] == "10.77.0.1/32"
          and "DNS" not in pc["Interface"])
    check("pc: dials out to the endpoint with PersistentKeepalive (home NAT)",
          pc["Peer"]["Endpoint"] == "203.0.113.7:51820" and pc["Peer"]["PersistentKeepalive"] == "25")
    sk, pk_ = x25519.unb64(srv["Interface"]["PrivateKey"]), x25519.unb64(pc["Interface"]["PrivateKey"])
    check("each end holds the other's public key", pc["Peer"]["PublicKey"] == x25519.b64(x25519.public_key(sk))
          and srv["Peer"]["PublicKey"] == x25519.b64(x25519.public_key(pk_)))
    check("both ends share one preshared key", srv["Peer"]["PresharedKey"] == pc["Peer"]["PresharedKey"])
    check("configs are LF only (the server's wg-quick reads them)", "\r" not in srv_text + pc_text)
    generate.main(["--keys-dir", keys, "--out", out, "--endpoint", "203.0.113.7"])
    check("re-running keeps the keys (idempotent)", read(os.path.join(out, "wg0.conf")) == srv_text)
    generate.main(["--keys-dir", keys, "--out", out, "--endpoint", "203.0.113.7", "--rotate"])
    check("--rotate makes new ones", read(os.path.join(out, "wg0.conf")) != srv_text)
    generate.main(["--keys-dir", keys, "--out", out])
    check("the endpoint defaults to the cloud site's domain",
          dict(parse(read(os.path.join(out, "scout.conf"))))["Peer"]["Endpoint"] == "app.amitrixlabs.com:51820")
    if os.name != "nt":
        check("key and config files are mode 600", all(oct(os.stat(os.path.join(d, f)).st_mode & 0o777) == "0o600"
                                                       for d in (keys, out) for f in os.listdir(d)))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

# Nothing secret in git: keys/ and generated/ are ignored, and no committed file carries a WireGuard private key.
_must_ignore = ["deploy/wireguard/keys/server.key", "deploy/wireguard/keys/pc.key", "deploy/wireguard/keys/psk.key",
                "deploy/wireguard/generated/wg0.conf", "deploy/wireguard/generated/scout.conf"]
ign = subprocess.run(["git", "check-ignore"] + _must_ignore, cwd=REPO, capture_output=True, text=True)
check("keys/ and generated/ are git-ignored", sorted(ign.stdout.split()) == sorted(_must_ignore), ign.stdout)
files = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True).stdout.decode("utf-8").split("\0")
leak = []
key_line = re.compile(r"^\s*(PrivateKey|PresharedKey)\s*=\s*([A-Za-z0-9+/]{43}=)\s*$", re.M)
for f in files:
    p = os.path.join(REPO, f)
    if not f or not os.path.isfile(p) or os.path.getsize(p) > 5_000_000:
        continue
    try:
        text = read(p)
    except UnicodeDecodeError:
        continue
    for m in key_line.finditer(text):
        if len(base64.b64decode(m.group(2))) == 32:
            leak.append(f)
    if "/wireguard/keys/" in f.replace("\\", "/") or "/wireguard/generated/" in f.replace("\\", "/"):
        leak.append(f)
check("no committed file holds a WireGuard private or preshared key", not leak, sorted(set(leak)))
for sh in ("install_server.sh", "check_tunnel.sh"):
    with io.open(os.path.join(HERE, sh), "rb") as fh:
        check("%s has no CR (runs on Linux)" % sh, b"\r" not in fh.read())

print("\n%d failed" % len(FAILS))
sys.exit(1 if FAILS else 0)
