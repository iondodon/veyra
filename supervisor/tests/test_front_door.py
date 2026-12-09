"""The front door: host and origin rules, sign-in, recovery, and passing requests to the agent."""

import http.client
import json
from pathlib import Path
import re
import tempfile
import unittest

from support import SUPERVISOR, FakeAgent, make_repository, write

from access import Access
from front_door import FrontDoor
from journal import Journal
from recovery import Recovery
from repository import Repository

CSP = ("default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")
STATUS = {"ready": True, "busy": False, "error": None, "revision": "a" * 40, "active_revision": "a" * 40,
          "last_working": None, "changes": [], "diagnostics": ["started"]}
REMOTE = "93.184.216.34:3000"  # Another device reaching this computer through its public address.
PAGE_ACCEPT = ("Accept", "text/html,application/xhtml+xml,*/*;q=0.8")


class FrontDoorTest(unittest.TestCase):
    def setUp(self):
        self.root = make_repository(self)
        state = self.root / "state" / "supervisor"
        journal = Journal(state / "supervisor.log")
        self.recovery = Recovery(Repository(self.root), state, journal)
        self.access = Access(state / "access.json", iterations=1000, journal=journal)
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.socket = Path(scratch.name) / "veyra.sock"
        self.agent = None
        self.door = FrontDoor(self.recovery, lambda: STATUS, self.access, self.socket)
        self.port = self.door.start(0, host="127.0.0.1")
        self.addCleanup(self.door.close)
        self.local = f"127.0.0.1:{self.port}"

    def start_agent(self, **options):
        self.agent = FakeAgent(self.socket, **options)
        self.addCleanup(self.agent.close)
        return self.agent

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
        return self.send("GET", path, [("Host", host or self.local), *extra])

    def post(self, path, payload, origin=None, host=None, extra=()):
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        host = host or self.local
        headers = [("Host", host), ("Origin", origin or f"http://{host}"),
                   ("Content-Type", "application/json"), ("Content-Length", str(len(body))), *extra]
        return self.send("POST", path, headers, body)

    def json(self, response):
        return json.loads(response[2])

    def set_password(self, password="correct horse"):
        self.assertEqual(self.post("/supervisor/api/password", {"new_password": password})[0], 200)

    def sign_in(self, password="correct horse"):
        status, headers, _ = self.post("/supervisor/api/sign-in", {"password": password}, host=REMOTE)
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        return ("Cookie", cookie.split(";")[0])


class Pages(FrontDoorTest):
    def test_own_pages_and_assets_carry_security_headers(self):
        for path, kind in (("/recovery", "text/html"), ("/sign-in", "text/html"),
                           ("/supervisor/style.css", "text/css"), ("/supervisor/recovery.js", "text/javascript"),
                           ("/supervisor/sign-in.js", "text/javascript")):
            with self.subTest(path=path):
                status, headers, body = self.get(path)
                self.assertEqual(status, 200)
                self.assertTrue(headers["Content-Type"].startswith(kind))
                self.assertEqual(headers["Content-Security-Policy"], CSP)
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(headers["Cache-Control"], "no-store")
                self.assertTrue(body)

    def test_recovery_status_says_who_asks_and_whether_the_agent_answers(self):
        state = self.json(self.get("/supervisor/api/recovery"))
        self.assertEqual(state["revision"], "a" * 40)
        self.assertEqual((state["local"], state["answering"]), (True, False))
        self.start_agent()
        self.assertTrue(self.json(self.get("/supervisor/api/recovery"))["answering"])

    def test_unknown_supervisor_paths_are_not_passed_on(self):
        agent = self.start_agent()
        self.assertEqual(self.get("/supervisor/nothing")[0], 404)
        self.assertEqual(agent.received, [])


class Rules(FrontDoorTest):
    def test_host_names_and_other_private_addresses_are_refused(self):
        self.start_agent()
        for host in ("evil.example:3000", f"evil.example:{self.port}", "10.0.0.5:3000", "localhost",
                     f"127.0.0.1:{self.port + 1}"):
            with self.subTest(host=host):
                self.assertEqual(self.get("/", host=host)[0], 403)
        self.assertEqual(self.send("GET", "/", [])[0], 403)
        self.assertEqual(self.send("GET", "/", [("Host", self.local), ("Host", self.local)])[0], 403)
        self.assertEqual(self.get("/", host=f"localhost:{self.port}")[0], 201)

    def test_posts_need_their_own_origin(self):
        agent = self.start_agent()
        for origin in ("http://evil.example", f"https://{self.local}", "null"):
            with self.subTest(origin=origin):
                self.assertEqual(self.post("/api/messages", {"text": "hi"}, origin=origin)[0], 403)
                self.assertEqual(self.post("/supervisor/api/recovery/action", {"action": "retry"}, origin=origin)[0], 403)
        body = json.dumps({"action": "retry"}).encode()
        missing = self.send("POST", "/supervisor/api/recovery/action",
                            [("Host", self.local), ("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
                            body)
        self.assertEqual(missing[0], 403)
        self.assertEqual(agent.received, [])

    def test_own_request_bodies_must_be_small_plain_json_objects(self):
        path = "/supervisor/api/recovery/action"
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
        self.assertEqual(self.post(path, b"\xff")[0], 400)
        self.assertEqual(self.post(path, ["retry"])[0], 400)
        self.assertEqual(self.post(path, {"action": "reset"})[0], 409)
        self.assertEqual(self.post("/supervisor/api/recovery/other", {"action": "retry"})[0], 404)
        self.assertIsNone(self.recovery.take_request())


class Forwarding(FrontDoorTest):
    def test_this_computer_reaches_the_agent_without_signing_in(self):
        agent = self.start_agent()
        status, headers, body = self.get("/api/events?after=3", extra=[
            ("X-Veyra-Client", "local"), ("Cookie", "veyra_session=stolen"), ("Authorization", "Basic eA=="),
            ("Accept", "application/json")])
        self.assertEqual(status, 201)
        self.assertEqual(headers["X-Agent"], "yes")
        seen = json.loads(body)
        self.assertEqual((seen["method"], seen["path"]), ("GET", "/api/events?after=3"))
        self.assertEqual(seen["headers"]["X-Veyra-Client"], "local")
        self.assertEqual(seen["headers"]["Host"], "veyra")
        self.assertEqual(seen["headers"]["Accept"], "application/json")
        for private in ("Cookie", "Authorization", "Origin"):
            self.assertNotIn(private, seen["headers"])

    def test_posts_pass_their_body_and_the_browser_cannot_claim_to_be_local(self):
        agent = self.start_agent()
        cookie = self.sign_in_remote()
        status, _, body = self.post("/api/messages", {"text": "hello"}, host=REMOTE,
                                    extra=[cookie, ("X-Veyra-Client", "local")])
        self.assertEqual(status, 201)
        seen = json.loads(body)
        self.assertEqual(seen["headers"]["X-Veyra-Client"], "remote")
        self.assertEqual(json.loads(seen["body"]), {"text": "hello"})
        self.assertEqual(seen["headers"]["Content-Length"], str(len(json.dumps({"text": "hello"}))))
        self.assertEqual(len(agent.received), 1)

    def sign_in_remote(self):
        self.set_password()
        return self.sign_in()

    def test_the_agent_cannot_set_the_session_cookie(self):
        self.start_agent(set_cookie="veyra_session=forged; Path=/")
        _, headers, _ = self.get("/")
        self.assertIsNone(headers["Set-Cookie"])

    def test_chunked_and_oversized_posts_are_refused_before_the_agent(self):
        agent = self.start_agent()
        chunked = self.send("POST", "/api/messages", [("Host", self.local), ("Origin", f"http://{self.local}"),
                                                      ("Transfer-Encoding", "chunked")], b"0\r\n\r\n")
        self.assertEqual(chunked[0], 400)
        huge = self.send("POST", "/api/messages", [("Host", self.local), ("Origin", f"http://{self.local}"),
                                                   ("Content-Length", str(2 << 30))])
        self.assertEqual(huge[0], 413)
        self.assertEqual(agent.received, [])

    def test_head_and_ranges_reach_the_agent(self):
        agent = self.start_agent()
        status, headers, body = self.send("HEAD", "/videos/film.mp4", [("Host", self.local), ("Range", "bytes=10-"),
                                                                       ("If-Range", '"v1"')])
        self.assertEqual((status, body), (201, b""))
        self.assertEqual(headers["X-Agent"], "yes")
        seen = agent.received[-1]
        self.assertEqual((seen["method"], seen["headers"]["Range"], seen["headers"]["If-Range"]),
                         ("HEAD", "bytes=10-", '"v1"'))
        self.assertEqual(self.send("HEAD", "/recovery", [("Host", self.local)])[:3:2], (405, b""))

    def test_large_uploads_stream_through(self):
        agent = self.start_agent()
        upload = bytes(range(256)) * (5 << 12)  # 5 MiB
        status, _, body = self.upload(upload)
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["length"], len(upload))
        self.assertEqual(agent.received[-1]["headers"]["Content-Type"], "application/octet-stream")

    def test_an_early_refusal_from_the_agent_reaches_the_device(self):
        agent = self.start_agent(refuse_early=True)
        self.assertEqual(self.upload(b"x" * (8 << 20))[0], 413)
        self.assertEqual(agent.received[-1]["refused"], True)

    def upload(self, data):
        return self.send("POST", "/videos/home/?filename=big.bin", [
            ("Host", self.local), ("Origin", f"http://{self.local}"), ("Content-Type", "application/octet-stream"),
            ("Content-Length", str(len(data)))], data)

    def test_while_the_agent_is_down_pages_show_recovery_and_calls_get_503(self):
        status, headers, body = self.get("/", extra=[PAGE_ACCEPT])
        self.assertEqual(status, 503)
        self.assertIn(b"<title>Veyra recovery</title>", body)
        self.assertEqual(headers["Content-Security-Policy"], CSP)
        status, _, body = self.get("/api/events?after=0")
        self.assertEqual(status, 503)
        self.assertIn("restarting", json.loads(body)["error"])
        self.socket.write_text("not a socket")
        self.assertEqual(self.get("/api/version")[0], 503)


class SignIn(FrontDoorTest):
    def test_other_devices_must_sign_in_before_anything_but_sign_in(self):
        agent = self.start_agent()
        for path in ("/", "/chat.js", "/anything"):
            with self.subTest(path=path):
                status, headers, _ = self.get(path, host=REMOTE, extra=[PAGE_ACCEPT])
                self.assertEqual(status, 303)
                self.assertEqual(headers["Location"], "/sign-in" if path == "/" else f"/sign-in?next={path}")
        self.assertEqual(self.get("/recovery", host=REMOTE)[2], b"")
        self.assertEqual(self.get("/recovery", host=REMOTE)[1]["Location"], "/sign-in?next=/recovery")
        for path in ("/api/events?after=0", "/_health", "/supervisor/api/recovery", "/chat.js"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, host=REMOTE)[0], 401)
        self.assertEqual(self.post("/api/messages", {"text": "hi"}, host=REMOTE)[0], 401)
        self.assertEqual(self.post("/supervisor/api/recovery/action", {"action": "retry"}, host=REMOTE)[0], 401)
        for path in ("/sign-in", "/supervisor/style.css", "/supervisor/sign-in.js"):
            self.assertEqual(self.get(path, host=REMOTE)[0], 200)
        self.assertEqual(agent.received, [])
        self.assertEqual(self.json(self.get("/supervisor/api/access", host=REMOTE)),
                         {"local": False, "signed_in": False, "password_set": False, "locked_until": None})

    def test_there_is_no_default_password(self):
        for password in ("veyra", "", "password"):
            status, headers, body = self.post("/supervisor/api/sign-in", {"password": password}, host=REMOTE)
            self.assertEqual(status, 409)
            self.assertIsNone(headers["Set-Cookie"])
        self.assertIn("No password is set yet", json.loads(body)["error"])

    def test_signing_in_and_out(self):
        agent = self.start_agent()
        self.set_password()
        self.assertEqual(self.post("/supervisor/api/sign-in", {"password": "wrong one"}, host=REMOTE)[0], 403)
        cookie = self.sign_in()
        status, _, body = self.get("/", host=REMOTE, extra=[cookie])
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(body)["headers"]["X-Veyra-Client"], "remote")
        access = self.json(self.get("/supervisor/api/access", host=REMOTE, extra=[cookie]))
        self.assertEqual((access["signed_in"], access["password_set"]), (True, True))
        self.assertFalse(self.json(self.get("/supervisor/api/recovery", host=REMOTE, extra=[cookie]))["local"])

        status, headers, _ = self.post("/supervisor/api/sign-out", {}, host=REMOTE, extra=[cookie])
        self.assertEqual(status, 200)
        self.assertIn("veyra_session=;", headers["Set-Cookie"])
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual([seen["path"] for seen in agent.received if seen["path"] != "/_health"], ["/"])

    def test_a_forged_or_foreign_cookie_is_not_a_session(self):
        self.start_agent()
        self.set_password()
        for cookie in ("veyra_session=9999999999.abc.def", "veyra_session=", "other=1", "veyra_session=x.y"):
            with self.subTest(cookie=cookie):
                self.assertEqual(self.get("/api/version", host=REMOTE, extra=[("Cookie", cookie)])[0], 401)

    def test_this_computer_never_signs_in(self):
        self.set_password()
        self.assertEqual(self.post("/supervisor/api/sign-in", {"password": "correct horse"})[0], 409)
        self.assertEqual(self.json(self.get("/supervisor/api/access"))["signed_in"], True)


class Password(FrontDoorTest):
    def change(self, new, current=None, host=None, extra=()):
        payload = {"new_password": new}
        if current is not None:
            payload["current_password"] = current
        return self.post("/supervisor/api/password", payload, host=host, extra=extra)

    def test_the_first_password_is_set_on_this_computer(self):
        self.assertEqual(self.change("from far away", host=REMOTE)[0], 401)
        self.assertEqual(self.change("short")[0], 400)
        status, headers, _ = self.change("correct horse")
        self.assertEqual(status, 200)
        self.assertIsNone(headers["Set-Cookie"], "This computer needs no session.")
        self.assertTrue(self.json(self.get("/supervisor/api/access"))["password_set"])

    def test_another_device_changes_it_with_the_current_one_and_stays_signed_in(self):
        self.start_agent()
        self.set_password()
        cookie = self.sign_in()
        self.assertEqual(self.change("brand new pass", "wrong", host=REMOTE, extra=[cookie])[0], 403)
        self.assertEqual(self.change("brand new pass", host=REMOTE, extra=[cookie])[0], 403)
        status, headers, _ = self.change("brand new pass", "correct horse", host=REMOTE, extra=[cookie])
        self.assertEqual(status, 200)
        fresh = ("Cookie", headers["Set-Cookie"].split(";")[0])
        self.assertEqual(self.get("/api/version", host=REMOTE, extra=[cookie])[0], 401, "Every old session ends.")
        self.assertEqual(self.get("/api/version", host=REMOTE, extra=[fresh])[0], 201)

    def test_this_computer_can_replace_a_forgotten_password(self):
        self.set_password()
        self.assertEqual(self.change("another one")[0], 200)
        self.sign_in("another one")


class SoftLock(FrontDoorTest):
    def wrong(self):
        return self.post("/supervisor/api/sign-in", {"password": "not it"}, host=REMOTE)

    def test_five_wrong_passwords_lock_sign_in_until_this_computer_unlocks_it(self):
        self.set_password()
        for attempt in range(4):
            status, _, body = self.wrong()
            self.assertEqual(status, 403)
        self.assertIn("After 1 more wrong try, sign-in locks for 5 minutes.", json.loads(body)["error"])
        status, _, body = self.wrong()
        self.assertEqual(status, 429)
        self.assertIn("locked for 5 more minutes", json.loads(body)["error"])
        right = self.post("/supervisor/api/sign-in", {"password": "correct horse"}, host=REMOTE)
        self.assertEqual(right[0], 429, "Even the right password waits out the lock.")
        self.assertTrue(self.json(self.get("/supervisor/api/access", host=REMOTE))["locked_until"])
        self.assertIn("Sign-in locked for 5 minutes", "\n".join(self.recovery.journal.recent(10)))

        cookie = None
        self.assertEqual(self.post("/supervisor/api/unlock", {}, host=REMOTE)[0], 401)
        self.assertEqual(self.post("/supervisor/api/unlock", {})[0], 200)
        cookie = self.sign_in()
        self.assertIsNone(self.json(self.get("/supervisor/api/access", host=REMOTE, extra=[cookie]))["locked_until"])
        self.assertEqual(self.post("/supervisor/api/unlock", {}, host=REMOTE, extra=[cookie])[0], 403)


class RemoteRecovery(FrontDoorTest):
    def setUp(self):
        super().setUp()
        self.set_password()
        self.cookie = self.sign_in()

    def remote(self, path, payload):
        return self.post(path, payload, host=REMOTE, extra=[self.cookie])

    def test_retry_needs_no_password(self):
        self.assertEqual(self.remote("/supervisor/api/recovery/action", {"action": "retry"})[0], 202)
        self.recovery.finish()

    def test_discarding_from_another_device_asks_for_the_password(self):
        write(self.root, "agent/draft.py", "draft\n")
        preview = self.json(self.remote("/supervisor/api/recovery/preview", {"action": "discard"}))
        request = {"action": "discard", "token": preview["token"], "confirmed": True}
        self.assertEqual(self.remote("/supervisor/api/recovery/action", request)[0], 403)
        self.assertEqual(self.remote("/supervisor/api/recovery/action", {**request, "password": "nope"})[0], 403)
        self.assertIsNone(self.recovery.take_request(), "Nothing runs until the password is right.")
        status, _, _ = self.remote("/supervisor/api/recovery/action", {**request, "password": "correct horse"})
        self.assertEqual(status, 202)
        job = self.recovery.take_request()
        self.assertEqual(job["action"], "discard")
        self.assertNotIn("password", job)
        self.recovery.finish()


class Discard(FrontDoorTest):
    def test_preview_and_confirmed_discard_through_http(self):
        write(self.root, "agent/draft.py", "draft\n")
        status, _headers, body = self.post("/supervisor/api/recovery/preview", {"action": "discard"})
        preview = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(preview["changes"], [{"path": "agent/draft.py", "status": "??"}])
        confirmation = {"action": "discard", "token": preview["token"], "confirmed": True}
        self.assertEqual(self.post("/supervisor/api/recovery/action", confirmation)[0], 202)
        self.assertEqual(self.recovery.take_request()["action"], "discard")
        self.recovery.finish()
        status, _headers, body = self.post("/supervisor/api/recovery/action", confirmation)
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
        self.assertIn("<title>Sign in to Veyra</title>", self.texts["sign-in.html"])
        for name, text in self.texts.items():
            with self.subTest(name=name):
                for forbidden in ("·", "→", "text-transform:uppercase", "text-transform: uppercase"):
                    self.assertNotIn(forbidden, text)
        self.assertIn("prefers-reduced-motion", self.texts["style.css"])
        self.assertIn(":focus-visible", self.texts["style.css"])

    def test_the_sign_in_page_only_returns_to_paths_on_this_site(self):
        self.assertIn(r"/^\/(?!\/)[A-Za-z0-9/_.\-]*$/", self.texts["sign-in.js"])


if __name__ == "__main__":
    unittest.main()
