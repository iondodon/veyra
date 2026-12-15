"""Veyra's web server: the chat page, its JSON API and sign-in, on Veyra's own port.

It listens on every interface, on VEYRA_WEB_PORT (8397 unless set).

Every browser signs in with Veyra's password (``access.py``), the computer running Veyra included,
and then carries a session cookie. Without one, pages redirect to ``/sign-in`` and API calls get
401. Until a password exists, ``/sign-in`` asks the first visitor to set it. The sign-in page, the
files it needs, ``/api/version`` and ``/_health`` (only whether Veyra is ready and busy) are open.

Host names are refused, so a hostile website can't reach Veyra through DNS rebinding, and POSTs must
come from the page's own origin.
"""

from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
from pathlib import Path
import re
import socketserver
import threading
from urllib.parse import parse_qs, urlsplit

from access import COOKIE, SESSION_SECONDS, AccessError

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".woff2": "font/woff2"}
CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
MAX_BODY = 100000      # any request but a signed-in browser's chat message
UNLIMITED = {"/api/messages"}  # a chat message can be as long as the owner likes
REFUSED = object()
# What a browser may open before it signs in. Setting the password is open only while none exists.
OPEN = {"/sign-in", "/sign-in.js", "/chat.css", "/theme.js", "/updates.js", "/veyra-icon.svg",
        "/api/version", "/api/access", "/api/sign-in", "/_health"}
OPEN_PREFIXES = ("/fonts/",)
PASSWORD = "/api/password"
SAFE_NEXT = re.compile(r"/(?!/)[A-Za-z0-9/_.\-]*")


def load_pages(directory=WEB):
    """Every page and asset, read once: a version's files never change while it runs.

    ``chat.html`` is served at ``/``, other pages at ``/<name>``, and assets by file name.
    """
    pages = {}
    for path in sorted(Path(directory).rglob("*")):
        if path.suffix not in TYPES or not path.is_file():
            continue
        route = "/" + path.relative_to(directory).as_posix()
        if path.suffix == ".html":
            route = "/" if path.stem == "chat" else "/" + path.stem
        pages[route] = (path.read_bytes(), TYPES[path.suffix])
    return pages


class WebServer:
    """Serve ``app`` to browsers signed in through ``access``; ``port`` 0 picks a free one."""

    def __init__(self, app, access, port, host="0.0.0.0", pages=None):
        self.app = app
        self.access = access
        self.pages = load_pages() if pages is None else pages
        self.httpd = Server((host, port), handler(self))
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Server(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer would also look up this computer's own name (socket.getfqdn), which can stall
        # startup for many seconds on macOS. Nothing here uses that name.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        pass  # Pages often close sockets mid-response while reloading.


def handler(web):
    app = web.app
    access = web.access

    class Handler(BaseHTTPRequestHandler):
        server_version = "Veyra"
        sys_version = ""

        def log_message(self, *_args):
            pass

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        # Who is asking -------------------------------------------------------------------

        def allowed_host(self):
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

        def signed_in(self):
            return access.signed_in(self.headers.get("Cookie"))

        def may_enter(self, path):
            if path in OPEN or path.startswith(OPEN_PREFIXES) or self.signed_in():
                return True
            return path == PASSWORD and not access.state()["password_set"]

        def refusal(self, method, path):
            """Why this request may not go further, as (status, error, redirect), or None."""
            if not self.allowed_host():
                return 403, "Open Veyra using this computer's IP address or localhost.", None
            if method == "POST" and self.headers.get_all("Origin", []) != [f"http://{self.headers['Host']}"]:
                return 403, "Send requests from the Veyra page.", None
            if self.may_enter(path):
                return None
            if method == "GET" and not path.startswith("/api/") and "text/html" in self.headers.get("Accept", ""):
                return 303, None, "/sign-in" + (f"?next={path}" if path != "/" and SAFE_NEXT.fullmatch(path) else "")
            return 401, "Sign in to keep using Veyra.", None

        # Answering -----------------------------------------------------------------------

        def respond(self, status, body, content_type="application/json; charset=utf-8", cache="no-store",
                    session=None, location=None):
            if isinstance(body, dict):
                body = json.dumps(body).encode()
            if content_type.startswith("text/html"):
                body = with_update_monitor(body, app.session_id)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", CSP)
            if location:
                self.send_header("Location", location)
            if session is not None:
                # An empty session signs this browser out.
                age = SESSION_SECONDS if session else 0
                self.send_header("Set-Cookie", f"{COOKIE}={session}; Max-Age={age}; Path=/; HttpOnly; SameSite=Strict")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            url = urlsplit(self.path)
            refused = self.refusal("GET", url.path)
            if refused:
                status, error, location = refused
                if location:
                    return self.respond(status, b"", "text/plain; charset=utf-8", location=location)
                return self.respond(status, {"error": error})
            if url.path == "/_health":
                return self.respond(200, {"ready": app.ready, "busy": app.busy})
            if url.path == "/api/version":
                return self.respond(200, {"ready": app.ready, "ui_version": app.session_id})
            if url.path == "/api/access":
                return self.respond(200, {"signed_in": self.signed_in(), **access.state()})
            if url.path == "/api/events":
                # ?after=<entry id>[&chat=<id>][&seen=<version>]: with seen, wait for news first.
                query = parse_qs(url.query)
                try:
                    after, chat, seen = (number(query, name) for name in ("after", "chat", "seen"))
                except ValueError:
                    return self.respond(400, {"error": "Invalid message cursor."})
                return self.respond(*app.events(after or 0, chat, wait=seen is not None, seen=seen))
            if url.path == "/api/chats":
                return self.respond(*app.chats())
            if url.path == "/api/models":
                return self.respond(*app.models())
            if url.path.startswith("/api/images/"):
                status, body, kind = app.picture(url.path.removeprefix("/api/images/"))
                if kind is None:
                    return self.respond(status, body)
                # An image never changes under its id.
                return self.respond(status, body, kind, "private, max-age=31536000, immutable")
            if url.path == "/api/keys":
                return self.respond(200, app.key_settings())
            if url.path not in web.pages:
                return self.respond(404, {"error": "Page not found."})
            body, content_type = web.pages[url.path]
            # Fonts are identical within a version, so browsers may keep them a while.
            cache = "private, max-age=604800" if content_type == "font/woff2" else "no-store"
            self.respond(200, body, content_type, cache)

        def do_POST(self):
            path = urlsplit(self.path).path
            refused = self.refusal("POST", path)
            # Read the body before answering, so the browser hears the answer instead of a reset.
            # A refused request's body is only read up to the size any request may have.
            limit = None if refused is None and path in UNLIMITED else MAX_BODY
            body = self.read_body(drain=refused is None, limit=limit)
            if refused:
                return self.respond(refused[0], {"error": refused[1]})
            accounts = {"/api/sign-in": self.sign_in, "/api/sign-out": self.sign_out, PASSWORD: self.set_password}
            actions = {"/api/messages": app.submit, "/api/cancel": app.cancel, "/api/keys": app.save_key,
                       "/api/sign-in-code": app.sign_in_code, "/api/web-search": app.set_web_search,
                       "/api/auto-approve": app.set_auto_approve,
                       "/api/chats/rename": app.rename_chat, "/api/chats/delete": app.delete_chat,
                       "/api/model": app.set_model}
            if path not in accounts and path not in actions:
                return self.respond(404, {"error": "Page not found."})
            payload = self.json_body(body, limit)
            if payload is REFUSED:
                return
            if path in accounts:
                if not isinstance(payload, dict):
                    return self.refuse(400, "Send a JSON object.")
                try:
                    return accounts[path](payload)
                except AccessError as error:
                    return self.respond(error.status, {"error": str(error)})
            self.respond(*actions[path](payload))

        # Signing in ----------------------------------------------------------------------

        def sign_in(self, payload):
            self.respond(200, {"ok": True}, session=access.sign_in(payload.get("password")))

        def sign_out(self, _payload):
            self.respond(200, {"ok": True}, session="")

        def set_password(self, payload):
            session = access.set_password(payload.get("new_password"), payload.get("current_password"))
            self.respond(200, {"ok": True}, session=session)

        # Request bodies ------------------------------------------------------------------

        def read_body(self, drain=True, limit=MAX_BODY):
            """Up to ``limit`` + 1 bytes of the body (all of it when ``limit`` is None); None without
            a length.

            With ``drain`` the rest is read and dropped; without it, a longer body closes the connection.
            """
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                return None
            try:
                remaining = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.close_connection = True
                return None
            kept = []
            size = 0
            while remaining > 0:
                if not drain and limit is not None and size > limit:
                    self.close_connection = True
                    break
                chunk = self.rfile.read(min(remaining, 1 << 20))
                if not chunk:
                    break
                remaining -= len(chunk)
                if limit is not None:
                    chunk = chunk[:limit + 1 - size]
                kept.append(chunk)
                size += len(chunk)
            return b"".join(kept)

        def json_body(self, body, limit=MAX_BODY):
            """The request's JSON, or REFUSED after answering with the reason."""
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self.refuse(415, "Send JSON.")
            if body is None:
                return self.refuse(400, "Use Content-Length.")
            if not body or (limit is not None and len(body) > limit):
                return self.refuse(413, "Message is too large.")
            try:
                return json.loads(body)
            except (ValueError, UnicodeDecodeError):
                return self.refuse(400, "Invalid message.")

        def refuse(self, status, error):
            self.respond(status, {"error": error})
            return REFUSED

    return Handler


def number(query, name):
    """A whole number in the query, or None when it isn't there. ValueError if it's malformed."""
    if name not in query:
        return None
    value = int(query[name][0])
    if not 0 <= value < 2 ** 63:
        raise ValueError
    return value


def with_update_monitor(html, version):
    """Add the shared update monitor to a page, so it reloads into each new version."""
    tag = (f'<meta name="veyra-ui-version" content="{version}">'
           '<script src="/updates.js" defer></script>').encode()
    head = re.search(rb"<head\b[^>]*>", html, re.I) or re.search(rb"<!doctype\b[^>]*>", html, re.I)
    position = head.end() if head else 0
    return html[:position] + tag + html[position:]
