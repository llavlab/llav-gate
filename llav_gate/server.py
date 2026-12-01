"""Persistent local judge for the hook: binds 127.0.0.1 only, one forward at a time.
POST /score {"pairs": [[question, state], ...], "adapter": "r3" | "l4r2"} -> {"p": [...]};  GET /health.
One base model in memory; the adapter is switched per request."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_PAIRS = 64
MAX_BODY = 2_000_000


def serve(port: int = 18450, idle_exit_s: float = 0.0, device: str | None = None, backend: str = "mlx"):
    from .gate import load_judge
    J = load_judge(backend, device)
    lock = threading.Lock()
    stats = {"requests": 0, "pairs": 0, "since": time.time(), "last": time.time()}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == "/health":
                self._send(200, {"status": "ok", "model": J.label, "adapters": J.adapters, **stats})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/score":
                return self._send(404, {"error": "not found"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._send(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(n))
                pairs = body["pairs"]
                adapter = str(body.get("adapter") or "r3")
                assert isinstance(pairs, list) and 0 < len(pairs) <= MAX_PAIRS and adapter in J.adapters
                pairs = [(str(q), str(s)) for q, s in pairs]
            except Exception:  # noqa: BLE001
                return self._send(400, {"error": f"expected {{pairs: [[question, state], ...] (<= 64), adapter: one of "
                                                 f"{J.adapters}}}"})
            with lock:
                p = J.score(pairs, adapter=adapter)
                stats["requests"] += 1
                stats["pairs"] += len(pairs)
                stats["last"] = time.time()
            self._send(200, {"p": p})

    srv = ThreadingHTTPServer(("127.0.0.1", port), H)
    print(f"llav-gate judge on 127.0.0.1:{port} ({J.label}, loaded in {J.load_s:.1f}s)", flush=True)
    if idle_exit_s > 0:
        def watchdog():
            while True:
                time.sleep(30)
                if time.time() - stats["last"] > idle_exit_s:
                    srv.shutdown()
                    return
        threading.Thread(target=watchdog, daemon=True).start()
    srv.serve_forever()
