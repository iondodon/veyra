"""The recovery page and its JSON API, on 127.0.0.1 only.

The server knows nothing about the agent's own web app. It accepts requests
only under a loopback Host name, which defeats DNS rebinding, and accepts
POSTs only from its own origin.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from urllib.parse import urlsplit

from recovery import RecoveryError
from repository import GitError

PAGE = Path(__file__).resolve().parent / "page"
ASSETS = {
    "/": ("recovery.html", "text/html; charset=utf-8"),
    "/recovery": ("recovery.html", "text/html; charset=utf-8"),
    "/recovery.css": ("recovery.css", "text/css; charset=utf-8"),
    "/recovery.js": ("recovery.js", "text/javascript; charset=utf-8"),
}
MAX_BODY_BYTES = 100_000
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


class RecoveryServer:
    def __init__(self, recovery, status):
        self.recovery = recovery
        self.status = status
        self.httpd = None

    def start(self, port: int) -> int:
        """Serve in background threads; return the bound port."""
        self.httpd = _HTTPServer(("127.0.0.1", port), _Handler)
        self.httpd.owner = self
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.httpd.server_port

    def close(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # A dropped connection is not worth a traceback on stderr.


class _Refusal(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "VeyraRecovery"
    sys_version = ""

    def log_message(self, *_args):
        pass

    def do_GET(self):
        try:
            self._require_local_host()
            path = urlsplit(self.path).path
            if path == "/api/recovery":
                return self._send_json(200, self.server.owner.status())
            if path not in ASSETS:
                raise _Refusal(404, "Page not found.")
        except _Refusal as refusal:
            return self._send_json(refusal.status, {"error": str(refusal)})
        name, content_type = ASSETS[path]
        self._send(200, (PAGE / name).read_bytes(), content_type)

    def do_POST(self):
        recovery = self.server.owner.recovery
        try:
            self._require_local_host()
            if self.headers.get_all("Origin", []) != [f"http://{self.headers['Host']}"]:
                raise _Refusal(403, "Use the local recovery page.")
            path = urlsplit(self.path).path
            if path not in ("/api/recovery/preview", "/api/recovery/action"):
                raise _Refusal(404, "Page not found.")
            payload = self._read_json()
            if path == "/api/recovery/preview":
                return self._send_json(200, recovery.preview(payload.get("action")))
            recovery.request(payload)
            return self._send_json(202, {"ok": True})
        except _Refusal as refusal:
            return self._send_json(refusal.status, {"error": str(refusal)})
        except (RecoveryError, GitError) as exc:
            return self._send_json(409, {"error": str(exc)})

    def _require_local_host(self) -> None:
        port = self.server.server_port
        if self.headers.get_all("Host", []) not in ([f"localhost:{port}"], [f"127.0.0.1:{port}"]):
            raise _Refusal(403, "Use the local recovery address.")

    def _read_json(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise _Refusal(400, "Send the request with a Content-Length.")
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            raise _Refusal(415, "Send JSON.")
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise _Refusal(400, "Send the request with a Content-Length.") from None
        if length > MAX_BODY_BYTES:
            raise _Refusal(413, "The request is too large.")
        if length <= 0:
            raise _Refusal(400, "Send a JSON object.")
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            raise _Refusal(400, "Send a JSON object.") from None
        if not isinstance(payload, dict):
            raise _Refusal(400, "Send a JSON object.")
        return payload

    def _send_json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data).encode(), "application/json; charset=utf-8")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)
