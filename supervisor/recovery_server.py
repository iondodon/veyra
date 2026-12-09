"""The supervisor's own address: the recovery page and its sign-in, nothing else.

It listens on every interface, on port 8398 unless VEYRA_RECOVERY_PORT says otherwise. It never
touches the agent's traffic: the agent serves whatever it likes, wherever it likes, and this page
only offers the ways back (retry startup, discard uncommitted agent changes, restore the last working
version). It works the same whether the agent runs, starts, fails or is gone.

Every browser signs in on ``/sign-in`` with the recovery password (``access.py``), the supervisor's
own, and then carries a session cookie. Without one, the page redirects
to ``/sign-in`` and API calls get 401. Until a password exists, ``/sign-in`` asks the first visitor
to set it.

Host names are refused, so a hostile website can't reach recovery through DNS rebinding, and POSTs
must come from the page's own origin. It never imports agent code.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import socketserver
import threading
from urllib.parse import urlsplit

from access import COOKIE, SESSION_SECONDS, AccessError
from recovery import RecoveryError
from repository import GitError

PAGE = Path(__file__).resolve().parent / "page"
PAGES = {"/": "recovery.html", "/sign-in": "sign-in.html"}
ASSETS = {
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/recovery.js": ("recovery.js", "text/javascript; charset=utf-8"),
    "/sign-in.js": ("sign-in.js", "text/javascript; charset=utf-8"),
}
# What a browser may open before it signs in. Setting the password is open only while none exists.
OPEN = {"/sign-in", "/style.css", "/sign-in.js", "/api/access", "/api/sign-in"}
PASSWORD = "/api/password"
MAX_BODY_BYTES = 100_000
SAFE_NEXT = re.compile(r"/(?!/)[A-Za-z0-9/_.\-]*")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class RecoveryServer:
    """``status`` is the lifecycle's view."""

    def __init__(self, recovery, status, access):
        self.recovery = recovery
        self.status = status
        self.access = access
        self.httpd = None

    def start(self, port: int, host: str = "0.0.0.0") -> int:
        """Serve in background threads; return the bound port."""
        self.httpd = _HTTPServer((host, port), _Handler)
        self.httpd.owner = self
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self.httpd.server_port

    def close(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # ThreadingHTTPServer would also look up this computer's own name (socket.getfqdn), which can
        # stall startup for many seconds on macOS. Nothing here uses that name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        pass  # Pages often close sockets mid-response while reloading.


class _Refusal(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class _Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "Veyra"
    sys_version = ""

    def log_message(self, *_args):
        pass

    # Who is asking --------------------------------------------------------------------------

    def allowed_host(self) -> bool:
        """Only IP addresses and localhost, never DNS names that could be rebound."""
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            return False
        host, port = hosts[0], self.server.server_port
        if host in (f"localhost:{port}", f"127.0.0.1:{port}", f"{self.connection.getsockname()[0]}:{port}"):
            return True
        address, separator, public_port = host.partition(":")
        if separator and not (public_port.isascii() and public_port.isdigit()
                              and 0 < int(public_port) <= 65535):
            return False
        try:
            address = ipaddress.IPv4Address(address)
        except ValueError:
            return False
        return address.is_global and not address.is_multicast

    def signed_in(self) -> bool:
        return self.server.owner.access.signed_in(self.headers.get("Cookie"))

    # Requests -------------------------------------------------------------------------------

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        path = urlsplit(self.path).path
        try:
            if not self.allowed_host():
                raise _Refusal(403, "Open recovery using this computer's IP address or localhost.")
            if self.command == "POST" and self.headers.get_all("Origin", []) != [f"http://{self.headers['Host']}"]:
                raise _Refusal(403, "Send requests from the recovery page.")
            if not self.may_enter(path):
                if path in PAGES:
                    return self.redirect("/sign-in" + (f"?next={path}" if path != "/" and SAFE_NEXT.fullmatch(path) else ""))
                raise _Refusal(401, "Sign in to keep using recovery.")
            return self.serve(path)
        except _Refusal as refusal:
            return self.send_json(refusal.status, {"error": str(refusal)})
        except AccessError as error:
            return self.send_json(error.status, {"error": str(error)})
        except (RecoveryError, GitError) as error:
            return self.send_json(409, {"error": str(error)})

    def may_enter(self, path) -> bool:
        if path in OPEN or self.signed_in():
            return True
        return path == PASSWORD and not self.server.owner.access.state()["password_set"]

    def serve(self, path):
        owner = self.server.owner
        if self.command == "GET":
            if path in PAGES:
                return self.send_file(PAGES[path], "text/html; charset=utf-8")
            if path in ASSETS:
                return self.send_file(*ASSETS[path])
            if path == "/api/access":
                return self.send_json(200, {"signed_in": self.signed_in(), **owner.access.state()})
            if path == "/api/recovery":
                return self.send_json(200, owner.status())
            raise _Refusal(404, "Page not found.")
        if path == "/api/sign-in":
            session = owner.access.sign_in(self.read_json().get("password"))
            return self.send_json(200, {"ok": True}, session=session)
        if path == "/api/sign-out":
            self.read_json()
            return self.send_json(200, {"ok": True}, session="")
        if path == PASSWORD:
            payload = self.read_json()
            session = owner.access.set_password(payload.get("new_password"), payload.get("current_password"))
            return self.send_json(200, {"ok": True}, session=session)
        if path == "/api/recovery/preview":
            return self.send_json(200, owner.recovery.preview(self.read_json().get("action")))
        if path == "/api/recovery/action":
            owner.recovery.request(self.read_json())
            return self.send_json(202, {"ok": True})
        raise _Refusal(404, "Page not found.")

    # Answering ------------------------------------------------------------------------------

    def read_json(self) -> dict:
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
        except (ValueError, UnicodeDecodeError):
            raise _Refusal(400, "Send a JSON object.") from None
        if not isinstance(payload, dict):
            raise _Refusal(400, "Send a JSON object.")
        return payload

    def redirect(self, location):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()

    def send_file(self, name, content_type, status=200):
        self.send(status, (PAGE / name).read_bytes(), content_type)

    def send_json(self, status, data, session=None):
        self.send(status, json.dumps(data).encode(), "application/json; charset=utf-8", session)

    def send(self, status, body, content_type, session=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        if session is not None:
            # An empty session signs this device out.
            age = SESSION_SECONDS if session else 0
            self.send_header("Set-Cookie", f"{COOKIE}={session}; Max-Age={age}; Path=/; HttpOnly; SameSite=Strict")
        self.end_headers()
        self.wfile.write(body)
