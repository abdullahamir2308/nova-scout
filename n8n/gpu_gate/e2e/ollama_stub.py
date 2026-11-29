"""Stand-in for Ollama (port 24434) and for the fixture leads' websites (port 80) in the W4 sandbox.

Mode, read per request from /tmp/stub_mode (default "up"):
  up    /api/version answers {"version": ...}; /api/generate answers a schema-shaped JSON in `response`
  hang  every Ollama request is accepted and never answered (a tunnel that drops packets after connect)
Every request is logged to stdout: `docker logs w4t-stub` is the evidence of what n8n called.
"""
import http.server
import json
import sys
import threading
import time

_LOCK = threading.Lock()


def print(line, flush=True):  # noqa: A001 -- one whole line per request, even from concurrent handler threads
    with _LOCK:
        sys.stdout.write(str(line) + "\n")
        sys.stdout.flush()

PAGE = ("<html><head><title>Stub Clinical Research</title></head><body><h1>Stub Clinical Research Ltd</h1>"
        "<p>We are an independent contract research organisation (CRO) running Phase II and Phase III oncology "
        "and cardiovascular trials for sponsors across India and Eastern Europe. Our team of forty clinical "
        "research associates, data managers and medical monitors supports feasibility, site selection, "
        "monitoring and data management.</p><p>Founded in 2012 by Dr. Asha Rao, Managing Director, the company "
        "works from its head office in Pune.</p><p><a href=\"/about\">About</a> <a href=\"/services\">Services</a>"
        " <a href=\"/team\">Team</a></p></body></html>")

EXTRACTION = {"company_type": "CRO", "therapeutic_areas": ["Oncology", "Cardiovascular"], "phases": ["Phase II"],
              "founder_name": "Asha Rao", "founder_title": "Managing Director", "employee_estimate": 40,
              "city": "Pune", "site_quality_notes": "A plain site with service and team pages (w4t stub)."}


def mode():
    try:
        with open("/tmp/stub_mode") as fh:
            return fh.read().strip() or "up"
    except OSError:
        return "up"


class Ollama(http.server.BaseHTTPRequestHandler):
    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _hang(self):
        print("ollama %s %s -> HANG" % (self.command, self.path), flush=True)
        time.sleep(120)

    def do_GET(self):
        if mode() == "hang":
            return self._hang()
        print("ollama GET %s -> up" % self.path, flush=True)
        if self.path == "/api/version":
            return self._send({"version": "0.0.0-w4t-stub"})
        self.send_error(404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"{}")
        if mode() == "hang":
            return self._hang()
        props = ((req.get("format") or {}).get("properties") or {})
        out = {"rationale": "A CRO in a target geography running oncology trials (w4t stub rationale, long "
                            "enough to pass the length check)."} if "rationale" in props else EXTRACTION
        print("ollama POST %s model=%s num_ctx=%s keep_alive=%s -> %s" % (
            self.path, req.get("model"), (req.get("options") or {}).get("num_ctx"), req.get("keep_alive"),
            "rationale" if "rationale" in props else "extraction"), flush=True)
        return self._send({"model": req.get("model"), "response": json.dumps(out), "done": True})

    def log_message(self, *a):
        pass


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        print("site %s %s%s" % (self.command, self.headers.get("Host"), self.path), flush=True)
        body = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


for port, h in ((24434, Ollama), (80, Site)):
    s = http.server.ThreadingHTTPServer(("0.0.0.0", port), h)
    s.daemon_threads = True
    threading.Thread(target=s.serve_forever, daemon=True).start()
print("w4t stub up: ollama :24434, sites :80", flush=True)
threading.Event().wait()
