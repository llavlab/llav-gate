"""Fake /score server for hook smoke tests (no model): p = P_FIXED for every pair. Binds 127.0.0.1."""
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
P = float(sys.argv[2]) if len(sys.argv) > 2 else 0.02
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0); pairs = json.loads(self.rfile.read(n))["pairs"]
        ps = [0.97 if "next step" in q else P for q, _ in pairs]
        b = json.dumps({"p": ps}).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
