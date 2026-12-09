"""Veyra's one address: sign-in, recovery, and everything else passed on to the agent.

The front door listens on every interface (port 3000 unless VEYRA_WEB_PORT says otherwise). The
agent never listens on the network: it serves HTTP on a Unix socket only the owner can open, and
the front door forwards each request there, saying who sent it:

- **This computer**: a loopback address with a ``localhost`` or ``127.0.0.1`` Host header. It never
  signs in.
- **Another device**: signs in on ``/sign-in`` with the owner's password (``access.py``) and then
  carries a session cookie. Without one, pages redirect to ``/sign-in`` and API calls get 401.

Host names are refused, so a hostile website can't reach Veyra through DNS rebinding, and POSTs must
come from the page's own origin. Browsers can't set the header that tells the agent who is asking:
only the front door adds it, on a socket browsers can't reach.

The front door owns ``/sign-in``, ``/recovery`` and everything under ``/supervisor/``. When the
agent doesn't answer, a page request gets the recovery page instead of an error, so the way back is
always one address away. It never imports agent code.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import ipaddress
import json
from pathlib import Path
import re
import socket
import threading
from urllib.parse import urlsplit

from access import COOKIE, SESSION_SECONDS, AccessError
from recovery import RecoveryError
from repository import GitError

PAGE = Path(__file__).resolve().parent / "page"
PAGES = {"/recovery": "recovery.html", "/sign-in": "sign-in.html"}
ASSETS = {
    "/supervisor/style.css": ("style.css", "text/css; charset=utf-8"),
    "/supervisor/recovery.js": ("recovery.js", "text/javascript; charset=utf-8"),
    "/supervisor/sign-in.js": ("sign-in.js", "text/javascript; charset=utf-8"),
}
# What another device may open before it signs in.
OPEN = {"/sign-in", "/supervisor/style.css", "/supervisor/sign-in.js", "/supervisor/api/access",
        "/supervisor/api/sign-in"}
MAX_BODY_BYTES = 100_000          # The front door's own JSON.
MAX_FORWARDED_BYTES = 1 << 30     # Bodies streamed to the agent, which sets its own limits too.
CHUNK_BYTES = 64 << 10
DRAIN_BYTES = 16 << 20            # After an early refusal, read this much more so the answer arrives cleanly.
AGENT_TIMEOUT_SECONDS = 30
PROBE_TIMEOUT_SECONDS = 1
CLIENT_HEADER = "X-Veyra-Client"
# Request headers the agent may see. Cookies and credentials stay at the front door.
FORWARDED_REQUEST_HEADERS = ("Content-Type", "Accept", "Accept-Language", "User-Agent",
                             "If-None-Match", "If-Modified-Since", "Range", "If-Range")
NOT_RETURNED = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade",
                "proxy-authenticate", "proxy-authorization", "server", "date"}
SAFE_NEXT = re.compile(r"/(?!/)[A-Za-z0-9/_.\-]*")
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class FrontDoor:
    def __init__(self, recovery, status, access, agent_socket):
        self.recovery = recovery
        self.status = status
        self.access = access
        self.agent_socket = Path(agent_socket)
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

    def agent_answers(self) -> bool:
        """Whether the agent answers on its socket right now."""
        connection = AgentConnection(self.agent_socket, PROBE_TIMEOUT_SECONDS)
        try:
            connection.request("GET", "/_health", headers={CLIENT_HEADER: "local"})
            return connection.getresponse().status < 500
        except (OSError, http.client.HTTPException):
            return False
        finally:
            connection.close()


class AgentConnection(http.client.HTTPConnection):
    """HTTP to the agent over its Unix socket."""

    def __init__(self, path, timeout):
        super().__init__("veyra", timeout=timeout)
        self.socket_path = str(path)

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError:
            sock.close()
            raise
        self.sock = sock


class _HTTPServer(ThreadingHTTPServer):
    daemon_threads = True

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

    def local(self) -> bool:
        port = self.server.server_port
        return (ipaddress.ip_address(self.client_address[0]).is_loopback
                and self.headers.get("Host") in (f"localhost:{port}", f"127.0.0.1:{port}"))

    def signed_in(self) -> bool:
        return self.server.owner.access.signed_in(self.headers.get("Cookie"))

    def wants_page(self, path) -> bool:
        return (self.command == "GET" and not path.startswith(("/api/", "/supervisor/"))
                and "text/html" in self.headers.get("Accept", ""))

    # Requests -------------------------------------------------------------------------------

    def do_GET(self):
        self.handle_request()

    def do_HEAD(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        path = urlsplit(self.path).path
        try:
            if not self.allowed_host():
                raise _Refusal(403, "Open Veyra using this computer's IP address or localhost.")
            if self.command == "POST" and self.headers.get_all("Origin", []) != [f"http://{self.headers['Host']}"]:
                raise _Refusal(403, "Send requests from the Veyra page.")
            local = self.local()
            if not local and path not in OPEN and not self.signed_in():
                if self.wants_page(path) or path in PAGES:
                    return self.redirect("/sign-in" + (f"?next={path}" if path != "/" and SAFE_NEXT.fullmatch(path) else ""))
                raise _Refusal(401, "Sign in to keep using Veyra.")
            if path in PAGES or path in ASSETS or path.startswith("/supervisor/"):
                if self.command == "HEAD":
                    raise _Refusal(405, "Use GET.")
                return self.serve_own(path, local)
            return self.forward(path, local)
        except _Refusal as refusal:
            return self.send_json(refusal.status, {"error": str(refusal)})
        except AccessError as error:
            return self.send_json(error.status, {"error": str(error)})
        except (RecoveryError, GitError) as error:
            return self.send_json(409, {"error": str(error)})

    def serve_own(self, path, local):
        owner = self.server.owner
        if self.command == "GET":
            if path in PAGES:
                return self.send_file(PAGES[path], "text/html; charset=utf-8")
            if path in ASSETS:
                return self.send_file(*ASSETS[path])
            if path == "/supervisor/api/access":
                return self.send_json(200, {"local": local, "signed_in": local or self.signed_in(),
                                            **owner.access.state()})
            if path == "/supervisor/api/recovery":
                return self.send_json(200, {**owner.status(), "answering": owner.agent_answers(), "local": local})
            raise _Refusal(404, "Page not found.")
        if path == "/supervisor/api/sign-in":
            if local:
                raise _Refusal(409, "This computer doesn't need to sign in.")
            session = owner.access.sign_in(self.read_json().get("password"))
            return self.send_json(200, {"ok": True}, session=session)
        if path == "/supervisor/api/sign-out":
            self.read_json()
            return self.send_json(200, {"ok": True}, session="")
        if path == "/supervisor/api/password":
            payload = self.read_json()
            session = owner.access.set_password(payload.get("new_password"), payload.get("current_password"),
                                                local=local)
            return self.send_json(200, {"ok": True}, session=None if local else session)
        if path == "/supervisor/api/unlock":
            self.read_json()
            if not local:
                raise _Refusal(403, "Unlock sign-in on the computer running Veyra.")
            owner.access.unlock()
            return self.send_json(200, {"ok": True})
        if path == "/supervisor/api/recovery/preview":
            return self.send_json(200, owner.recovery.preview(self.read_json().get("action")))
        if path == "/supervisor/api/recovery/action":
            payload = self.read_json()
            if not local and payload.get("action") in ("discard", "restore"):
                owner.access.verify(payload.get("password"), "change Veyra's code from another device")
            owner.recovery.request({key: value for key, value in payload.items() if key != "password"})
            return self.send_json(202, {"ok": True})
        raise _Refusal(404, "Page not found.")

    # Passing requests to the agent ----------------------------------------------------------

    def forward(self, path, local):
        """Pass the request to the agent's socket, streaming the body both ways."""
        length = 0
        if self.command == "POST":
            if self.headers.get("Transfer-Encoding"):
                raise _Refusal(400, "Send the request with a Content-Length.")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise _Refusal(400, "Send the request with a Content-Length.") from None
            if not 0 <= length <= MAX_FORWARDED_BYTES:
                raise _Refusal(413, "The request is too large.")
        query = urlsplit(self.path).query
        connection = AgentConnection(self.server.owner.agent_socket, AGENT_TIMEOUT_SECONDS)
        try:
            try:
                connection.connect()
            except OSError:
                if self.wants_page(path):
                    return self.send_file("recovery.html", "text/html; charset=utf-8", status=503)
                raise _Refusal(503, "Veyra isn't answering right now. It may be restarting.") from None
            connection.putrequest(self.command, path + (f"?{query}" if query else ""), skip_accept_encoding=True)
            for name in FORWARDED_REQUEST_HEADERS:
                if self.headers.get(name):
                    connection.putheader(name, self.headers[name])
            if self.command == "POST":
                connection.putheader("Content-Length", str(length))
            connection.putheader(CLIENT_HEADER, "local" if local else "remote")
            connection.endheaders()
            remaining = length
            while remaining > 0:
                chunk = self.rfile.read(min(CHUNK_BYTES, remaining))
                if not chunk:
                    self.close_connection = True
                    return  # The device stopped sending; nobody is left to answer.
                remaining -= len(chunk)
                try:
                    connection.send(chunk)
                except OSError:
                    # The agent answered before reading everything (a refusal); that answer stands.
                    # Read a little more of the device's body, so closing doesn't reset the answer away.
                    self.close_connection = True
                    while 0 < remaining <= DRAIN_BYTES and (chunk := self.rfile.read(min(CHUNK_BYTES, remaining))):
                        remaining -= len(chunk)
                    break
            try:
                response = connection.getresponse()
            except (OSError, http.client.HTTPException):
                raise _Refusal(502, "Veyra stopped answering this request. Try again.") from None
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() in NOT_RETURNED or (name.lower() == "set-cookie" and value.startswith(COOKIE + "=")):
                    continue
                self.send_header(name, value)
            self.end_headers()
            try:
                while chunk := response.read(CHUNK_BYTES):
                    self.wfile.write(chunk)
            except (OSError, http.client.HTTPException):
                self.close_connection = True
        finally:
            connection.close()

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
        if self.command != "HEAD":
            self.wfile.write(body)
