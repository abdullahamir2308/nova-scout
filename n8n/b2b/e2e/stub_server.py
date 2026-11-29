"""W6 sandbox stub: canned Ollama answers on :11434 and two fake company websites on :80.

Never a real model (the e2e must not load qwen3.5:9b). The answers are chosen by what the prompt is:
  * an enrichment call (its schema has `fact_quote`)  -> the facts of whichever company the prompt names;
  * a scoring call (its schema has `fit`)             -> FitCo fits the ICP, NoFit does not.
Every request is appended to /tmp/requests.jsonl so the e2e can check the request shape (model, num_ctx,
keep_alive, think, format, /api/generate).
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITES = {
    "fitco.example": (
        "<html><head><title>FitCo Logistics</title></head><body>"
        "<nav><a href='/about'>About us</a> <a href='/contact'>Contact</a></nav>"
        "<h1>FitCo Logistics</h1><p>Independent logistics company based in Hamburg.</p>"
        "<p>We run our own 12,000 m2 warehouse in Hamburg-Billbrook and still take most delivery bookings by phone.</p>"
        "<p>Family-owned since 1987, with a team of 85 people.</p></body></html>"
    ),
    "nofit.example": (
        "<html><head><title>NoFit Bakery</title></head><body>"
        "<h1>NoFit Bakery</h1><p>Artisan sourdough bread baked fresh every morning in Munich.</p>"
        "<p>Visit our cafe for coffee and cake. Open daily from 7am.</p>"
        "<p>Every loaf is shaped by hand from rye and spelt flour milled in Bavaria, and we bake cakes to order "
        "for birthdays and weddings.</p></body></html>"
    ),
}
ABOUT = "<html><body><h2>About</h2><p>Our warehouse team handles pallets for retailers across northern Germany.</p></body></html>"

EXTRACT = {
    "FitCo": {"company_name": "FitCo Logistics", "city": "Hamburg", "category": "logistics company",
              "summary": "An independent, family-owned logistics company in Hamburg with its own warehouse.",
              "fact_quote": "own 12,000 m2 warehouse in Hamburg-Billbrook", "employee_estimate": 85,
              "founder_name": None, "founder_title": None},
    "NoFit": {"company_name": "NoFit Bakery", "city": "Munich", "category": "bakery",
              "summary": "An artisan bakery and cafe in Munich.",
              # Not on the page verbatim: Normalise must reject it rather than send it.
              "fact_quote": "award-winning bakery chain with 40 shops", "employee_estimate": None,
              "founder_name": None, "founder_title": None},
}
SCORE = {
    "FitCo": {"fit": "fits", "reason": "An independent logistics company with its own warehouse that books by phone."},
    "NoFit": {"fit": "does_not_fit", "reason": "A bakery, not a logistics company."},
}


def who(prompt):
    return "NoFit" if "NoFit" in prompt else "FitCo"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        port = self.server.server_address[1]
        if port == 11434:
            return self._send(200, json.dumps({"version": "stub"}), "application/json")
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        host = host[4:] if host.startswith("www.") else host
        if host not in SITES:
            return self._send(404, "no such site", "text/plain")
        path = self.path.split("?")[0].rstrip("/")
        if path == "":
            return self._send(200, SITES[host], "text/html; charset=utf-8")
        if path == "/about" and host == "fitco.example":
            return self._send(200, ABOUT, "text/html; charset=utf-8")
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace")
        try:
            req = json.loads(raw)
        except ValueError:
            return self._send(400, "bad json", "text/plain")
        with open("/tmp/requests.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"path": self.path, "body": req}) + "\n")
        if self.path != "/api/generate":
            return self._send(404, json.dumps({"error": "only /api/generate"}), "application/json")
        props = (req.get("format") or {}).get("properties", {})
        prompt = str(req.get("prompt", ""))
        if "fact_quote" in props:
            answer = EXTRACT[who(prompt)]
        elif "fit" in props:
            answer = SCORE[who(prompt)]
        else:
            return self._send(400, json.dumps({"error": "unknown schema"}), "application/json")
        out = {"model": req.get("model"), "response": json.dumps(answer), "done": True}
        return self._send(200, json.dumps(out), "application/json")


def serve(port):
    ThreadingHTTPServer(("0.0.0.0", port), H).serve_forever()


if __name__ == "__main__":
    threading.Thread(target=serve, args=(80,), daemon=True).start()
    serve(11434)
