"""The recovery server's HTTP rules: loopback Host, same-origin POSTs, strict bodies."""

import http.client
import json
import re
import unittest

from support import SUPERVISOR, make_repository, write

from journal import Journal
from recovery import Recovery
from recovery_server import RecoveryServer
from repository import Repository

CSP = ("default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")
STATUS = {"ready": True, "busy": False, "error": None, "revision": "a" * 40, "active_revision": "a" * 40,
          "last_working": None, "changes": [], "diagnostics": ["started"]}


class RecoveryServerTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repository(self)
        state = self.root / "state" / "supervisor"
        self.recovery = Recovery(Repository(self.root), state, Journal(state / "supervisor.log"))
        self.server = RecoveryServer(self.recovery, lambda: STATUS)
        self.port = self.server.start(0)
        self.addCleanup(self.server.close)
        self.local = f"127.0.0.1:{self.port}"

    def send(self, method, path, headers=(), body=b""):
        """Send exactly the given headers; return (status, headers, body)."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
            for name, value in headers:
                connection.putheader(name, value)
            connection.endheaders(body or None)
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def get(self, path, host=None):
        return self.send("GET", path, [("Host", host or self.local)])

    def post(self, path, payload, origin=None, host=None, extra=()):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        host = host or self.local
        headers = [("Host", host), ("Origin", origin or f"http://{host}"),
                   ("Content-Type", "application/json"), ("Content-Length", str(len(body))), *extra]
        return self.send("POST", path, headers, body)

    def test_listens_on_loopback_only(self):
        self.assertEqual(self.server.httpd.server_address[0], "127.0.0.1")

    def test_page_and_assets_carry_security_headers(self):
        for path, kind in (("/", "text/html"), ("/recovery", "text/html"),
                           ("/recovery.css", "text/css"), ("/recovery.js", "text/javascript")):
            with self.subTest(path=path):
                status, headers, _body = self.get(path)
                self.assertEqual(status, 200)
                self.assertTrue(headers["Content-Type"].startswith(kind))
                self.assertEqual(headers["Content-Security-Policy"], CSP)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
        status, headers, _body = self.get("/api/messages")
        self.assertEqual(status, 404)
        self.assertEqual(headers["Content-Security-Policy"], CSP)

    def test_status_is_served_as_json(self):
        status, headers, body = self.get("/api/recovery")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(json.loads(body), STATUS)

    def test_host_must_name_loopback_and_this_port(self):
        self.assertEqual(self.get("/api/recovery", host=f"localhost:{self.port}")[0], 200)
        for host in ("evil.test", f"evil.test:{self.port}", "localhost", "127.0.0.1",
                     f"localhost:{self.port + 1}", f"[::1]:{self.port}"):
            with self.subTest(host=host):
                self.assertEqual(self.get("/", host=host)[0], 403)
        self.assertEqual(self.send("GET", "/")[0], 403)
        self.assertEqual(self.send("GET", "/", [("Host", self.local), ("Host", self.local)])[0], 403)

    def test_post_needs_its_own_origin(self):
        retry = {"action": "retry"}
        for origin in ("http://evil.test", f"http://localhost:{self.port}", f"https://{self.local}", "null"):
            with self.subTest(origin=origin):
                self.assertEqual(self.post("/api/recovery/action", retry, origin=origin)[0], 403)
        body = json.dumps(retry).encode()
        no_origin = [("Host", self.local), ("Content-Type", "application/json"), ("Content-Length", str(len(body)))]
        self.assertEqual(self.send("POST", "/api/recovery/action", no_origin, body)[0], 403)
        self.assertEqual(self.post("/api/recovery/action", retry, host="evil.test")[0], 403)
        self.assertIsNone(self.recovery.take_request())

    def test_same_origin_retry_is_accepted_from_either_loopback_name(self):
        for host in (self.local, f"localhost:{self.port}"):
            with self.subTest(host=host):
                status, _headers, body = self.post("/api/recovery/action", {"action": "retry"}, host=host)
                self.assertEqual((status, json.loads(body)), (202, {"ok": True}))
                self.assertEqual(self.recovery.take_request(), {"action": "retry"})
                self.recovery.finish()

    def test_request_bodies_must_be_small_plain_json_objects(self):
        path = "/api/recovery/action"
        retry = json.dumps({"action": "retry"}).encode()
        base = [("Host", self.local), ("Origin", f"http://{self.local}")]
        cases = [
            (400, base + [("Content-Type", "application/json"), ("Transfer-Encoding", "chunked")], b""),
            (415, base + [("Content-Type", "text/plain"), ("Content-Length", str(len(retry)))], retry),
            (413, base + [("Content-Type", "application/json"), ("Content-Length", "100001")], b""),
            (400, base + [("Content-Type", "application/json"), ("Content-Length", "0")], b""),
            (400, base + [("Content-Type", "application/json")], b""),
        ]
        for expected, headers, body in cases:
            with self.subTest(expected=expected, headers=headers[2:]):
                self.assertEqual(self.send("POST", path, headers, body)[0], expected)
        self.assertEqual(self.post(path, b"{not json")[0], 400)
        self.assertEqual(self.post(path, ["retry"])[0], 400)
        self.assertEqual(self.post(path, {"action": "reset"})[0], 409)
        self.assertEqual(self.post("/api/recovery/other", {"action": "retry"})[0], 404)
        self.assertIsNone(self.recovery.take_request())

    def test_preview_and_confirmed_discard_through_http(self):
        write(self.root, "agent/draft.py", "draft\n")
        status, _headers, body = self.post("/api/recovery/preview", {"action": "discard"})
        preview = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(preview["changes"], [{"path": "agent/draft.py", "status": "??"}])
        confirmation = {"action": "discard", "token": preview["token"], "confirmed": True}
        self.assertEqual(self.post("/api/recovery/action", confirmation)[0], 202)
        self.assertEqual(self.recovery.take_request()["action"], "discard")
        self.recovery.finish()
        status, _headers, body = self.post("/api/recovery/action", confirmation)
        self.assertEqual(status, 409)
        self.assertIn("fresh preview", json.loads(body)["error"])


class RecoveryPageTests(unittest.TestCase):
    """The page must work under its own CSP and follow agent/DESIGN.md's wording rules."""

    def setUp(self):
        page = SUPERVISOR / "page"
        self.html = (page / "recovery.html").read_text()
        self.texts = {name: (page / name).read_text() for name in ("recovery.html", "recovery.css", "recovery.js")}

    def test_loads_nothing_from_elsewhere_and_has_no_inline_code(self):
        for name, text in self.texts.items():
            with self.subTest(name=name):
                urls = set(re.findall(r"https?://[^\s'\")]+", text)) - {"http://www.w3.org/2000/svg"}
                self.assertEqual(urls, set())
                self.assertNotIn("@import", text)
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)", self.html), [])
        self.assertNotIn("<style", self.html)
        self.assertIsNone(re.search(r"\sstyle=|\son[a-z]+=", self.html))

    def test_follows_the_design_wording_rules(self):
        self.assertIn("<title>Veyra recovery</title>", self.html)
        for name, text in self.texts.items():
            with self.subTest(name=name):
                for forbidden in ("·", "→", "text-transform:uppercase", "text-transform: uppercase"):
                    self.assertNotIn(forbidden, text)
        self.assertIn("prefers-reduced-motion", self.texts["recovery.css"])
        self.assertIn(":focus-visible", self.texts["recovery.css"])


if __name__ == "__main__":
    unittest.main()
