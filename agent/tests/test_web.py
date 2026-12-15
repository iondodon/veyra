import http.client
import http.server
import json
import os
import re
import socket
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from access import Access
from app import App, say_ready
import cancellation
from conversation import STOPPED
from providers import CommandResult, Reply
from providers.web_search import Search
from server import MAX_BODY, Server, WebServer, load_pages
from support import World, wait_for


PAGE_ACCEPT = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}
REMOTE = "93.184.216.34:8397"  # Another device reaching this computer through its public address.


class WebTest(unittest.TestCase):
    notes = None

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        if self.notes is not None:
            (self.root / "agent").mkdir()
            (self.root / "agent/release_notes.json").write_text(json.dumps(self.notes))
        self.world = World()
        patch = self.world.patch()
        patch.start()
        self.addCleanup(patch.stop)
        self.ran = []
        self.start()

    def start(self):
        self.app = App(self.root, env={}, run_command=self.run_command)
        self.worker = threading.Thread(target=self.app.run, daemon=True)
        self.worker.start()
        self.access = Access(self.root / "state/secrets/sign-in.json", iterations=1000)
        if not self.access.state()["password_set"]:
            self.access.set_password("correct horse")
        self.session = self.access.sign_in("correct horse")
        self.web = WebServer(self.app, self.access, 0, host="127.0.0.1")
        self.host = f"127.0.0.1:{self.web.port}"
        wait_for(lambda: self.app.ready)

    def run_command(self, command, cwd):
        self.ran.append(command)
        return CommandResult(command, "", "", 0)

    def stop(self):
        self.app.stop()
        self.worker.join(5)
        self.web.close()
        for attempt in list(self.app.conversation.sign_ins.values()):
            attempt.cancelled.set()

    def tearDown(self):
        self.stop()

    def request(self, method, path, body=None, headers=None, signed_in=True, host=None):
        """A request from a browser on this computer, signed in unless told otherwise."""
        sent = {"Host": host or self.host}
        if method == "POST":
            sent["Origin"] = f"http://{sent['Host']}"
        if signed_in:
            sent["Cookie"] = f"veyra_session={self.session}"
        sent.update(headers or {})
        if body is not None:
            body = json.dumps(body)
            sent.update({"Content-Type": "application/json", "Content-Length": str(len(body.encode()))})
        connection = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
        connection.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for name, value in sent.items():
            connection.putheader(name, value)
        connection.endheaders(body.encode() if body else None)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        if response.getheader("Content-Type", "").startswith("application/json"):
            data = json.loads(data)
        return response.status, data, response

    def events(self, **options):
        return self.request("GET", "/api/events?after=0", **options)[1]

    def say(self, text, approval_id=None, **options):
        status, data, _ = self.request("POST", "/api/messages", {"text": text, "approval_id": approval_id}, **options)
        if status == 202:
            wait_for(lambda: not self.app.busy)
        return status, data


class Chat(WebTest):
    def test_page_and_a_message_round_trip(self):
        status, page, response = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b'<script src="/updates.js" defer></script>', page)
        self.assertIn(f'content="{self.app.session_id}"'.encode(), page)
        self.assertIn("default-src 'self'", response.getheader("Content-Security-Policy"))
        self.assertEqual(self.say("Hello")[0], 202)
        texts = [event["text"] for event in self.events()["events"]]
        self.assertEqual(texts[-2], "Hello")
        self.assertEqual(texts[-1], self.app.conversation.describe())

    def test_initial_status_has_no_service(self):
        status = self.events()["status"]
        self.assertEqual(status["service"], {"provider": None, "model": None, "connected": False, "sign_in_url": None,
                                             "code_shown_by": None, "pastes": None, "web_search": True, "auto_approve": False,
                                             "sign_in_step": None, "images": None})
        self.assertTrue(status["ready"])
        self.assertNotIn("local_client", status)

    def test_invalid_messages_and_paths_are_refused(self):
        self.assertEqual(self.say("")[0], 400)
        self.assertEqual(self.request("POST", "/api/messages", body=None, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("GET", "/api/events?after=nope")[0], 400)
        self.assertEqual(self.request("GET", "/missing")[0], 404)
        self.assertEqual(self.request("GET", "/fonts/OFL-Noto.txt")[0], 404)

    def test_unreadable_or_null_json_gets_an_answer(self):
        for body in ("null", "{nope", "[1, 2]"):
            connection = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
            connection.request("POST", "/api/messages", body=body, headers={
                "Content-Type": "application/json", "Host": self.host, "Origin": f"http://{self.host}",
                "Cookie": f"veyra_session={self.session}"})
            self.assertEqual(connection.getresponse().status, 400, body)
            connection.close()

    def test_pasted_keys_are_refused_before_storage_or_the_model(self):
        status, data = self.say("OPENAI_API_KEY=sk-secret-value-123")
        self.assertEqual(status, 400)
        self.assertTrue(data["open_api_keys"])
        self.assertNotIn("sk-secret", json.dumps(self.events()))

    def test_keys_in_proposed_commands_are_hidden_but_run_as_approved(self):
        self.app.vault.save_api_key("openai", "sk-test-openai-123")
        self.say("Use the OpenAI API.")
        self.world.replies[:] = [Reply("", ["echo sk-test-openai-123"])]
        self.say("Echo")
        approval = [event for event in self.events()["events"] if event["kind"] == "approval"][-1]
        self.assertEqual(approval["commands"], ["echo [API key hidden]"])
        self.assertNotIn("sk-test-openai", json.dumps(self.events()))
        self.say("approve", approval["approval_id"])
        self.assertEqual(self.ran, ["echo sk-test-openai-123"])

    def test_search_sources_reach_the_log_without_keys(self):
        self.app.vault.save_api_key("openai", "sk-test-openai-123")
        self.say("Use the OpenAI API.")
        found = Search(searches=1, sources=[{"title": "Leak sk-test-openai-123",
                                             "url": "https://docs.example/?k=sk-test-openai-123"}])
        self.world.replies[:] = [Reply("Found it.", [], found)]
        self.say("Search")
        reply = self.events()["events"][-1]
        self.assertEqual(reply["search"], {"searches": 1, "failures": 0, "sources": [
            {"title": "Leak [API key hidden]", "url": "https://docs.example/?k=[API key hidden]"}]})
        self.assertNotIn("sk-test-openai", json.dumps(self.events()))

    def test_stop_ends_the_request_being_handled(self):
        self.assertEqual(self.request("POST", "/api/cancel", {})[0], 409)
        self.app.vault.save_api_key("openai", "sk-test-openai-123")
        self.say("Use the OpenAI API.")
        started = threading.Event()

        def ask(instructions, text, **options):
            started.set()
            cancellation.current().wait(10)  # A long model request; Stop ends the wait.
            return Reply("Too late.", [])
        self.world.provider.ask = ask
        self.assertEqual(self.request("POST", "/api/messages", {"text": "Think"})[0], 202)
        self.assertTrue(started.wait(5))
        status = self.events()["status"]
        self.assertEqual((status["busy"], status["stopping"], status["working_seconds"]), (True, False, 0))
        self.assertEqual(self.request("POST", "/api/cancel", {})[0], 202)
        wait_for(lambda: not self.app.busy)
        data = self.events()
        self.assertEqual(data["events"][-1]["text"], STOPPED)
        self.assertNotIn("Too late.", json.dumps(data))
        self.assertEqual((data["status"]["stopping"], data["status"]["working_seconds"]), (False, None))
        del self.world.provider.ask  # Back to the usual quick replies.
        self.assertEqual(self.say("Hello")[0], 202)  # Veyra takes the next message as usual.
        self.assertEqual(self.events()["events"][-1]["text"], "Done.")

    def test_approvals_must_match_the_pending_request(self):
        self.app.vault.save_api_key("openai", "sk-test-openai-123")
        self.say("Use the OpenAI API.")
        self.assertEqual(self.say("Approve these commands.", "anything")[0], 409)
        self.world.replies[:] = [Reply("", ["ls"])]
        self.say("List")
        approval_id = self.events()["status"]["approval_id"]
        self.assertTrue(approval_id)
        self.assertEqual(self.say("approve", "wrong")[0], 409)
        self.assertEqual(self.say("approve", approval_id)[0], 202)
        self.assertEqual(self.ran, ["ls"])


class Sessions(WebTest):
    notes = {"summary": "A new log.", "instructions": "Open the chat.", "links": [{"label": "Chat", "path": "/"}]}

    def test_a_restart_is_a_new_session_and_the_chat_carries_on(self):
        self.say("Before restart")
        first = self.events()
        self.stop()
        self.start()
        second = self.events()
        self.assertNotEqual(first["status"]["session_id"], second["status"]["session_id"])
        self.assertEqual(second["chat"]["id"], first["chat"]["id"])
        self.assertEqual(second["chat"]["title"], "Before restart")
        self.assertIn("Before restart", [event["text"] for event in second["events"]])

    def test_release_notes_are_announced_once_per_start_in_the_chat_used_last(self):
        self.assertEqual(self.events()["events"], [])  # No chat yet: nowhere to announce it.
        self.say("Before restart")
        self.stop()
        self.start()
        updates = [event for event in self.events()["events"] if event["kind"] == "update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["title"], "A new log.")
        self.assertEqual(updates[0]["text"], "Open the chat.")
        self.assertEqual(updates[0]["links"], [{"label": "Chat", "path": "/"}])

    def test_version_route_matches_the_page(self):
        version = self.request("GET", "/api/version")[1]
        self.assertEqual(version, {"ready": True, "ui_version": self.app.session_id})


class SignIn(WebTest):
    """Veyra's own sign-in: every browser, this computer included, signs in with Veyra's password."""

    def test_every_browser_signs_in_first_this_computer_included(self):
        for host in (self.host, f"localhost:{self.web.port}", REMOTE):
            with self.subTest(host=host):
                status, _, response = self.request("GET", "/", headers=PAGE_ACCEPT, signed_in=False, host=host)
                self.assertEqual((status, response.getheader("Location")), (303, "/sign-in"))
                status, _, response = self.request("GET", "/chat.js", headers=PAGE_ACCEPT, signed_in=False, host=host)
                self.assertEqual(response.getheader("Location"), "/sign-in?next=/chat.js")
                for path in ("/api/events?after=0", "/api/keys", "/chat.js"):
                    self.assertEqual(self.request("GET", path, signed_in=False, host=host)[0], 401)
                for path in ("/api/messages", "/api/keys", "/api/cancel", "/api/sign-out"):
                    self.assertEqual(self.request("POST", path, {"text": "hi"}, signed_in=False, host=host)[0], 401)
                for path in ("/sign-in", "/sign-in.js", "/chat.css", "/updates.js", "/veyra-icon.svg"):
                    self.assertEqual(self.request("GET", path, signed_in=False, host=host)[0], 200, path)
                self.assertEqual(self.request("GET", "/_health", signed_in=False, host=host)[1],
                                 {"ready": True, "busy": False})
                self.assertEqual(self.request("GET", "/api/access", signed_in=False, host=host)[1],
                                 {"signed_in": False, "password_set": True, "locked_until": None})
        self.assertEqual(self.request("GET", "/api/access")[1]["signed_in"], True)

    def test_hosts_that_could_be_rebound_and_foreign_origins_are_refused(self):
        for host in ("evil.example:8397", f"evil.example:{self.web.port}", "10.0.0.5:8397", "localhost",
                     f"127.0.0.1:{self.web.port + 1}"):
            with self.subTest(host=host):
                self.assertEqual(self.request("GET", "/api/version", host=host)[0], 403)
        for origin in ("http://evil.example", f"https://{self.host}", "null", "http://127.0.0.1:3999"):
            with self.subTest(origin=origin):
                self.assertEqual(self.request("POST", "/api/messages", {"text": "hi"},
                                              headers={"Origin": origin})[0], 403)
        self.assertNotIn("hi", [event["text"] for event in self.events()["events"]])

    def test_the_first_visitor_sets_the_password_and_is_signed_in(self):
        self.stop()
        (self.root / "state/secrets/sign-in.json").unlink()
        self.access = None
        self.start_without_password()
        self.assertEqual(self.request("POST", "/api/sign-in", {"password": "veyra"}, signed_in=False)[0], 409)
        self.assertEqual(self.request("POST", "/api/password", {"new_password": "short"}, signed_in=False)[0], 400)
        status, _, response = self.request("POST", "/api/password", {"new_password": "first visitor"},
                                           signed_in=False, host=REMOTE)
        self.assertEqual(status, 200)
        cookie = response.getheader("Set-Cookie")
        for part in ("veyra_session=", "HttpOnly", "SameSite=Strict", f"Max-Age={30 * 24 * 3600}"):
            self.assertIn(part, cookie)
        self.session = cookie.split(";")[0].split("=", 1)[1]
        self.assertEqual(self.request("GET", "/api/keys")[0], 200)
        # Once it exists, setting it is closed to anyone who isn't signed in.
        self.assertEqual(self.request("POST", "/api/password", {"new_password": "mine now"}, signed_in=False)[0], 401)

    def start_without_password(self):
        self.app = App(self.root, env={}, run_command=self.run_command)
        self.worker = threading.Thread(target=self.app.run, daemon=True)
        self.worker.start()
        self.access = Access(self.root / "state/secrets/sign-in.json", iterations=1000)
        self.web = WebServer(self.app, self.access, 0, host="127.0.0.1")
        self.host = f"127.0.0.1:{self.web.port}"
        wait_for(lambda: self.app.ready)

    def test_signing_out_and_changing_the_password(self):
        other = self.access.sign_in("correct horse")
        status, _, response = self.request("POST", "/api/password", {"new_password": "brand new pass"})
        self.assertEqual(status, 403, "The current password is always asked.")
        status, _, response = self.request("POST", "/api/password", {"current_password": "correct horse",
                                                                     "new_password": "brand new pass"})
        self.assertEqual(status, 200)
        old, self.session = self.session, response.getheader("Set-Cookie").split(";")[0].split("=", 1)[1]
        for ended in (old, other):
            self.assertEqual(self.request("GET", "/api/keys", headers={"Cookie": f"veyra_session={ended}"})[0], 401)
        self.assertEqual(self.request("GET", "/api/keys")[0], 200)
        status, _, response = self.request("POST", "/api/sign-out", {})
        self.assertEqual(status, 200)
        self.assertIn("Max-Age=0", response.getheader("Set-Cookie"))
        self.assertEqual(self.request("POST", "/api/sign-in", {"password": "wrong"}, signed_in=False)[0], 403)
        self.assertEqual(self.request("POST", "/api/sign-in", {"password": "brand new pass"}, signed_in=False)[0], 200)

    def test_other_cookies_are_not_sessions(self):
        self.assertEqual(self.request("GET", "/api/keys", signed_in=False,
                                      headers={"Cookie": f"another_session={self.session}"})[0], 401)


class Clients(WebTest):
    """Every signed-in browser is the same to the agent."""

    def test_no_browser_is_special(self):
        for headers in ({}, {"X-Veyra-Client": "local"}, {"X-Veyra-Client": "remote"}):
            with self.subTest(headers=headers):
                status = self.request("GET", "/api/events?after=0", headers=headers)[1]["status"]
                self.assertNotIn("local_client", status)

    def test_the_port_is_free_again_after_close(self):
        port = self.web.port
        self.stop()
        self.app = App(self.root, env={}, run_command=self.run_command)
        self.worker = threading.Thread(target=self.app.run, daemon=True)
        self.worker.start()
        self.web = WebServer(self.app, self.access, port, host="127.0.0.1")
        wait_for(lambda: self.app.ready)
        self.assertEqual(self.request("GET", "/api/version")[0], 200)

    def test_a_chat_message_can_be_any_length(self):
        text = "x" * 3_000_000
        self.assertEqual(self.say(text)[0], 202)
        wait_for(lambda: text in [event["text"] for event in self.events()["events"]])

    def test_large_refused_bodies_still_get_an_answer(self):
        big = {"text": "x" * 400_000}
        self.assertEqual(self.request("POST", "/api/nothing", big)[0], 404)
        self.assertEqual(self.request("POST", "/api/keys", big)[0], 413)
        # A refused body is read only up to the largest any request may have; past that the connection
        # closes, and whether the answer arrives first depends on the system's socket buffers.
        largest = {"text": "x" * (MAX_BODY - 20)}
        self.assertEqual(self.request("POST", "/api/messages", largest, signed_in=False)[0], 401)
        self.assertEqual(self.say("Still here")[0], 202)

    def test_status_names_no_other_address(self):
        self.assertFalse([name for name in self.events()["status"] if name.endswith("_port")])

    def test_chatgpt_sign_in_finishes_from_any_browser_with_the_pasted_address(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.app.conversation.status["sign_in_url"])
        for headers in ({}, {"X-Veyra-Client": "remote"}):
            service = self.events(headers=headers)["status"]["service"]
            self.assertEqual((service["sign_in_url"], service["pastes"]), ("https://sign-in.example/chatgpt", "address"))
        status, result, _ = self.request("POST", "/api/sign-in-code", {"code": "http://127.0.0.1:1455/auth/callback"})
        self.assertEqual(status, 409)
        self.assertIn("isn't a ChatGPT sign-in address", result["error"])
        address = "http://127.0.0.1:1455/auth/callback?code=good&state=state-1234"
        self.assertEqual(self.request("POST", "/api/sign-in-code", {"code": address})[0], 200)
        wait_for(lambda: self.app.conversation.status["connected"])
        self.assertNotIn("code=good", json.dumps(self.events()), "Addresses never enter the chat log.")

    def test_claude_sign_in_finishes_with_a_pasted_code(self):
        self.world.link_ready.clear()
        self.world.steps = ["Downloading Claude Code: 48 of 112 MB"]
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.events()["status"]["service"]["sign_in_step"]
                 == "Downloading Claude Code: 48 of 112 MB")
        self.world.link_ready.set()
        wait_for(lambda: self.app.conversation.status["sign_in_url"])
        self.assertIsNone(self.events()["status"]["service"]["sign_in_step"])
        service = self.events()["status"]["service"]
        self.assertEqual((service["sign_in_url"], service["code_shown_by"]), ("https://sign-in.example/claude", "Claude"))
        for body in ({}, {"code": ""}, {"code": 5}, {"code": "x" * 4097}):
            self.assertEqual(self.request("POST", "/api/sign-in-code", body)[0], 400)
        status, result, _ = self.request("POST", "/api/sign-in-code", {"code": "nonsense"})
        self.assertEqual(status, 409)
        self.assertIn("isn't a Claude sign-in code", result["error"])
        self.assertEqual(self.request("POST", "/api/sign-in-code", {"code": "good-code#state-1234"})[0], 200)
        wait_for(lambda: self.app.conversation.status["connected"])
        self.assertNotIn("good-code", json.dumps(self.events()), "Codes never enter the chat log.")
        status, result, _ = self.request("POST", "/api/sign-in-code", {"code": "good-code#state-1234"})
        self.assertEqual(status, 409)
        self.assertIn("No sign-in is waiting", result["error"])

    def test_api_keys_are_saved_from_any_signed_in_browser(self):
        body = {"provider": "openai", "key": "sk-test-openai-123"}
        self.assertEqual(self.request("POST", "/api/keys", body)[0], 200)
        keys = self.request("GET", "/api/keys")[1]
        self.assertNotIn("can_save_keys", keys)
        self.assertEqual(keys["keys"][0], {"provider": "openai", "key_name": "OPENAI_API_KEY", "saved": True})
        self.assertEqual([key["key_name"] for key in keys["keys"]], ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"])
        self.assertNotIn("sk-test", json.dumps(keys))
        self.assertNotIn("sk-test", json.dumps(self.events()))
        self.assertEqual(self.request("POST", "/api/keys", {"provider": "openai", "key": "has space"})[0], 400)


class WebSearchSwitch(WebTest):
    """Settings → Web search: POST /api/web-search saves the setting /search on and /search off change."""

    def switch(self, enabled):
        return self.request("POST", "/api/web-search", {"enabled": enabled})

    def searching(self):
        return self.events()["status"]["service"]["web_search"]

    def use_claude(self):
        self.world.signed["claude"] = True
        self.say("Use my Claude subscription.")
        return self.world.provider

    def test_checked(self):
        for body in ({"enabled": "off"}, {"on": True}, [False]):
            self.assertEqual(self.request("POST", "/api/web-search", body)[0], 400)
        self.assertIs(self.searching(), True)

    def test_saves_at_once_without_a_chat_message(self):
        before = [event["id"] for event in self.events()["events"]]
        self.assertEqual(self.switch(False)[:2], (200, {"ok": True, "web_search": False}))
        self.assertIs(self.app.store.setting("web_search"), False)
        self.assertIs(self.searching(), False)
        self.assertEqual(self.switch(False)[:2], (200, {"ok": True, "web_search": False}))  # Already off.
        self.assertEqual(self.switch(True)[:2], (200, {"ok": True, "web_search": True}))
        self.assertIs(self.searching(), True)
        self.assertEqual([event["id"] for event in self.events()["events"]], before)

    def test_one_setting_with_slash_search_kept_after_a_restart(self):
        provider = self.use_claude()
        forgotten = provider.forgotten
        self.assertEqual(self.switch(False)[0], 200)
        self.assertEqual(provider.forgotten, forgotten + 1)  # The model starts a new conversation.
        self.say("Hello")
        self.say("/search on")
        self.assertIs(self.searching(), True)
        self.say("Again")
        self.assertEqual(provider.searching, [False, True])
        self.assertEqual(self.switch(False)[0], 200)
        self.stop()
        self.start()
        self.assertIs(self.searching(), False)

    def test_waits_while_veyra_works(self):
        provider = self.use_claude()
        started, release = threading.Event(), threading.Event()

        def ask(instructions, text, **options):
            started.set()
            release.wait(5)
            return Reply("Done.", [])
        provider.ask = ask
        self.assertEqual(self.request("POST", "/api/messages", {"text": "Think"})[0], 202)
        self.assertTrue(started.wait(5))
        status, result, _ = self.switch(False)
        release.set()
        wait_for(lambda: not self.app.busy)
        self.assertEqual(status, 409)
        self.assertIn("working", result["error"])
        self.assertIs(self.searching(), True)
        self.assertEqual(self.switch(False)[:2], (200, {"ok": True, "web_search": False}))

    def test_waits_for_a_pending_command_request(self):
        provider = self.use_claude()
        self.world.replies[:] = [Reply("Let me look.", ["ls"])]
        self.say("What's here?")
        self.assertTrue(self.events()["status"]["approval_id"])
        forgotten = provider.forgotten
        status, result, _ = self.switch(False)
        self.assertEqual(status, 409)
        self.assertIn("pending command request", result["error"])
        self.assertIs(self.searching(), True)
        self.assertEqual(provider.forgotten, forgotten)


class AutoApproveSwitch(WebTest):
    """Settings → Auto-approve: POST /api/auto-approve, never saved, so every start begins with it off."""

    def switch(self, enabled):
        return self.request("POST", "/api/auto-approve", {"enabled": enabled})

    def approving(self):
        return self.events()["status"]["service"]["auto_approve"]

    def test_checked(self):
        for body in ({"enabled": "on"}, {"on": True}, [True]):
            self.assertEqual(self.request("POST", "/api/auto-approve", body)[0], 400)
        self.assertIs(self.approving(), False)

    def test_runs_requests_at_once_and_is_off_after_a_restart(self):
        self.world.signed["claude"] = True
        self.say("Use my Claude subscription.")
        before = len(self.events()["events"])
        self.assertEqual(self.switch(True)[:2], (200, {"ok": True, "auto_approve": True}))
        self.assertIs(self.approving(), True)
        self.assertEqual(len(self.events()["events"]), before, "The switch adds nothing to the chat.")
        self.world.replies[:] = [Reply("Let me look.", ["ls"]), Reply("All done.", [])]
        self.say("What's here?")
        self.assertEqual(self.ran, ["ls"])
        self.assertIsNone(self.events()["status"]["approval_id"])
        self.stop()
        self.start()
        self.assertIs(self.approving(), False)

    def test_changes_while_veyra_works(self):
        self.world.signed["claude"] = True
        self.say("Use my Claude subscription.")
        provider = self.world.provider
        started, release = threading.Event(), threading.Event()

        def ask(instructions, text, **options):
            started.set()
            release.wait(5)
            return Reply("Let me look.", ["ls"])
        provider.ask = ask
        self.assertEqual(self.request("POST", "/api/messages", {"text": "Think"})[0], 202)
        self.assertTrue(started.wait(5))
        self.assertEqual(self.switch(True)[:2], (200, {"ok": True, "auto_approve": True}))
        release.set()
        wait_for(lambda: not self.app.busy)
        self.assertEqual(self.ran, ["ls"], "The reply that arrived after the switch ran at once.")


class Pages(unittest.TestCase):
    def test_pages_are_routed_by_name_and_fonts_are_served(self):
        pages = load_pages()
        self.assertIn("/", pages)
        self.assertIn("/updates.js", pages)
        self.assertNotIn("/chat", pages)
        fonts = [route for route in pages if route.startswith("/fonts/")]
        self.assertTrue(fonts)
        self.assertTrue(all(route.endswith(".woff2") for route in fonts))

    def test_sign_in_is_veyras_own_page(self):
        pages = load_pages()
        self.assertIn("/sign-in", pages)
        self.assertIn("/sign-in.js", pages)
        self.assertNotIn("/recovery", pages)
        web = Path(__file__).resolve().parents[1] / "web"
        html, script = (web / "sign-in.html").read_text(), (web / "sign-in.js").read_text()
        self.assertIn("<title>Sign in to Veyra</title>", html)
        for part in ('id="setup"', 'id="new-password"', 'id="confirm-password"', 'autocomplete="new-password"'):
            self.assertIn(part, html)
        self.assertIn(r"/^\/(?!\/)[A-Za-z0-9/_.\-]*$/", script)
        self.assertEqual(re.findall(r"<script(?![^>]*\bsrc=)", html), [])
        self.assertIsNone(re.search(r"\sstyle=|\son[a-z]+=", html))
        self.assertNotIn("/supervisor/", html + script)

    def test_password_settings_talk_to_veyra_only(self):
        web = Path(__file__).resolve().parents[1] / "web"
        html, script = (web / "chat.html").read_text(), (web / "chat.js").read_text()
        self.assertNotIn("recovery", (html + script).lower())
        self.assertNotIn("location.hostname", script, "Veyra links only to its own address.")
        self.assertIn('fetch("/api/" + path', script)
        self.assertNotIn("/supervisor/", html + script)
        self.assertNotIn("Authorization", script)
        self.assertNotIn("veyra / veyra", html)
        # Every browser is the same: no unlock button, the current password always asked.
        for gone in ("unlock-sign-in", "current-password-field", "api-local-instructions"):
            self.assertNotIn(gone, html + script)
        self.assertNotIn("local_client", script)
        self.assertRegex(html, r'<input id="current-password"[^>]*required')

    def test_the_web_search_switch_saves_without_a_chat_message(self):
        web = Path(__file__).resolve().parents[1] / "web"
        html, script = (web / "chat.html").read_text(), (web / "chat.js").read_text()
        switch = re.search(r'<button id="web-search"[^>]*>', html).group(0)
        self.assertIn('role="switch"', switch)
        self.assertNotIn("data-message", switch)
        self.assertNotIn('"/search', html + script)
        self.assertIn('fetch("/api/web-search"', script)

    def test_auto_approve_asks_before_it_turns_on(self):
        web = Path(__file__).resolve().parents[1] / "web"
        html, script = (web / "chat.html").read_text(), (web / "chat.js").read_text()
        switch = re.search(r'<button id="auto-approve"[^>]*>', html).group(0)
        self.assertIn('role="switch"', switch)
        self.assertIn('aria-checked="false"', switch)
        self.assertIn('<dialog id="auto-approve-dialog"', html)
        self.assertIn('fetch("/api/auto-approve"', script)
        self.assertNotIn("confirm(", script)

    def test_stylesheet_uses_only_bundled_fonts_with_licenses(self):
        web = Path(__file__).resolve().parents[1] / "web"
        css = (web / "chat.css").read_text()
        for name in set(re.findall(r"/fonts/([\w-]+\.woff2)", css)):
            self.assertTrue((web / "fonts" / name).is_file(), name)
        self.assertTrue((web / "fonts/OFL-Noto.txt").is_file())
        self.assertNotIn("googleapis", css)


class Starting(unittest.TestCase):
    def test_serving_on_every_address_never_looks_up_this_computers_name(self):
        """The lookup HTTPServer does can stall startup for many seconds on macOS."""
        with mock.patch("socket.getfqdn", side_effect=AssertionError("looked up this computer's name")):
            server = Server(("0.0.0.0", 0), http.server.BaseHTTPRequestHandler)
        self.addCleanup(server.server_close)
        self.assertGreater(server.server_port, 0)


class Ready(unittest.TestCase):
    """Veyra says it is ready the way any service tells systemd: READY=1 on NOTIFY_SOCKET."""

    def listen(self, address):
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(listener.close)
        listener.bind(address)
        listener.settimeout(5)
        return listener

    def test_ready_goes_to_the_notify_socket(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "notify")
        listener = self.listen(path)
        say_ready(path)
        self.assertEqual(listener.recv(64), b"READY=1")

    @unittest.skipUnless(sys.platform.startswith("linux"), "abstract socket names exist only on Linux")
    def test_abstract_sockets_start_with_an_at_sign(self):
        name = f"veyra-test-{os.getpid()}-{threading.get_ident()}"
        listener = self.listen("\0" + name)
        say_ready("@" + name)
        self.assertEqual(listener.recv(64), b"READY=1")

    def test_no_socket_means_nothing_to_tell(self):
        say_ready("")  # Run by hand: nothing listens, and that is fine.
        with mock.patch("sys.stderr") as errors:
            say_ready("/nonexistent/notify")
        self.assertIn("NOTIFY_SOCKET", "".join(call.args[0] for call in errors.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
