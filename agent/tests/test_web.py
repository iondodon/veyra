import base64
import http.client
import json
import re
from pathlib import Path
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import App
import cancellation
from conversation import STOPPED
from providers import CommandResult, Reply
from providers.web_search import Search
from server import WebServer, load_pages
from support import World, wait_for

NETWORK_HOST = "8.8.8.8:3000"  # A public address: allowed, but never a local client.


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
        self.app = App(self.root, env={}, open_browser=lambda url: True, run_command=self.run_command)
        self.worker = threading.Thread(target=self.app.run, daemon=True)
        self.worker.start()
        self.web = WebServer(self.app, port=0, host="127.0.0.1")
        wait_for(lambda: self.app.ready)

    def run_command(self, command, cwd):
        self.ran.append(command)
        return CommandResult(command, "", "", 0, None)

    def stop(self):
        self.app.stop()
        self.worker.join(5)
        self.web.close()
        for attempt in list(self.app.conversation.sign_ins.values()):
            attempt.cancelled.set()

    def tearDown(self):
        self.stop()

    def request(self, method, path, body=None, host=None, origin=True, password=None, headers=None):
        host = host or f"127.0.0.1:{self.web.port}"
        sent = {"Host": host, **(headers or {})}
        if body is not None:
            body = json.dumps(body)
            sent.update({"Content-Type": "application/json", "Content-Length": str(len(body.encode()))})
        if origin and method == "POST":
            sent["Origin"] = "http://" + host
        if password is not None:
            sent["Authorization"] = "Basic " + base64.b64encode(f"veyra:{password}".encode()).decode()
        connection = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
        connection.putrequest(method, path, skip_host=True)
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
                                             "code_shown_by": None, "web_search": True,
                                             "sign_in_step": None})
        self.assertTrue(status["ready"])
        self.assertTrue(status["local_client"])

    def test_invalid_messages_and_paths_are_refused(self):
        self.assertEqual(self.say("")[0], 400)
        self.assertEqual(self.say("x" * 20001)[0], 400)
        self.assertEqual(self.request("POST", "/api/messages", body=None, headers={"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.request("GET", "/api/events?after=nope")[0], 400)
        self.assertEqual(self.request("GET", "/missing")[0], 404)
        self.assertEqual(self.request("GET", "/fonts/OFL-Noto.txt")[0], 404)

    def test_unreadable_or_null_json_gets_an_answer(self):
        host = f"127.0.0.1:{self.web.port}"
        for body in ("null", "{nope", "[1, 2]"):
            connection = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
            connection.request("POST", "/api/messages", body=body, headers={
                "Host": host, "Origin": "http://" + host, "Content-Type": "application/json"})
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
        self.assertEqual(self.request("POST", "/api/cancel", {}, origin=False)[0], 403)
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

    def test_restart_starts_a_clean_session_and_keeps_history_saved(self):
        self.say("Before restart")
        first = self.events()
        self.stop()
        self.start()
        second = self.events()
        self.assertNotEqual(first["status"]["session_id"], second["status"]["session_id"])
        self.assertNotIn("Before restart", [event["text"] for event in second["events"]])
        self.assertIn("Before restart", [event["text"] for event in self.app.store.events_after(0)])

    def test_release_notes_are_announced_once_per_start_when_ready(self):
        updates = [event for event in self.events()["events"] if event["kind"] == "update"]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["title"], "A new log.")
        self.assertEqual(updates[0]["text"], "Open the chat.")
        self.assertEqual(updates[0]["links"], [{"label": "Chat", "path": "/"}])

    def test_version_route_matches_the_page(self):
        version = self.request("GET", "/api/version")[1]
        self.assertEqual(version, {"ready": True, "ui_version": self.app.session_id})


class NetworkAccess(WebTest):
    def test_other_devices_need_the_password_for_everything(self):
        for path in ("/", "/api/events?after=0", "/api/keys", "/chat.js"):
            self.assertEqual(self.request("GET", path, host=NETWORK_HOST)[0], 401, path)
        self.assertEqual(self.say("Hello", host=NETWORK_HOST)[0], 401)
        self.assertEqual(self.request("GET", "/", host=NETWORK_HOST, password="wrong")[0], 401)
        self.assertEqual(self.request("GET", "/", host=NETWORK_HOST, password="veyra")[0], 200)
        status = self.events(host=NETWORK_HOST, password="veyra")["status"]
        self.assertFalse(status["local_client"])
        self.assertTrue(status["password_is_default"])

    def test_host_names_and_foreign_origins_are_refused(self):
        self.assertEqual(self.request("GET", "/", host="evil.example:3000")[0], 403)
        self.assertEqual(self.request("GET", "/", host="10.0.0.5:3000")[0], 403)
        status, _, _ = self.request("POST", "/api/messages", {"text": "hi"}, origin=False,
                                    headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

    def test_host_browser_sign_in_links_only_reach_this_computer(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.app.conversation.status["sign_in_url"])
        self.assertEqual(self.events()["status"]["service"]["sign_in_url"], "https://sign-in.example/chatgpt")
        remote = self.events(host=NETWORK_HOST, password="veyra")["status"]["service"]
        self.assertIsNone(remote["sign_in_url"])

    def test_claude_sign_in_finishes_from_another_device_with_a_pasted_code(self):
        remote = dict(host=NETWORK_HOST, password="veyra")
        self.world.link_ready.clear()
        self.world.steps = ["Downloading Claude Code: 48 of 112 MB"]
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.events(**remote)["status"]["service"]["sign_in_step"]
                 == "Downloading Claude Code: 48 of 112 MB")
        self.world.link_ready.set()
        wait_for(lambda: self.app.conversation.status["sign_in_url"])
        self.assertIsNone(self.events(**remote)["status"]["service"]["sign_in_step"])
        service = self.events(**remote)["status"]["service"]
        self.assertEqual((service["sign_in_url"], service["code_shown_by"]), ("https://sign-in.example/claude", "Claude"))
        for body in ({}, {"code": ""}, {"code": 5}, {"code": "x" * 4097}):
            self.assertEqual(self.request("POST", "/api/sign-in-code", body, **remote)[0], 400)
        status, result, _ = self.request("POST", "/api/sign-in-code", {"code": "nonsense"}, **remote)
        self.assertEqual(status, 409)
        self.assertIn("isn't a Claude sign-in code", result["error"])
        self.assertEqual(self.request("POST", "/api/sign-in-code", {"code": "good-code#state-1234"}, **remote)[0], 200)
        wait_for(lambda: self.app.conversation.status["connected"])
        self.assertNotIn("good-code", json.dumps(self.events()), "Codes never enter the chat log.")
        status, result, _ = self.request("POST", "/api/sign-in-code", {"code": "good-code#state-1234"}, **remote)
        self.assertEqual(status, 409)
        self.assertIn("No sign-in is waiting", result["error"])

    def test_api_keys_are_saved_only_from_this_computer(self):
        body = {"provider": "openai", "key": "sk-test-openai-123"}
        self.assertEqual(self.request("POST", "/api/keys", body, host=NETWORK_HOST, password="veyra")[0], 403)
        self.assertFalse(self.request("GET", "/api/keys", host=NETWORK_HOST, password="veyra")[1]["can_save_keys"])
        self.assertEqual(self.request("POST", "/api/keys", body)[0], 200)
        keys = self.request("GET", "/api/keys")[1]
        self.assertTrue(keys["can_save_keys"])
        self.assertEqual(keys["keys"][0], {"provider": "openai", "key_name": "OPENAI_API_KEY", "saved": True})
        self.assertEqual([key["key_name"] for key in keys["keys"]], ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"])
        self.assertNotIn("sk-test", json.dumps(keys))
        self.assertNotIn("sk-test", json.dumps(self.events()))
        self.assertEqual(self.request("POST", "/api/keys", {"provider": "openai", "key": "has space"})[0], 400)


class Password(WebTest):
    def change(self, current, new, **options):
        return self.request("POST", "/api/password", {"current_password": current, "new_password": new}, **options)

    def test_changing_the_password_needs_the_current_one(self):
        self.assertEqual(self.change("wrong", "a-new-password")[0], 403)
        self.assertEqual(self.change("veyra", "short")[0], 400)
        self.assertEqual(self.change("veyra", "veyra")[0], 400)
        self.assertEqual(self.change("veyra", "a-new-password", host=NETWORK_HOST, password="veyra")[0], 200)
        self.assertEqual(self.request("GET", "/", host=NETWORK_HOST, password="veyra")[0], 401)
        self.assertEqual(self.request("GET", "/", host=NETWORK_HOST, password="a-new-password")[0], 200)
        self.assertFalse(self.events()["status"]["password_is_default"])

    def test_the_password_survives_a_restart(self):
        self.change("veyra", "a-new-password")
        self.stop()
        self.start()
        self.assertEqual(self.request("GET", "/", host=NETWORK_HOST, password="a-new-password")[0], 200)
        self.assertEqual(self.request("GET", "/", host=NETWORK_HOST, password="veyra")[0], 401)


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

    def test_checked_and_protected(self):
        for body in ({"enabled": "off"}, {"on": True}, [False]):
            self.assertEqual(self.request("POST", "/api/web-search", body)[0], 400)
        self.assertEqual(self.request("POST", "/api/web-search", {"enabled": False}, origin=False)[0], 403)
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


class Pages(unittest.TestCase):
    def test_pages_are_routed_by_name_and_fonts_are_served(self):
        pages = load_pages()
        self.assertIn("/", pages)
        self.assertIn("/updates.js", pages)
        self.assertNotIn("/chat", pages)
        fonts = [route for route in pages if route.startswith("/fonts/")]
        self.assertTrue(fonts)
        self.assertTrue(all(route.endswith(".woff2") for route in fonts))

    def test_the_web_search_switch_saves_without_a_chat_message(self):
        web = Path(__file__).resolve().parents[1] / "web"
        html, script = (web / "chat.html").read_text(), (web / "chat.js").read_text()
        switch = re.search(r'<button id="web-search"[^>]*>', html).group(0)
        self.assertIn('role="switch"', switch)
        self.assertNotIn("data-message", switch)
        self.assertNotIn('"/search', html + script)
        self.assertIn('fetch("/api/web-search"', script)

    def test_stylesheet_uses_only_bundled_fonts_with_licenses(self):
        web = Path(__file__).resolve().parents[1] / "web"
        css = (web / "chat.css").read_text()
        for name in set(re.findall(r"/fonts/([\w-]+\.woff2)", css)):
            self.assertTrue((web / "fonts" / name).is_file(), name)
        self.assertTrue((web / "fonts/OFL-Noto.txt").is_file())
        self.assertNotIn("googleapis", css)


if __name__ == "__main__":
    unittest.main()
