"""Veyra's web server: the chat page and its JSON API, on a Unix socket.

The agent never listens on the network. The supervisor's front door is Veyra's address: it signs
other devices in, checks hosts and origins, and passes each request here over the socket named by
``VEYRA_SOCKET``, which only the owner's programs can open. It says who is asking in the
``X-Veyra-Client`` header: ``local`` for the computer running Veyra, ``remote`` for a signed-in
device. Browsers can't reach the socket, so they can't set that header themselves.
"""

from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import re
import socketserver
import threading
from urllib.parse import parse_qs, urlsplit

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8", ".svg": "image/svg+xml", ".woff2": "font/woff2"}
CSP = "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
MAX_BODY = 100000
CLIENT_HEADER = "X-Veyra-Client"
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
    def __init__(self, app, socket_path, pages=None):
        self.app = app
        self.pages = load_pages() if pages is None else pages
        self.path = Path(socket_path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.path.unlink()  # Left behind by a version that didn't stop cleanly.
        except FileNotFoundError:
            pass
        self.httpd = Server(str(self.path), handler(self))
        self.path.chmod(0o600)
        self.inode = self.path.stat().st_ino
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        try:
            if self.path.stat().st_ino == self.inode:
                self.path.unlink()
        except FileNotFoundError:
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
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

        def local(self):
            """The computer running Veyra, as the front door says; anyone else signed in elsewhere."""
            return self.headers.get(CLIENT_HEADER) == "local"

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
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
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
            # Read the whole body before answering: the front door may still be sending it, and an
            # early answer would close the socket under it.
            body = self.read_body()
            actions = {"/api/messages": app.submit, "/api/cancel": app.cancel, "/api/keys": app.save_key,
                       "/api/sign-in-code": app.sign_in_code, "/api/web-search": app.set_web_search}
            if self.path not in actions:
                return self.respond(404, {"error": "Page not found."})
            if self.path == "/api/keys" and not self.local():
                return self.respond(403, {"error": "Open http://localhost:3000 on the computer running Veyra "
                                                   "to save API keys securely."})
            payload = self.json_body(body)
            if payload is not REFUSED:
                self.respond(*actions[self.path](payload))

        def read_body(self):
            """Up to MAX_BODY + 1 bytes of the body, reading and dropping the rest; None without a length."""
            if self.headers.get("Transfer-Encoding"):
                return None
            try:
                remaining = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                return None
            kept = b""
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
                kept += chunk[:MAX_BODY + 1 - len(kept)]
            return kept

        def json_body(self, body):
            """The request's JSON, or REFUSED after answering with the reason."""
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self.refuse(415, "Send JSON.")
            if body is None:
                return self.refuse(400, "Use Content-Length.")
            if not 0 < len(body) <= MAX_BODY:
                return self.refuse(413, "Message is too large.")
            try:
                return json.loads(body)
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
