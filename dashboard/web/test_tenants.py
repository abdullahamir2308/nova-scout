"""Tests for the multi-tenant dashboard (tenants mode of server.py; docs/tenancy.md section 8d). No database.

    python dashboard/web/test_tenants.py

  * password hashing (auth.py): scrypt format, per-user salt, constant-time compare, refusals;
  * login: rate limit per account and per client address, the same answer for every failure, no hashing once
    limited, a proxy's X-Forwarded-For trusted only when configured;
  * isolation: a client login reads only its tenant, whatever it changes -- a parameter, the path, a header, the
    cookie, a planted session (fixation), the niche filter, the operator's selector -- run here against an
    in-memory control store and fake tenant databases, and in dashboard/test_tenants_e2e.py (IsolationVectors,
    the same class) against a real Postgres with two dry tenant databases;
  * CSRF: every POST needs this page's own Origin; cookies are HttpOnly, SameSite=Strict, and Secure with the
    __Host- prefix behind TLS;
  * no external requests: every asset the server sends is scanned, and every response carries the CSP;
  * configuration refusals.
"""
import http.client
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.parse import urlencode

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import auth  # noqa: E402
import pgmini  # noqa: E402
import server as S  # noqa: E402

SESSION_KEY = "k" * 40
PASSWORDS = {"drya": "dash-a-password-xxxxxxxxx", "dryb": "dash-b-password-xxxxxxxxx"}
LEADS = {"drya": 3, "dryb": 7}
MARKER = {"drya": "Alpha Clinics Ltd", "dryb": "Bravo Secret Ltd"}


def read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def tenants_env(**extra):
    env = {"SCOUT_DASHBOARD_MODE": "tenants", "SCOUT_DASH_AUTH_PASSWORD": "auth-password-xxxxxxxxxx",
           "SCOUT_DASHBOARD_SESSION_KEY": SESSION_KEY}
    for t, pw in PASSWORDS.items():
        env["TENANT_%s_DB_DASH_PASSWORD" % t.upper()] = pw
    env.update(extra)
    return env


# ---------------------------------------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------------------------------------
class MemoryControl:
    """The control database's behaviour (server.PgControl's methods) in memory."""

    def __init__(self):
        self.users, self.sessions, self.attempts = {}, {}, []
        self.state = {"pc": "active"}
        self.clock = time.time
        self._ids = 0

    _hashes = {}            # one scrypt per test password for the whole run (0.3 s each)

    def add_user(self, email, password, tenant_id=None, disabled=False):
        self._ids += 1
        if password not in self._hashes:
            self._hashes[password] = auth.hash_password(password)
        self.users[email] = {"id": self._ids, "email": email, "password_hash": self._hashes[password],
                             "tenant_id": tenant_id, "disabled": disabled}
        return self._ids

    def _user(self, uid):
        return next(u for u in self.users.values() if u["id"] == uid)

    def site_state(self, site):
        return self.state.get(site)

    def find_user(self, email):
        return dict(self.users[email]) if email in self.users else None

    def failures(self, ip, email, window_s):
        now = self.clock()
        last_ok = max([t for t, _, e, ok in self.attempts if e == email and ok] or [float("-inf")])
        by_ip = sum(1 for t, i, _, ok in self.attempts if i == ip and not ok and t > now - window_s)
        by_email = sum(1 for t, _, e, ok in self.attempts if e == email and not ok and t > now - window_s and t > last_ok)
        return by_ip, by_email

    def record_attempt(self, ip, email, ok):
        self.attempts.append((self.clock(), ip, email, bool(ok)))

    def create_session(self, token_hash, user_id, tenant_id, ip, ttl_s):
        u = self._user(user_id)
        if u["tenant_id"] is not None and tenant_id != u["tenant_id"]:
            raise pgmini.PGError("a client session reads its own tenant only", "42501")      # migration 010
        now = self.clock()
        self.sessions[token_hash] = {"user_id": user_id, "tenant_id": tenant_id, "ip": ip, "last": now,
                                     "expires": now + ttl_s}

    def touch_session(self, token_hash, idle_s):
        s = self.sessions.get(token_hash)
        now = self.clock()
        if not s or s["expires"] <= now or s["last"] <= now - idle_s:
            return None
        u = self._user(s["user_id"])
        if u["disabled"]:
            return None
        s["last"] = now
        return {"user_id": u["id"], "email": u["email"], "user_tenant": u["tenant_id"], "session_tenant": s["tenant_id"]}

    def set_session_tenant(self, token_hash, tenant_id):
        s = self.sessions.get(token_hash)
        if not s or self._user(s["user_id"])["tenant_id"] is not None:
            return False
        s["tenant_id"] = tenant_id
        return True

    def delete_session(self, token_hash):
        self.sessions.pop(token_hash, None)

    def prune(self, idle_s):
        pass


class TenantConn:
    """A tenant database as its dash role sees it: the numbers differ per tenant."""

    def __init__(self, tenant):
        self.tenant = tenant

    def close(self):
        pass

    def query(self, sql, params=None):
        if sql.startswith(("BEGIN", "ROLLBACK")):
            return []
        t = self.tenant
        if "FROM metrics.niche_list" in sql:
            return [{"niche": "cro", "label": "CRO"}, {"niche": "none", "label": "None"}]
        if "FROM metrics.sends_daily" in sql and "is_today" in sql:
            return [{"sent": LEADS[t], "cap": 50}]
        if "FROM metrics.sends_daily" in sql:
            return []
        if "FROM metrics.queue_runway" in sql:
            return [{"approved": LEADS[t], "per_day": 1, "days_left": None}]
        if "max(brake_rate_pct)" in sql:
            return [{"pct": 0, "bounces": 0, "sends": 0, "brake_at": 10, "window_days": 3, "complaints": 0,
                     "open_pauses": 0, "reasons": "none"}]
        if "spam_complaints_ever" in sql:
            return [{"ever": 0}]
        if "tagged_positive" in sql:
            return [{"total": 1, "positive": 0, "meetings": 0, "untagged": 1}]
        if "FROM metrics.replies_by_type" in sql:
            return []
        if "FROM metrics.latest_replies" in sql:
            return [{"ts": 0, "company_name": MARKER[t], "country": "X", "niche": "cro", "arm": None, "type": "reply",
                     "outcome": None, "subject": "s", "excerpt": "e"}]
        if "max(sample_needed)" in sql:
            return [{"need": 100}]
        if "FROM metrics.ab_arms" in sql:
            return []
        if "FROM metrics.funnel" in sql:
            n = LEADS[t]
            return [dict(leads=n, enriched=n, scored=n, contact=0, drafted=0, approved=0, sent=0, disqualified=0)]
        if "FROM metrics.held_by_reason" in sql:
            return []
        raise AssertionError("unexpected statement " + sql)


class FakeTenantDBs:
    """connect() for App: refuses a role on another tenant's database or with the wrong password, as Postgres
    does with the dash roles (CONNECT on db_<id> only); records every (role, database) it was asked for."""

    def __init__(self):
        self.seen = []

    def __call__(self, host, port, user, password, database):
        self.seen.append((user, database))
        m = re.fullmatch(r"t_([a-z0-9]+)_dash", user)
        if not m or database != "db_" + m.group(1) or PASSWORDS.get(m.group(1)) != password:
            raise pgmini.PGError("permission denied for database %s" % database, "42501")
        return TenantConn(m.group(1))


# ---------------------------------------------------------------------------------------------------------
# an HTTP client that sends exactly what it is told (raw paths, repeated headers)
# ---------------------------------------------------------------------------------------------------------
class Client:
    def __init__(self, port, host, scheme="http"):
        self.port, self.host, self.scheme = port, host, scheme

    @property
    def origin(self):
        return "%s://%s" % (self.scheme, self.host)

    def call(self, path, method="GET", headers=(), body=None, cookie=None, host=None, origin=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", self.host if host is None else host)
        if cookie is not None:
            conn.putheader("Cookie", cookie)
        data = None
        if body is not None:
            data = (urlencode(body) if isinstance(body, dict) else body).encode()
            conn.putheader("Content-Type", "application/x-www-form-urlencoded")
            conn.putheader("Content-Length", str(len(data)))
            if origin is True:
                conn.putheader("Origin", self.origin)
        if isinstance(origin, str):
            conn.putheader("Origin", origin)
        for k, v in headers:
            conn.putheader(k, v)
        conn.endheaders(data)
        r = conn.getresponse()
        out = (r.status, r.msg, r.read())
        conn.close()
        return out


def cookie_value(headers, name):
    for v in headers.get_all("Set-Cookie") or []:
        if v.startswith(name + "="):
            return v.split(";", 1)[0].split("=", 1)[1]
    return None


# ---------------------------------------------------------------------------------------------------------
# The isolation vectors -- run here and in dashboard/test_tenants_e2e.py against real Postgres.
# A subclass provides: self.client (Client), self.app (server.App), self.users {name: (email, password)}
# with names a (client of drya), b (client of dryb), op (operator), and self.leads(data) -> lead count.
# ---------------------------------------------------------------------------------------------------------
class IsolationVectors:
    def login(self, who, cookie=None):
        email, pw = self.users[who]
        code, headers, _ = self.client.call("/login", "POST", body={"email": email, "password": pw}, cookie=cookie)
        self.assertEqual(code, 303)
        self.assertEqual(headers["Location"], "/")
        token = cookie_value(headers, self.app.cfg.cookie_name)
        self.assertTrue(token and auth.TOKEN_RE.match(token), headers.get_all("Set-Cookie"))
        return token

    def cookie(self, token):
        return "%s=%s" % (self.app.cfg.cookie_name, token)

    def data(self, token, path="/api/data", **kw):
        code, headers, body = self.client.call(path, cookie=self.cookie(token), **kw)
        return code, body

    def assert_only_a(self, code, body, what):
        """Either refused, or tenant A's numbers -- never anything of B's."""
        self.assertNotIn(MARKER["dryb"].encode(), body, what)
        self.assertNotIn(b'"dryb"', body, what)
        if code == 200:
            d = json.loads(body)
            self.assertEqual(d["me"]["tenant"], "drya", what)
            self.assertEqual(self.leads(d), LEADS["drya"], what)

    # -- the basics ------------------------------------------------------------------------------------------
    def test_each_client_reads_its_own_numbers(self):
        for who, t in (("a", "drya"), ("b", "dryb")):
            code, body = self.data(self.login(who))
            self.assertEqual(code, 200, body)
            d = json.loads(body)
            self.assertEqual((d["me"]["tenant"], d["me"]["operator"], self.leads(d)), (t, False, LEADS[t]))
            other = "dryb" if t == "drya" else "drya"
            self.assertNotIn(MARKER[other].encode(), body)
            self.assertNotIn("tenants", d["me"])            # a client is not told other tenants exist

    def test_a_signed_out_request_reads_nothing(self):
        code, headers, _ = self.client.call("/")
        self.assertEqual((code, headers["Location"]), (303, "/login"))
        code, _, body = self.client.call("/api/data")
        self.assertEqual(code, 401)
        self.assertNotIn(b"leads", body)
        code, _, _ = self.client.call("/api/data?tenant=drya")
        self.assertEqual(code, 401)

    # -- parameters ------------------------------------------------------------------------------------------
    def test_a_tenant_parameter_is_refused(self):
        token = self.login("a")
        for q in ("tenant=dryb", "niche=all&tenant=dryb", "tenant_id=dryb", "db=db_dryb", "t=dryb", "tenant=",
                  "niche=all&niche=all", "TENANT=dryb", "tenant[]=dryb", "user=t_dryb_dash"):
            code, body = self.data(token, "/api/data?" + q)
            self.assertEqual(code, 400, q)
            self.assert_only_a(code, body, q)

    def test_the_niche_filter_cannot_carry_sql_or_a_tenant(self):
        token = self.login("a")
        for niche in ("dryb", "cro' OR 1=1--", "cro');SELECT * FROM leads;--", "all,dryb", "cro%27", "CRO",
                      "cro,none,bogus", "cro\x00", "db_dryb"):
            code, body = self.data(token, "/api/data?" + urlencode({"niche": niche}))
            self.assertEqual(code, 400, niche)
            self.assert_only_a(code, body, niche)
        code, body = self.data(token, "/api/data?niche=cro")
        self.assertEqual(code, 200)

    # -- paths -----------------------------------------------------------------------------------------------
    def test_path_tricks(self):
        token = self.login("a")
        for path in ("/api/data/", "//api/data", "/api/data;tenant=dryb", "/dryb/api/data", "/api/data/../api/data?tenant=dryb",
                     "/api/data%3Ftenant=dryb", "/API/DATA", "/api/data/dryb", "/api/./data", "/%2e%2e/api/data",
                     "/api/data?tenant=dryb#x", "/api//data", "/t/dryb/api/data", "/api/data%00", "/api/data?niche=cro&tenant=dryb"):
            code, body = self.data(token, path)
            self.assertIn(code, (200, 400, 404), path)
            self.assert_only_a(code, body, path)

    # -- headers ---------------------------------------------------------------------------------------------
    def test_tenant_headers_are_ignored(self):
        token = self.login("a")
        for h in (("X-Tenant", "dryb"), ("X-Tenant-Id", "dryb"), ("X-Forwarded-Host", "dryb.app.amitrixlabs.com"),
                  ("Forwarded", "host=dryb"), ("X-Original-URL", "/api/data?tenant=dryb"), ("X-Rewrite-URL", "/dryb"),
                  ("X-Scout-Tenant", "dryb"), ("X-Forwarded-User", "b@dry.invalid"), ("Authorization", "Bearer dryb"),
                  ("X-Forwarded-For", "127.0.0.1"), ("Referer", "http://%s/?tenant=dryb" % self.client.host)):
            code, body = self.data(token, headers=[h])
            self.assertEqual(code, 200, h)
            self.assert_only_a(code, body, h)

    def test_another_host_name_is_refused(self):
        token = self.login("a")
        for host in ("dryb.app.amitrixlabs.com", "evil.example", "127.0.0.1:1", ""):
            code, _, body = self.client.call("/api/data", cookie=self.cookie(token), host=host)
            self.assertEqual(code, 421, host)
            self.assert_only_a(code, body, host)

    # -- cookies ---------------------------------------------------------------------------------------------
    def test_forged_and_confused_cookies(self):
        a, b = self.login("a"), self.login("b")
        name = self.app.cfg.cookie_name
        other = "scout_session" if name.startswith("__Host-") else "__Host-scout_session"
        for cookie in ("%s=%s" % (name, auth.new_token()),                     # a random token
                       "%s=%s" % (name, auth.token_hash(SESSION_KEY, b)[:43]),   # B's stored hash, as a cookie
                       "%s=%s" % (name, a[:-1] + ("A" if a[-1] != "A" else "B")),   # A's token, one character off
                       "%s=%s; %s=%s" % (name, a, name, b),                     # two session cookies
                       "%s=%s" % (other, a),                                    # the other mode's name
                       "tenant=dryb", "%s=" % name, "%s=%s%s" % (name, a, "x"), "%s=../%s" % (name, a)):
            code, _, body = self.client.call("/api/data", cookie=cookie)
            self.assertEqual(code, 401, cookie)
            self.assertNotIn(b"leads", body, cookie)
        # extra cookies naming a tenant change nothing
        code, _, body = self.client.call("/api/data", cookie="tenant=dryb; %s=%s; scout_tenant=dryb" % (name, a))
        self.assertEqual(code, 200)
        self.assert_only_a(code, body, "extra cookies")

    def test_session_fixation(self):
        planted = auth.new_token()                                    # an attacker's chosen value
        token = self.login("a", cookie=self.cookie(planted))
        self.assertNotEqual(token, planted)
        self.assertEqual(self.client.call("/api/data", cookie=self.cookie(planted))[0], 401)
        # an attacker plants their own *valid* session (B's) in A's browser; A signs in: B's session ends and A
        # reads A
        b = self.login("b")
        a = self.login("a", cookie=self.cookie(b))
        self.assertNotEqual(a, b)
        self.assertEqual(self.client.call("/api/data", cookie=self.cookie(b))[0], 401)
        code, body = self.data(a)
        self.assert_only_a(code, body, "after fixation")
        self.assertEqual(code, 200)

    def test_logout_ends_the_session(self):
        a = self.login("a")
        code, headers, _ = self.client.call("/logout", "POST", body={}, cookie=self.cookie(a))
        self.assertEqual((code, headers["Location"]), (303, "/login?e=out"))
        self.assertIn("Max-Age=0", ";".join(headers.get_all("Set-Cookie")))
        self.assertEqual(self.client.call("/api/data", cookie=self.cookie(a))[0], 401)

    # -- the operator's selector ---------------------------------------------------------------------------
    def test_a_client_cannot_use_the_selector(self):
        a = self.login("a")
        for body in ({"tenant": "dryb"}, {"tenant": "drya"}, "tenant=dryb&tenant=drya"):
            code, _, _ = self.client.call("/tenant", "POST", body=body, cookie=self.cookie(a))
            self.assertIn(code, (400, 403), body)
        code, body = self.data(a)
        self.assertEqual(code, 200)
        self.assert_only_a(code, body, "after selector attempts")

    def test_the_operator_switches_tenants(self):
        op = self.login("op")
        code, body = self.data(op)
        d = json.loads(body)
        self.assertEqual((code, d["me"]["operator"], d["me"]["tenant"], self.leads(d)), (200, True, "drya", 3))
        self.assertEqual(d["me"]["tenants"], ["drya", "dryb"])
        code, headers, _ = self.client.call("/tenant", "POST", body={"tenant": "dryb"}, cookie=self.cookie(op))
        self.assertEqual((code, headers["Location"]), (303, "/"))
        d = json.loads(self.data(op)[1])
        self.assertEqual((d["me"]["tenant"], self.leads(d)), ("dryb", 7))
        self.assertIn(MARKER["dryb"], json.dumps(d))
        for bad in ("db_drya", "drya;", "admin", "zzzz", "DRYA", "", "drya dryb", "../drya", "dryc"):
            code, _, _ = self.client.call("/tenant", "POST", body={"tenant": bad}, cookie=self.cookie(op))
            self.assertEqual(code, 400, bad)
        self.assertEqual(json.loads(self.data(op)[1])["me"]["tenant"], "dryb")
        # a switch with a foreign Origin is refused
        code, _, _ = self.client.call("/tenant", "POST", body={"tenant": "drya"}, cookie=self.cookie(op),
                                      origin="http://evil.example")
        self.assertEqual(code, 403)
        self.assertEqual(json.loads(self.data(op)[1])["me"]["tenant"], "dryb")

    # -- CSRF ------------------------------------------------------------------------------------------------
    def test_every_post_needs_this_pages_origin(self):
        email, pw = self.users["a"]
        form = {"email": email, "password": pw}
        wrong_scheme = ("https" if self.client.scheme == "http" else "http") + "://" + self.client.host
        for origin in (None, "null", "http://evil.example", wrong_scheme, self.client.origin + ".evil.example",
                       self.client.origin + "/"):
            code, headers, _ = self.client.call("/login", "POST", body=form, origin=origin if origin else False)
            self.assertEqual(code, 403, origin)
            self.assertIsNone(cookie_value(headers, self.app.cfg.cookie_name))
        code, _, _ = self.client.call("/login", "POST", body=form, headers=[("Sec-Fetch-Site", "cross-site")])
        self.assertEqual(code, 403)
        a = self.login("a")
        code, _, _ = self.client.call("/logout", "POST", body={}, cookie=self.cookie(a), origin=False)
        self.assertEqual(code, 403)
        self.assertEqual(self.client.call("/api/data", cookie=self.cookie(a))[0], 200)    # not signed out

    def test_cookie_flags(self):
        email, pw = self.users["a"]
        _, headers, _ = self.client.call("/login", "POST", body={"email": email, "password": pw})
        c = [v for v in headers.get_all("Set-Cookie") if v.startswith(self.app.cfg.cookie_name + "=")][0]
        parts = [p.strip() for p in c.split(";")]
        self.assertIn("HttpOnly", parts)
        self.assertIn("SameSite=Strict", parts)
        self.assertIn("Path=/", parts)
        self.assertFalse(any(p.lower().startswith("domain") for p in parts))
        if self.app.cfg.tls:
            self.assertTrue(c.startswith("__Host-"))
            self.assertIn("Secure", parts)
        else:
            self.assertNotIn("Secure", parts)

    def test_every_failure_looks_the_same(self):
        email, _ = self.users["a"]
        answers = set()
        for e, p in ((email, "wrong password"), ("nobody@dry.invalid", "x"), ("not an address", "x"),
                     (self.users["disabled"][0], self.users["disabled"][1])):
            code, headers, body = self.client.call("/login", "POST", body={"email": e, "password": p})
            answers.add((code, headers["Location"], body))
        self.assertEqual(answers, {(303, "/login?e=bad", b"")})
        code, _, body = self.client.call("/login?e=%3Cscript%3Ealert(1)%3C/script%3E")
        self.assertEqual(code, 200)
        self.assertNotIn(b"<script>alert", body)

    def test_a_disabled_login_reads_nothing(self):
        code, _, _ = self.client.call("/login", "POST", body=dict(zip(("email", "password"), self.users["disabled"])))
        self.assertEqual(code, 303)


# ---------------------------------------------------------------------------------------------------------
# the vectors against the in-memory store
# ---------------------------------------------------------------------------------------------------------
S.Handler.log_message = lambda self, *a: None      # quiet: one line per request otherwise


class Harness:
    tls = False

    def setUp(self):
        self.store = MemoryControl()
        self.dbs = FakeTenantDBs()
        env = tenants_env(**({"SCOUT_DASHBOARD_TLS": "1"} if self.tls else {}))
        self.app = S.App(S.Config(env), store=self.store, connect=self.dbs)
        self.app.login_max_per_account = 50            # the rate-limit tests set their own
        self.app.login_max_per_ip = 500
        self.httpd = S.make_server(self.app, ("127.0.0.1", 0))
        port = self.httpd.server_address[1]
        host = "127.0.0.1:%d" % port
        self.app.cfg.allowed_hosts = {host}
        self.client = Client(port, host, "https" if self.tls else "http")
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.users = {"a": ("a@dry.invalid", "password-of-a-1234"), "b": ("b@dry.invalid", "password-of-b-1234"),
                      "op": ("op@dry.invalid", "password-of-op-1234"), "disabled": ("off@dry.invalid", "password-off-123")}
        self.store.add_user("a@dry.invalid", self.users["a"][1], "drya")
        self.store.add_user("b@dry.invalid", self.users["b"][1], "dryb")
        self.store.add_user("op@dry.invalid", self.users["op"][1], None)
        self.store.add_user("off@dry.invalid", self.users["disabled"][1], "drya", disabled=True)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def leads(self, d):
        return d["funnel"]["leads"]


class VectorsPlainHttp(Harness, IsolationVectors, unittest.TestCase):
    """On the PC: plain http on 127.0.0.1, cookie scout_session without Secure."""

    def test_only_the_sessions_tenant_database_is_opened(self):
        a = self.login("a")
        self.dbs.seen.clear()
        for path in ("/api/data", "/api/data?tenant=dryb", "/api/data;dryb", "/api/data?niche=cro"):
            self.data(a, path, headers=[("X-Tenant", "dryb")])
        self.assertEqual(set(self.dbs.seen), {("t_drya_dash", "db_drya")})

    def test_a_tampered_session_row_still_reads_the_users_tenant(self):
        a = self.login("a")
        for s in self.store.sessions.values():
            s["tenant_id"] = "dryb"                    # as if the session row were changed behind the server
        code, body = self.data(a)
        self.assert_only_a(code, body, "tampered row")
        self.assertEqual(code, 200)

    def test_a_client_of_an_unconfigured_tenant_reads_nothing(self):
        self.store.add_user("c@dry.invalid", "password-of-c-1234", "dryc")
        self.users["c"] = ("c@dry.invalid", "password-of-c-1234")
        code, body = self.data(self.login("c"))
        self.assertEqual(code, 503)
        self.assertNotIn(b"leads", body)
        self.assertEqual(json.loads(body)["me"]["tenant"], "dryc")

    def test_the_standby_banner(self):
        a = self.login("a")
        for state, standby in (("active", False), ("standby", True), ("paused", True), (None, True)):
            self.store.state["pc"] = state
            site = json.loads(self.data(a)[1])["site"]
            self.assertEqual(site["standby"], standby, state)
            self.assertEqual(site["state"], state or "unknown")
            self.assertEqual(site["text"], S.STANDBY_TEXT if standby else "")
        self.store.site_state = mock.Mock(side_effect=pgmini.PGError("down"))
        self.assertTrue(json.loads(self.data(a)[1])["site"]["standby"])       # unreadable = standby

    def test_session_expiry(self):
        a = self.login("a")
        now = time.time()
        self.store.clock = lambda: now + self.app.session_idle_s + 1
        self.assertEqual(self.client.call("/api/data", cookie=self.cookie(a))[0], 401)
        self.store.clock = time.time
        b = self.login("b")
        for s in self.store.sessions.values():
            s["expires"] = now - 1
        self.assertEqual(self.client.call("/api/data", cookie=self.cookie(b))[0], 401)

    def test_only_the_three_forms_post(self):
        a = self.login("a")
        for path in ("/api/data", "/", "/healthz", "/send", "/approve", "/login?x=1"):
            code, _, _ = self.client.call(path, "POST", body={}, cookie=self.cookie(a))
            self.assertEqual(code, 404, path)
        for method in ("PUT", "DELETE", "PATCH"):
            self.assertEqual(self.client.call("/api/data", method, cookie=self.cookie(a))[0], 405)

    def test_a_form_must_be_a_small_urlencoded_form(self):
        code, _, _ = self.client.call("/login", "POST", body="x" * 5000)
        self.assertEqual(code, 400)
        code, _, _ = self.client.call("/login", "POST", body="email=a&email=b&password=c")
        self.assertEqual(code, 400)
        code, _, _ = self.client.call("/login", "POST", body={"email": "a", "password": "b", "tenant": "dryb"})
        self.assertEqual(code, 400)


class VectorsBehindTls(Harness, IsolationVectors, unittest.TestCase):
    """On the cloud behind Caddy: __Host-scout_session; Secure; Origin https://<host>."""
    tls = True

    def test_hsts(self):
        _, headers, _ = self.client.call("/login")
        self.assertEqual(headers["Strict-Transport-Security"], "max-age=31536000")


# ---------------------------------------------------------------------------------------------------------
# rate limit
# ---------------------------------------------------------------------------------------------------------
class RateLimit(Harness, unittest.TestCase):
    def post(self, email, password, headers=()):
        code, h, _ = self.client.call("/login", "POST", body={"email": email, "password": password}, headers=headers)
        return h["Location"]

    def test_per_account(self):
        self.app.login_max_per_account = 5
        for _ in range(5):
            self.assertEqual(self.post("a@dry.invalid", "wrong"), "/login?e=bad")
        with mock.patch.object(auth, "verify_password", wraps=auth.verify_password) as v:
            self.assertEqual(self.post("a@dry.invalid", self.users["a"][1]), "/login?e=wait")    # even the right one
            self.assertEqual(v.call_count, 0, "a limited login must not cost a hash")
        self.assertEqual(self.post("b@dry.invalid", self.users["b"][1]), "/")      # another account is not limited
        now = time.time()
        self.store.clock = lambda: now + self.app.login_window_s + 1                 # the window passes
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1]), "/")

    def test_a_success_resets_the_account_count(self):
        self.app.login_max_per_account = 3
        for _ in range(2):
            self.post("a@dry.invalid", "wrong")
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1]), "/")
        for _ in range(2):
            self.post("a@dry.invalid", "wrong")
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1]), "/")

    def test_per_client_address(self):
        self.app.login_max_per_ip = 6
        for i in range(6):
            self.assertEqual(self.post("nobody%d@dry.invalid" % i, "x"), "/login?e=bad")
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1]), "/login?e=wait")
        # a spoofed X-Forwarded-For does not get round it when no proxy is trusted
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1], [("X-Forwarded-For", "203.0.113.9")]),
                         "/login?e=wait")

    def test_behind_a_trusted_proxy_the_appended_address_counts(self):
        self.app.cfg.trust_proxy = True
        self.app.login_max_per_ip = 3
        for _ in range(3):
            self.post("nobody@dry.invalid", "x", [("X-Forwarded-For", "1.1.1.1, 198.51.100.7")])
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1], [("X-Forwarded-For", "9.9.9.9, 198.51.100.7")]),
                         "/login?e=wait")                       # same rightmost address: limited
        self.assertEqual(self.post("a@dry.invalid", self.users["a"][1], [("X-Forwarded-For", "198.51.100.8")]), "/")
        self.assertEqual({ip for _, ip, _, _ in self.store.attempts}, {"198.51.100.7", "198.51.100.8"})

    def test_every_attempt_is_recorded(self):
        self.post("a@dry.invalid", "wrong")
        self.post("A@Dry.Invalid ", self.users["a"][1])
        self.post("not an address", "x")
        self.assertEqual([(e, ok) for _, _, e, ok in self.store.attempts],
                         [("a@dry.invalid", False), ("a@dry.invalid", True), ("?not an address", False)])


# ---------------------------------------------------------------------------------------------------------
# password hashing
# ---------------------------------------------------------------------------------------------------------
class Hashing(unittest.TestCase):
    def test_format_and_salt(self):
        h1, h2 = auth.hash_password("same password"), auth.hash_password("same password")
        self.assertRegex(h1, r"^scrypt\$16384\$8\$5\$[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}$")
        self.assertNotEqual(h1, h2, "a salt per user")
        self.assertNotIn("same password", h1)

    def test_verify(self):
        h = auth.hash_password("correct horse battery")
        self.assertTrue(auth.verify_password("correct horse battery", h))
        for wrong in ("correct horse batter", "Correct horse battery", "", None, "x" * 2000):
            self.assertFalse(auth.verify_password(wrong, h), wrong)

    def test_malformed_or_absurd_stored_values_never_verify(self):
        good = auth.hash_password("pw")
        n, r, p, salt, key = good.split("$")[1:]
        for bad in ("", "plain", "pw", auth.DUMMY_HASH, good.replace("scrypt", "md5"),
                    "scrypt$%s$%s$%s$%s" % (n, r, p, salt),                       # a part missing
                    "scrypt$1024$8$5$%s$%s" % (salt, key),                        # too weak
                    "scrypt$1048576$8$5$%s$%s" % (salt, key),                     # too much memory
                    "scrypt$16384$8$5$!!!$%s" % key, None):
            self.assertFalse(auth.verify_password("pw", bad), bad)
        self.assertFalse(auth.verify_password("x", auth.DUMMY_HASH))

    def test_constant_time_compare_and_strong_parameters(self):
        src = read(os.path.join(HERE, "auth.py"))
        self.assertIn("hmac.compare_digest(candidate, key)", src)
        self.assertGreaterEqual(auth.SCRYPT_N * auth.SCRYPT_R * auth.SCRYPT_P, 2 ** 14 * 8 * 5)   # OWASP scrypt
        self.assertGreaterEqual(auth.SALT_BYTES, 16)

    def test_an_unknown_account_costs_a_hash_too(self):
        store, dbs = MemoryControl(), FakeTenantDBs()
        app = S.App(S.Config(tenants_env()), store=store, connect=dbs)
        with mock.patch.object(auth, "verify_password", wraps=auth.verify_password) as v:
            self.assertEqual(app.login("1.2.3.4", "nobody@dry.invalid", "x"), ("bad", None))
            self.assertEqual(v.call_count, 1)
            self.assertEqual(v.call_args[0][1], auth.DUMMY_HASH)

    def test_tokens_are_stored_as_keyed_hashes(self):
        t = auth.new_token()
        self.assertRegex(t, auth.TOKEN_RE)
        self.assertRegex(auth.token_hash(SESSION_KEY, t), r"^[0-9a-f]{64}$")
        self.assertNotEqual(auth.token_hash(SESSION_KEY, t), auth.token_hash("other-key" * 4, t))
        store = MemoryControl()
        store.add_user("a@dry.invalid", "pw-a-1234567", "drya")
        app = S.App(S.Config(tenants_env()), store=store, connect=FakeTenantDBs())
        _, token = app.login("1.2.3.4", "a@dry.invalid", "pw-a-1234567")
        self.assertEqual(list(store.sessions), [auth.token_hash(SESSION_KEY, token)])
        self.assertNotIn(token, json.dumps(store.sessions))

    def test_generated_passwords(self):
        ps = {auth.generate_password() for _ in range(50)}
        self.assertEqual(len(ps), 50)
        self.assertTrue(all(len(p) >= 24 and re.fullmatch(r"[A-Za-z0-9_-]+", p) for p in ps))


# ---------------------------------------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------------------------------------
class Configuration(unittest.TestCase):
    def test_cloud_needs_tls_for_a_public_name(self):
        with self.assertRaises(S.ConfigError):
            S.Config(tenants_env(SCOUT_DASHBOARD_ALLOWED_HOSTS="app.amitrixlabs.com"))
        cfg = S.Config(tenants_env(SCOUT_DASHBOARD_ALLOWED_HOSTS="app.amitrixlabs.com", SCOUT_DASHBOARD_TLS="1",
                                   SCOUT_SITE="cloud"))
        self.assertIn("app.amitrixlabs.com", cfg.allowed_hosts)
        self.assertIn("127.0.0.1:3001", cfg.allowed_hosts)
        self.assertEqual(cfg.cookie_name, "__Host-scout_session")
        self.assertIn("https://app.amitrixlabs.com", cfg.origins())
        self.assertNotIn("http://app.amitrixlabs.com", cfg.origins())

    def test_bad_values(self):
        for env in ({"SCOUT_DASHBOARD_MODE": "other"}, {"SCOUT_SITE": "mars"}, {"SCOUT_DASHBOARD_TLS": "maybe"},
                    {"SCOUT_DASHBOARD_ALLOWED_HOSTS": "a b"}, {"SCOUT_DASHBOARD_ALLOWED_HOSTS": "x/y"}):
            with self.assertRaises(S.ConfigError, msg=env):
                S.Config(tenants_env(**env))

    def test_secrets_needed(self):
        for drop in ("SCOUT_DASH_AUTH_PASSWORD", "SCOUT_DASHBOARD_SESSION_KEY"):
            env = tenants_env()
            del env[drop]
            with self.assertRaises(S.ConfigError, msg=drop):
                S.Config(env).check_secrets()
        with self.assertRaises(S.ConfigError):
            S.Config(tenants_env(SCOUT_DASHBOARD_SESSION_KEY="short")).check_secrets()
        S.Config(tenants_env()).check_secrets()

    def test_the_secrets_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dash.env")
            with open(path, "w") as fh:
                fh.write("# the dashboard's secrets\nSCOUT_DASH_AUTH_PASSWORD=from-file-xxxxxxxxxxxx\n"
                         "SCOUT_DASHBOARD_SESSION_KEY=%s\nTENANT_DRYC_DB_DASH_PASSWORD=c-pw-xxxxxxxxxxxxxxxx\n"
                         % ("f" * 32))
            cfg = S.Config({"SCOUT_DASHBOARD_MODE": "tenants", "SCOUT_DASH_SECRETS_FILE": path})
            s = cfg.check_secrets()
            self.assertEqual((s["auth"], s["tenants"]), ("from-file-xxxxxxxxxxxx", {"dryc": "c-pw-xxxxxxxxxxxxxxxx"}))
            keep = read(path)
            for foreign in ("TENANT_DRYC_MAILBOX_PASSWORD=never-here", "TENANT_ADMIN_DB_DASH_PASSWORD=reserved-id",
                            "POSTGRES_PASSWORD=superuser", "SCOUT_CONTROL_DB_PASSWORD=owner"):
                with open(path, "w") as fh:
                    fh.write(keep + foreign + "\n")
                with self.assertRaises(S.ConfigError, msg=foreign):
                    cfg.secrets()
        with self.assertRaises(S.ConfigError):
            S.Config({"SCOUT_DASHBOARD_MODE": "tenants", "SCOUT_DASH_SECRETS_FILE": "/nonexistent/x"}).secrets()

    def test_the_environment_gives_only_dashboard_secrets(self):
        cfg = S.Config(tenants_env(NOVASCOUT_MAILBOX_PASSWORD="real", TENANT_DRYA_MAILBOX_PASSWORD="x"))
        s = cfg.secrets()
        self.assertEqual(sorted(s["tenants"]), ["drya", "dryb"])
        self.assertNotIn("real", json.dumps(s))

    def test_database_and_role_names_come_from_a_valid_id_only(self):
        self.assertEqual(auth.dash_names("drya"), ("db_drya", "t_drya_dash"))
        for bad in ("Drya", "dr", "a" * 21, "dry-a", "dry_a", "admin", "drya;", "", None, "1dry"):
            with self.assertRaises(ValueError, msg=bad):
                auth.dash_names(bad)
        app = S.App(S.Config(tenants_env()), store=MemoryControl(), connect=FakeTenantDBs())
        for bad in ("db_drya", "drya'", None, "admin"):
            with self.assertRaises(S.NotReady):
                app.fetch_tenant(bad, "all")
        self.assertEqual(app.connect.seen, [])


# ---------------------------------------------------------------------------------------------------------
# no external requests: every served asset, and the CSP on every kind of response
# ---------------------------------------------------------------------------------------------------------
def outside_addresses(text):
    text = re.sub(r"data:font/woff2;base64,[A-Za-z0-9+/=]+", "", text)
    return [m.group(0) for m in re.finditer(r"(?i)(https?:)?//[\w.-]+\.[a-z]{2,}", text)]


class NoExternalRequests(Harness, unittest.TestCase):
    def test_every_served_asset(self):
        self.assertEqual(set(S.ASSETS), {"/", "/login"})
        for route, path in S.ASSETS.items():
            html = read(path)
            self.assertEqual(outside_addresses(html), [], route)
            self.assertNotRegex(html, r"(?i)@import|<link[^>]+(stylesheet|preload|prefetch|dns-prefetch|preconnect)"
                                      r"|<script[^>]+src=|<iframe|<img[^>]+src=|<object|<embed|<base|<meta[^>]+refresh"
                                      r"|new WebSocket|EventSource|sendBeacon|XMLHttpRequest|importScripts", route)
            self.assertEqual(sorted(set(re.findall(r"url\(([^);]{0,15})", html))), ["data:font/woff2"], route)
            self.assertEqual(set(re.findall(r'<link rel="icon" href="([^"]*)"', html)), {"data:,"}, route)
            for action in re.findall(r'action="([^"]*)"', html):
                self.assertIn(action, ("/login", "/logout", "/tenant"), route)
            self.assertTrue(set(re.findall(r'method="([^"]*)"', html)) <= {"post"}, route)
        index = read(S.INDEX)
        self.assertEqual(re.findall(r"fetch\(([^,)]+)", index), ['"/api/data?niche="+encodeURIComponent(asked'])
        self.assertEqual(sorted(re.findall(r'action="([^"]*)"', index)), ["/logout", "/tenant"])
        self.assertNotIn("<script", read(S.LOGIN))

    def test_the_csp_on_every_response(self):
        a = self.login()
        cases = [("/", None), ("/", a), ("/login", None), ("/api/data", None), ("/api/data", a), ("/healthz", None),
                 ("/nope", a), ("/api/data?tenant=x", a)]
        seen = set()
        for path, token in cases:
            code, headers, _ = self.client.call(path, cookie=self.cookie(token) if token else None)
            seen.add(code)
            self.check_headers(headers, path)
        code, headers, _ = self.client.call("/", host="evil.example")
        self.check_headers(headers, "421")
        code, headers, _ = self.client.call("/login", "POST", body={}, origin="http://evil.example")
        self.check_headers(headers, "403")
        self.assertTrue({200, 303, 401, 404, 400} <= seen, seen)

    def login(self):
        _, headers, _ = self.client.call("/login", "POST", body={"email": "a@dry.invalid", "password": self.users["a"][1]})
        return cookie_value(headers, self.app.cfg.cookie_name)

    def cookie(self, token):
        return "%s=%s" % (self.app.cfg.cookie_name, token)

    def check_headers(self, headers, what):
        csp = headers["Content-Security-Policy"]
        self.assertEqual(csp, S.CSP, what)
        directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
        self.assertEqual(directives["default-src"], "'none'")
        self.assertEqual(directives["connect-src"], "'self'")
        self.assertEqual(directives["form-action"], "'self'")
        self.assertEqual(directives["frame-ancestors"], "'none'")
        self.assertNotRegex(csp, r"https?:|\*|//")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff", what)
        self.assertEqual(headers["Cache-Control"], "no-store", what)
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        # no-referrer makes a real browser send `Origin: null` on the sign-in form, which the Origin check then
        # refuses (Chrome, 2026-11-29). same-origin keeps the real Origin and still leaks nothing elsewhere.
        self.assertEqual(headers["Referrer-Policy"], "same-origin", what)

    def test_the_page_shows_the_standby_banner_text(self):
        index = read(S.INDEX)
        self.assertIn(S.STANDBY_TEXT, index)
        self.assertIn('id="standby" role="status" hidden', index)


if __name__ == "__main__":
    unittest.main(verbosity=2)
