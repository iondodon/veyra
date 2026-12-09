"""The recovery server: host and origin rules, its own sign-in, and the recovery actions.

It is the supervisor's only address. It never passes anything on to the agent.
"""

import http.client
import json
import re
import time
import unittest
from unittest import mock

from support import SUPERVISOR, make_repository, write

from access import Access
from journal import Journal
from recovery import Recovery
from recovery_server import RecoveryServer, _Handler, _HTTPServer
from repository import Repository

CSP = ("default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")
STATUS = {"running": True, "ready": False, "busy": False, "error": None, "revision": "a" * 40,
          "active_revision": "a" * 40, "last_working": None, "changes": [], "diagnostics": ["started"]}
REMOTE = "93.184.216.34:8398"  # Another device reaching this computer through its public address.
PAGE_ACCEPT = ("Accept", "text/html,application/xhtml+xml,*/*;q=0.8")


class RecoveryServerTest(unittest.TestCase):
    def setUp(self):
        self.root = make_repository(self)
        state = self.root / "state" / "supervisor"
        journal = Journal(state / "supervisor.log")
        self.recovery = Recovery(Repository(self.root), state, journal)
        self.access = Access(state / "access.json", iterations=1000, journal=journal)
        self.server = RecoveryServer(self.recovery, lambda: STATUS, self.access)
        self.port = self.server.start(0, host="127.0.0.1")
        self.addCleanup(self.server.close)
        self.host = f"127.0.0.1:{self.port}"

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

    def get(self, path, host=None, extra=()):
        return self.send("GET", path, [("Host", host or self.host), *extra])

    def post(self, path, payload, origin=None, host=None, extra=()):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        host = host or self.host
        headers = [("Host", host), ("Origin", origin or f"http://{host}"),
                   ("Content-Type", "application/json"), ("Content-Length", str(len(body))), *extra]
        return self.send("POST", path, headers, body)

    def json(self, response):
        return json.loads(response[2])

    def cookie_from(self, headers):
        cookie = headers["Set-Cookie"]
        self.assertTrue(cookie.startswith("veyra_recovery="), "Not the agent's cookie name.")
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn(f"Max-Age={30 * 24 * 3600}", cookie)
        return ("Cookie", cookie.split(";")[0])

    def set_password(self, password="correct horse", host=None):
        """Set the first password, as the first visitor does; returns that browser's session."""
        status, headers, _ = self.post("/api/password", {"new_password": password}, host=host)
        self.assertEqual(status, 200)
        return self.cookie_from(headers)

    def sign_in(self, password="correct horse", host=None):
        status, headers, _ = self.post("/api/sign-in", {"password": password}, host=host)
        self.assertEqual(status, 200)
        return self.cookie_from(headers)


class Pages(RecoveryServerTest):
    def test_own_pages_and_assets_carry_security_headers(self):
        cookie = self.set_password()
        for path, kind in (("/", "text/html"), ("/sign-in", "text/html"), ("/style.css", "text/css"),
                           ("/recovery.js", "text/javascript"), ("/sign-in.js", "text/javascript")):
            with self.subTest(path=path):
                status, headers, body = self.get(path, extra=[cookie])
                self.assertEqual(status, 200)
                self.assertTrue(headers["Content-Type"].startswith(kind))
                self.assertEqual(headers["Content-Security-Policy"], CSP)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertTrue(body)

    def test_recovery_status_is_the_lifecycles_view_only(self):
        cookie = self.set_password()
        state = self.json(self.get("/api/recovery", extra=[cookie]))
        self.assertEqual(state, STATUS)

    def test_nothing_else_is_served_or_passed_on(self):
        cookie = self.set_password()
        for path in ("/api/events?after=0", "/chat.js", "/recovery", "/supervisor/api/recovery", "/_health"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, extra=[cookie])[0], 404)
        self.assertEqual(self.post("/api/messages", {"text": "hi"}, extra=[cookie])[0], 404)
        self.assertEqual(self.post("/api/unlock", {}, extra=[cookie])[0], 404)
        for method in ("HEAD", "PUT", "DELETE"):
            self.assertEqual(self.send(method, "/", [("Host", self.host), cookie])[0], 501)


class Rules(RecoveryServerTest):
    def test_host_names_and_other_private_addresses_are_refused(self):
        cookie = self.set_password()
        for host in ("evil.example:8398", f"evil.example:{self.port}", "10.0.0.5:8398", "localhost",
                     f"127.0.0.1:{self.port + 1}"):
            with self.subTest(host=host):
                self.assertEqual(self.get("/", host=host, extra=[cookie])[0], 403)
        self.assertEqual(self.send("GET", "/", [cookie])[0], 403)
        self.assertEqual(self.send("GET", "/", [("Host", self.host), ("Host", self.host), cookie])[0], 403)
        self.assertEqual(self.get("/", host=f"localhost:{self.port}", extra=[cookie])[0], 200)

    def test_posts_need_their_own_origin(self):
        cookie = self.set_password()
        for origin in ("http://evil.example", f"https://{self.host}", "null", "http://127.0.0.1:8397"):  # Another port on the same host is another origin.
            with self.subTest(origin=origin):
                self.assertEqual(self.post("/api/recovery/action", {"action": "retry"}, origin=origin,
                                           extra=[cookie])[0], 403)
                self.assertEqual(self.post("/api/sign-in", {"password": "correct horse"}, origin=origin)[0], 403)
        body = json.dumps({"action": "retry"}).encode()
        missing = self.send("POST", "/api/recovery/action",
                            [("Host", self.host), ("Content-Type", "application/json"), ("Content-Length", str(len(body))),
                             cookie], body)
        self.assertEqual(missing[0], 403)
        self.assertIsNone(self.recovery.take_request())

    def test_request_bodies_must_be_small_plain_json_objects(self):
        cookie = self.set_password()
        path = "/api/recovery/action"
        retry = json.dumps({"action": "retry"}).encode()
        base = [("Host", self.host), ("Origin", f"http://{self.host}"), cookie]
        cases = [
            (400, base + [("Content-Type", "application/json"), ("Transfer-Encoding", "chunked")], b""),
            (415, base + [("Content-Type", "text/plain"), ("Content-Length", str(len(retry)))], retry),
            (413, base + [("Content-Type", "application/json"), ("Content-Length", "100001")], b""),
            (400, base + [("Content-Type", "application/json"), ("Content-Length", "0")], b""),
            (400, base + [("Content-Type", "application/json")], b""),
        ]
        for expected, headers, body in cases:
            with self.subTest(expected=expected, headers=headers[3:]):
                self.assertEqual(self.send("POST", path, headers, body)[0], expected)
        self.assertEqual(self.post(path, b"{not json", extra=[cookie])[0], 400)
        self.assertEqual(self.post(path, b"\xff", extra=[cookie])[0], 400)
        self.assertEqual(self.post(path, ["retry"], extra=[cookie])[0], 400)
        self.assertEqual(self.post(path, {"action": "reset"}, extra=[cookie])[0], 409)
        self.assertEqual(self.post("/api/recovery/other", {"action": "retry"}, extra=[cookie])[0], 404)
        self.assertIsNone(self.recovery.take_request())


class SignIn(RecoveryServerTest):
    def test_every_browser_signs_in_first_this_computer_included(self):
        for host in (self.host, f"localhost:{self.port}", REMOTE):
            with self.subTest(host=host):
                status, headers, _ = self.get("/", host=host, extra=[PAGE_ACCEPT])
                self.assertEqual((status, headers["Location"]), (303, "/sign-in"))
                for path in ("/api/recovery", "/recovery.js"):
                    self.assertEqual(self.get(path, host=host)[0], 401)
                self.assertEqual(self.post("/api/recovery/action", {"action": "retry"}, host=host)[0], 401)
                for path in ("/sign-in", "/style.css", "/sign-in.js"):
                    self.assertEqual(self.get(path, host=host)[0], 200)
                self.assertEqual(self.json(self.get("/api/access", host=host)),
                                 {"signed_in": False, "password_set": False, "locked_until": None})

    def test_there_is_no_default_password(self):
        for password in ("veyra", "", "password"):
            status, headers, body = self.post("/api/sign-in", {"password": password})
            self.assertEqual(status, 409)
            self.assertIsNone(headers["Set-Cookie"])
        self.assertIn("no password yet", json.loads(body)["error"])

    def test_signing_in_and_out(self):
        self.set_password(host=REMOTE)
        self.assertEqual(self.get("/api/recovery")[0], 401, "Setting it elsewhere signs nobody else in.")
        self.assertEqual(self.post("/api/sign-in", {"password": "wrong one"})[0], 403)
        cookie = self.sign_in()
        self.assertEqual(self.get("/", extra=[cookie])[0], 200)
        access = self.json(self.get("/api/access", extra=[cookie]))
        self.assertEqual(access, {"signed_in": True, "password_set": True, "locked_until": None})

        status, headers, _ = self.post("/api/sign-out", {}, extra=[cookie])
        self.assertEqual(status, 200)
        self.assertIn("veyra_recovery=;", headers["Set-Cookie"])
        self.assertIn("Max-Age=0", headers["Set-Cookie"])

    def test_a_forged_or_foreign_cookie_is_not_a_session(self):
        self.set_password()
        agent_style = "veyra_session=" + self.sign_in()[1].split("=", 1)[1]
        for cookie in ("veyra_recovery=9999999999.abc.def", "veyra_recovery=", "other=1", "veyra_recovery=x.y",
                       agent_style):
            with self.subTest(cookie=cookie):
                self.assertEqual(self.get("/api/recovery", extra=[("Cookie", cookie)])[0], 401)


class Password(RecoveryServerTest):
    def change(self, new, current=None, host=None, extra=()):
        payload = {"new_password": new}
        if current is not None:
            payload["current_password"] = current
        return self.post("/api/password", payload, host=host, extra=extra)

    def test_the_first_visitor_sets_it_and_is_signed_in(self):
        self.assertEqual(self.change("short", host=REMOTE)[0], 400)
        cookie = self.set_password(host=REMOTE)
        self.assertEqual(self.get("/api/recovery", extra=[cookie])[0], 200)
        self.assertIn("recovery password was set", "\n".join(self.recovery.journal.recent(10)))
        # Once it exists, setting it is closed to anyone who isn't signed in.
        self.assertEqual(self.change("mine now")[0], 401)
        self.assertEqual(self.change("mine now", host=REMOTE)[0], 401)
        self.sign_in()

    def test_changing_it_needs_the_current_one_and_signs_out_every_other_browser(self):
        first = self.set_password()
        other = self.sign_in(host=REMOTE)
        self.assertEqual(self.change("brand new pass", "wrong", extra=[first])[0], 403)
        self.assertEqual(self.change("brand new pass", extra=[first])[0], 403)
        self.assertEqual(self.change("correct horse", "correct horse", extra=[first])[0], 400)
        status, headers, _ = self.change("brand new pass", "correct horse", extra=[first])
        self.assertEqual(status, 200)
        fresh = self.cookie_from(headers)
        for old in (first, other):
            self.assertEqual(self.get("/api/recovery", extra=[old])[0], 401, "Every old session ends.")
        self.assertEqual(self.get("/api/recovery", extra=[fresh])[0], 200)
        self.sign_in("brand new pass", host=REMOTE)


class SoftLock(RecoveryServerTest):
    def wrong(self):
        return self.post("/api/sign-in", {"password": "not it"}, host=REMOTE)

    def test_five_wrong_passwords_lock_sign_in_until_the_lock_ends(self):
        self.set_password()
        for attempt in range(4):
            status, _, body = self.wrong()
            self.assertEqual(status, 403)
        self.assertIn("After 1 more wrong try, sign-in locks for 5 minutes.", json.loads(body)["error"])
        status, _, body = self.wrong()
        self.assertEqual(status, 429)
        self.assertIn("locked for 5 more minutes", json.loads(body)["error"])
        right = self.post("/api/sign-in", {"password": "correct horse"})
        self.assertEqual(right[0], 429, "Every browser waits out the lock, even with the right password.")
        self.assertTrue(self.json(self.get("/api/access"))["locked_until"])
        self.assertIn("Sign-in locked for 5 minutes", "\n".join(self.recovery.journal.recent(10)))

        later = time.time() + 301
        self.access.clock = lambda: later
        cookie = self.sign_in()
        self.assertIsNone(self.json(self.get("/api/access", extra=[cookie]))["locked_until"])


class RecoveryActions(RecoveryServerTest):
    def setUp(self):
        super().setUp()
        self.cookie = self.set_password()

    def ask(self, path, payload):
        return self.post(path, payload, host=REMOTE, extra=[self.cookie])

    def test_retry(self):
        self.assertEqual(self.ask("/api/recovery/action", {"action": "retry"})[0], 202)
        self.recovery.finish()

    def test_preview_and_confirmed_discard_need_no_password_again(self):
        write(self.root, "agent/draft.py", "draft\n")
        status, _headers, body = self.ask("/api/recovery/preview", {"action": "discard"})
        preview = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(preview["changes"], [{"path": "agent/draft.py", "status": "??"}])
        confirmation = {"action": "discard", "token": preview["token"], "confirmed": True}
        self.assertEqual(self.ask("/api/recovery/action", confirmation)[0], 202)
        self.assertEqual(self.recovery.take_request()["action"], "discard")
        self.recovery.finish()
        status, _headers, body = self.ask("/api/recovery/action", confirmation)
        self.assertEqual(status, 409)
        self.assertIn("fresh preview", json.loads(body)["error"])


class PageRules(unittest.TestCase):
    """The pages must work under their own CSP and follow agent/DESIGN.md's wording rules."""

    NAMES = ("recovery.html", "sign-in.html", "style.css", "recovery.js", "sign-in.js")

    def setUp(self):
        page = SUPERVISOR / "page"
        self.texts = {name: (page / name).read_text() for name in self.NAMES}

    def test_load_nothing_from_elsewhere_and_have_no_inline_code(self):
        for name, text in self.texts.items():
            with self.subTest(name=name):
                urls = set(re.findall(r"https?://[^\s'\")]+", text)) - {"http://www.w3.org/2000/svg"}
                self.assertEqual(urls, set())
                self.assertNotIn("@import", text)
        for name in ("recovery.html", "sign-in.html"):
            html = self.texts[name]
            self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)", html), [])
            self.assertNotIn("<style", html)
            self.assertIsNone(re.search(r"\sstyle=|\son[a-z]+=", html))

    def test_follow_the_design_wording_rules(self):
        self.assertIn("<title>Veyra recovery</title>", self.texts["recovery.html"])
        self.assertIn("<title>Sign in to Veyra recovery</title>", self.texts["sign-in.html"])
        for name, text in self.texts.items():
            with self.subTest(name=name):
                for forbidden in ("·", "→", "text-transform:uppercase", "text-transform: uppercase"):
                    self.assertNotIn(forbidden, text)
        self.assertIn("prefers-reduced-motion", self.texts["style.css"])
        self.assertIn(":focus-visible", self.texts["style.css"])

    def test_the_sign_in_page_only_returns_to_paths_on_this_site(self):
        self.assertIn(r"/^\/(?!\/)[A-Za-z0-9/_.\-]*$/", self.texts["sign-in.js"])

    def test_the_sign_in_page_can_set_the_first_password(self):
        html = self.texts["sign-in.html"]
        for part in ('id="setup"', 'id="new-password"', 'id="confirm-password"', 'autocomplete="new-password"'):
            self.assertIn(part, html)
        self.assertNotIn("this computer", self.texts["sign-in.js"].lower())

    def test_the_recovery_page_can_sign_out(self):
        self.assertRegex(self.texts["recovery.html"], r'<button id="sign-out"[^>]*type="button"[^>]*>Sign out</button>')
        self.assertIn('call("/api/sign-out", {})', self.texts["recovery.js"])
        self.assertIn('window.location.assign("/sign-in")', self.texts["recovery.js"])

    def test_the_pages_never_link_to_the_agent(self):
        for name in ("recovery.html", "sign-in.html"):
            for target in re.findall(r'(?:href|src)="([^"]+)"', self.texts[name]):
                self.assertTrue(target.startswith(("/", "data:")) and not target.startswith("//"), (name, target))
        script = self.texts["recovery.js"]
        for clue in ("agent_port", "open-veyra", "location.hostname", "location.port"):
            self.assertNotIn(clue, script)
        self.assertNotIn("location.reload", script, "It no longer stands in for the agent's pages.")
        for path in re.findall(r'call\("([^"]+)"', script):
            self.assertTrue(path.startswith("/api/"), path)



class StartingTests(unittest.TestCase):
    def test_serving_on_every_address_never_looks_up_this_computers_name(self):
        """The lookup ThreadingHTTPServer does can stall startup for many seconds on macOS."""
        with mock.patch("socket.getfqdn", side_effect=AssertionError("looked up this computer's name")):
            server = _HTTPServer(("0.0.0.0", 0), _Handler)
        self.addCleanup(server.server_close)
        self.assertGreater(server.server_port, 0)


if __name__ == "__main__":
    unittest.main()
