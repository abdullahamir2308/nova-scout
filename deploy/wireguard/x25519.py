"""X25519 (RFC 7748) in pure Python, for WireGuard keys without `wg` installed. Standard library only.

    private_key() -> 32 random bytes, clamped as `wg genkey` clamps them
    public_key(priv) -> X25519(priv, 9), what `wg pubkey` prints (base64 of these 32 bytes)

Constant-time it is not; it runs once, on the operator's own PC, to make two key pairs. test_wireguard.py checks
it against RFC 7748's test vectors.
"""
import base64
import secrets

P = 2 ** 255 - 19
A24 = 121665


def _clamp(k):
    b = bytearray(k)
    b[0] &= 248
    b[31] &= 127
    b[31] |= 64
    return bytes(b)


def x25519(k, u):
    """RFC 7748 section 5: scalar k (32 bytes), u-coordinate u (32 bytes) -> 32 bytes."""
    assert len(k) == 32 and len(u) == 32
    k_int = int.from_bytes(_clamp(k), "little")
    ub = bytearray(u)
    ub[31] &= 127
    x1 = int.from_bytes(bytes(ub), "little") % P
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for t in reversed(range(255)):
        bit = (k_int >> t) & 1
        swap ^= bit
        if swap:
            x2, x3, z2, z3 = x3, x2, z3, z2
        swap = bit
        a = (x2 + z2) % P
        aa = a * a % P
        b = (x2 - z2) % P
        bb = b * b % P
        e = (aa - bb) % P
        c = (x3 + z3) % P
        d = (x3 - z3) % P
        da = d * a % P
        cb = c * b % P
        x3 = (da + cb) % P
        x3 = x3 * x3 % P
        z3 = (da - cb) % P
        z3 = x1 * (z3 * z3 % P) % P
        x2 = aa * bb % P
        z2 = e * (aa + A24 * e) % P
    if swap:
        x2, x3, z2, z3 = x3, x2, z3, z2
    return (x2 * pow(z2, P - 2, P) % P).to_bytes(32, "little")


BASE = (9).to_bytes(32, "little")


def private_key():
    return _clamp(secrets.token_bytes(32))


def public_key(priv):
    return x25519(priv, BASE)


def preshared_key():
    return secrets.token_bytes(32)


def b64(raw):
    return base64.b64encode(raw).decode("ascii")


def unb64(text):
    raw = base64.b64decode(text.strip(), validate=True)
    if len(raw) != 32:
        raise ValueError("a WireGuard key is 32 bytes, got %d" % len(raw))
    return raw
