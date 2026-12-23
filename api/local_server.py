"""Local development server:  python3 api/local_server.py   ->  http://localhost:8090
Serves index.html, the API (same handler as Lambda, in-memory store saved to .localdata/db.json) and local file storage."""
import json
import mimetypes
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DATA = os.environ.get("LOCAL_DATA") or os.path.join(ROOT, ".localdata")
os.makedirs(os.path.join(DATA, "files", "uploads"), exist_ok=True)
os.environ.setdefault("LOCAL_FILES", os.path.join(DATA, "files"))
os.environ.setdefault("ADMIN_EMAIL", "admin@example.com")
os.environ.setdefault("ADMIN_PASSWORD", "AdminPass12345")
sys.path.insert(0, os.path.dirname(__file__))
import handler as h  # noqa: E402

h.configure(h.MemStore(os.path.join(DATA, "db.json")), h.LocalFiles())
if h.install_seed():
    print("Installed the bundled sample course.")


class Req(BaseHTTPRequestHandler):
    def _send(self, status, body, ctype="application/octet-stream", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _api(self, method):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        r = h.handler({"requestContext": {"http": {"method": method}}, "rawPath": self.path.split("?")[0],
                       "headers": dict(self.headers), "body": body})
        self._send(r["statusCode"], r["body"].encode(), "application/json")

    def do_GET(self):
        p = self.path.split("?")[0]
        if p.startswith("/api/"):
            return self._api("GET")
        if p.startswith("/files/"):
            f = os.path.join(DATA, "files", os.path.normpath(p[7:]).lstrip("./"))
            if os.path.isfile(f):
                return self._send(200, open(f, "rb").read(), mimetypes.guess_type(f)[0] or "application/octet-stream")
            return self._send(404, b"not found")
        return self._send(200, open(os.path.join(ROOT, "index.html"), "rb").read(), "text/html; charset=utf-8")

    def do_PUT(self):
        p = self.path.split("?")[0]
        if p.startswith("/api/local-upload/"):
            key = p[len("/api/local-upload/"):]
            if not h.KEY_RE.match(key):
                return self._send(400, b"bad key")
            n = int(self.headers.get("Content-Length") or 0)
            open(os.path.join(DATA, "files", key), "wb").write(self.rfile.read(n))
            return self._send(200, b"{}", "application/json")
        return self._api("PUT")

    def do_POST(self):
        self._api("POST")

    def do_DELETE(self):
        self._api("DELETE")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8090"))
    print(f"Grovator local server on http://localhost:{port}  (admin: {os.environ['ADMIN_EMAIL']} / {os.environ['ADMIN_PASSWORD']})")
    ThreadingHTTPServer(("", port), Req).serve_forever()
