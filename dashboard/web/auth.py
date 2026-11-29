"""Passwords, session tokens and tenant ids for the multi-tenant dashboard (docs/tenancy.md section 8d).

Standard library only: it runs in the pinned python:alpine image with nothing installed, next to server.py, and
dashboard/manage_users.py (the operator's CLI) imports it from here so both hash the same way.

PASSWORDS. scrypt (hashlib.scrypt, RFC 7914) with N=2^14, r=8, p=5 -- one of OWASP's equivalent scrypt
settings, 16 MiB per hash -- a 16-byte random salt per user and a 32-byte key. Stored as

    scrypt$<N>$<r>$<p>$<salt, base64>$<key, base64>

and compared with hmac.compare_digest (constant time). verify_password() refuses a stored string whose
parameters are outside sane bounds (it would otherwise let a bad row make the server burn memory), and an
unknown account is checked against DUMMY_HASH so a missing user costs the same time as a wrong password.
At most two hashes run at once (16 MiB each against the service's 128 MiB limit).

SESSION TOKENS. 32 random bytes (secrets.token_urlsafe -> 43 characters) in the cookie; the database holds only
HMAC-SHA256(SCOUT_DASHBOARD_SESSION_KEY, token), so neither a read of dashboard_sessions nor a guessed row gives
anyone a cookie. Rotating the key logs everybody out.

TENANT IDS. The same rule as tenants/tenant.py (docs/tenancy.md section 2); build_dashboard.py holds the two
copies equal. Every database and role name the server builds comes from an id that passed validate_id().
"""
import base64
import hashlib
import hmac
import io
import os
import re
import secrets
import threading

# -- tenant ids (docs/tenancy.md section 2; equal to tenants/tenant.py, held by build_dashboard.py) ------------
ID_RE = re.compile(r"^[a-z][a-z0-9]{2,19}$")
RESERVED = frozenset([
    "base", "control", "postgres", "n8n", "nocodb", "caddy", "dashboard", "grafana", "admin", "operator",
    "all", "template", "public", "scout", "site",
])


def valid_id(tenant_id):
    return isinstance(tenant_id, str) and bool(ID_RE.match(tenant_id)) and tenant_id not in RESERVED


def validate_id(tenant_id):
    if not valid_id(tenant_id):
        raise ValueError("not a tenant id: %r" % (tenant_id[:40] if isinstance(tenant_id, str) else tenant_id))


def dash_names(tenant_id):
    """(database, role) the dashboard reads a tenant as -- tenants.tenant.db_names()'s "data" and "dash"."""
    validate_id(tenant_id)
    return "db_" + tenant_id, "t_%s_dash" % tenant_id


# -- passwords ---------------------------------------------------------------------------------------------
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 5
SCRYPT_MAXMEM = 64 * 1024 * 1024
SALT_BYTES, KEY_BYTES = 16, 32
MAX_PASSWORD_BYTES = 1024
_hashing = threading.BoundedSemaphore(2)


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def _scrypt(password, salt, n, r, p):
    with _hashing:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM,
                              dklen=KEY_BYTES)


def hash_password(password):
    if not isinstance(password, str) or not password:
        raise ValueError("empty password")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise ValueError("password longer than %d bytes" % MAX_PASSWORD_BYTES)
    salt = os.urandom(SALT_BYTES)
    key = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return "scrypt$%d$%d$%d$%s$%s" % (SCRYPT_N, SCRYPT_R, SCRYPT_P, _b64(salt), _b64(key))


def _parse(stored):
    """-> (n, r, p, salt, key) or None for anything this module would not have written."""
    if not isinstance(stored, str):
        return None
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return None
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4], validate=True)
        key = base64.b64decode(parts[5], validate=True)
    except ValueError:
        return None
    if not (2 ** 14 <= n <= 2 ** 15 and n & (n - 1) == 0 and r == 8 and 1 <= p <= 16):    # <= 32 MiB a hash
        return None
    if len(salt) < 16 or len(key) != KEY_BYTES:
        return None
    return n, r, p, salt, key


DUMMY_HASH = "scrypt$16384$8$5$%s$%s" % (_b64(b"\x00" * SALT_BYTES), _b64(b"\x00" * KEY_BYTES))


def verify_password(password, stored):
    """True only for the password `stored` was made from. Constant-time compare; malformed or absurd stored
    values, empty and over-long passwords are False (after the same work as a real check where possible)."""
    parsed = _parse(stored) or _parse(DUMMY_HASH)
    n, r, p, salt, key = parsed
    ok_input = isinstance(password, str) and 0 < len(password.encode("utf-8")) <= MAX_PASSWORD_BYTES
    candidate = _scrypt(password if ok_input else "x", salt, n, r, p)
    same = hmac.compare_digest(candidate, key)
    return bool(same and ok_input and _parse(stored) is not None and stored != DUMMY_HASH)


def generate_password():
    """A one-time password for the operator to hand over: 24 URL-safe characters (144 bits)."""
    return secrets.token_urlsafe(18)


# -- session tokens ----------------------------------------------------------------------------------------
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def new_token():
    return secrets.token_urlsafe(32)


def token_hash(key, token):
    """The only form of a session token the database ever sees: 64 hex characters."""
    if isinstance(key, str):
        key = key.encode("utf-8")
    return hmac.new(key, token.encode("ascii"), hashlib.sha256).hexdigest()


# -- e-mail addresses (a login name, not validated beyond shape) -------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s\x00-\x1f\x7f]{1,64}@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$")


def normalize_email(email):
    """Lower-cased and stripped; None when it is not shaped like an address (or longer than 254)."""
    if not isinstance(email, str):
        return None
    e = email.strip().lower()
    return e if len(e) <= 254 and EMAIL_RE.match(e) else None


# -- env files (the same format tenants/tenant.py reads) ---------------------------------------------------
def read_env_file(path):
    vals = {}
    if not path or not os.path.isfile(path):
        return vals
    with io.open(path, encoding="utf-8-sig") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
                v = v[1:-1]
            vals[k.strip()] = v
    return vals
