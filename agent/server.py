"""Veyra's web server: the chat page, its JSON API, and access from other devices.

Requests from this computer (a loopback address with a localhost Host header) need no password.
Other devices on the network sign in with HTTP Basic auth as ``veyra``. Host names are refused,
so a hostile website can't reach Veyra through DNS rebinding, and POSTs must come from the page's
own origin.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
from pathlib import Path
import re
import threading
from urllib.parse import parse_qs, urlsplit

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".woff2": "font/woff2"}
CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
MAX_BODY = 100000
SIGN_IN_PROMPT = "Sign in with username veyra and your Veyra network password."
REFUSED = object()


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
    def __init__(self, app, port=3000, host="0.0.0.0", pages=None):
        self.app = app
        self.pages = load_pages() if pages is None else pages
        self.httpd = Server((host, port), handler(self))
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # Pages often close sockets mid-response while reloading.


def handler(web):
    app = web.app

    class Handler(BaseHTTPRequestHandler):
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
            if separator and not (public_port.isascii() and public_port.isdigit() and 0 < int(public_port) <= 65535):
                return False
            try:
                address = ipaddress.IPv4Address(address)
            except ValueError:
                return False
            return address.is_global and not address.is_multicast

        def local(self):
            port = self.server.server_port
            return (ipaddress.ip_address(self.client_address[0]).is_loopback
                    and self.headers.get("Host") in (f"localhost:{port}", f"127.0.0.1:{port}"))

        def admitted(self):
            if not self.allowed_host():
                self.respond(403, {"error": "Open Veyra using this computer's IP address or localhost."})
                return False
            if not (self.local() or app.authorized(self.headers.get("Authorization"))):
                self.respond(401, {"error": SIGN_IN_PROMPT})
                return False
            return True

        # Answering -----------------------------------------------------------------------

        def respond(self, status, body, content_type="application/json; charset=utf-8", cache="no-store"):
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
            if status == 401:
                self.send_header("WWW-Authenticate", 'Basic realm="Veyra", charset="UTF-8"')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if not self.admitted():
                return
            url = urlsplit(self.path)
            if url.path == "/_health":
                return self.respond(200, {"ready": app.ready, "busy": app.busy})
            if url.path == "/api/version":
                return self.respond(200, {"ready": app.ready, "ui_version": app.session_id})
            if url.path == "/api/events":
                try:
                    after = int(parse_qs(url.query).get("after", ["0"])[0])
                    if not 0 <= after < 2 ** 63:
                        raise ValueError
                except ValueError:
                    return self.respond(400, {"error": "Invalid message cursor."})
                return self.respond(200, app.events(after, self.local()))
            if url.path == "/api/keys":
                return self.respond(200, app.key_settings(self.local()))
            if url.path not in web.pages:
                return self.respond(404, {"error": "Page not found."})
            body, content_type = web.pages[url.path]
            # Fonts are identical within a version, so browsers may keep them a while.
            cache = "private, max-age=604800" if content_type == "font/woff2" else "no-store"
            self.respond(200, body, content_type, cache)

        def do_POST(self):
            if not self.allowed_host() or self.headers.get("Origin") != "http://" + self.headers.get("Host", ""):
                return self.respond(403, {"error": "Send messages from the Veyra page."})
            if not self.admitted():
                return
            actions = {"/api/messages": app.submit, "/api/cancel": app.cancel, "/api/keys": app.save_key,
                       "/api/password": app.change_password, "/api/sign-in-code": app.sign_in_code,
                       "/api/web-search": app.set_web_search}
            if self.path not in actions:
                return self.respond(404, {"error": "Page not found."})
            if self.path == "/api/keys" and not self.local():
                return self.respond(403, {"error": "Open http://localhost:3000 on the computer running Veyra "
                                                   "to save API keys securely."})
            payload = self.json_body()
            if payload is not REFUSED:
                self.respond(*actions[self.path](payload))

        def json_body(self):
            """The request's JSON, or REFUSED after answering with the reason."""
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self.refuse(415, "Send JSON.")
            if self.headers.get("Transfer-Encoding"):
                return self.refuse(400, "Use Content-Length.")
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= MAX_BODY:
                    return self.refuse(413, "Message is too large.")
                return json.loads(self.rfile.read(length))
            except (ValueError, UnicodeDecodeError):
                return self.refuse(400, "Invalid message.")

        def refuse(self, status, error):
            self.respond(status, {"error": error})
            return REFUSED

    return Handler


def with_update_monitor(html, version):
    """Add the shared update monitor to a page, so it reloads into each new version."""
    tag = (f'<meta name="veyra-ui-version" content="{version}">'
           '<script src="/updates.js" defer></script>').encode()
    head = re.search(rb"<head\b[^>]*>", html, re.I) or re.search(rb"<!doctype\b[^>]*>", html, re.I)
    position = head.end() if head else 0
    return html[:position] + tag + html[position:]
