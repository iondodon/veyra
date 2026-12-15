import sys
from pathlib import Path
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cancellation import Cancellation, scope
from conversation import Conversation, INTRO, SETUP_HELP, STOPPED
import providers
from providers import CommandResult, ProviderError, Reply
from store import Store
from support import FakeCodeAccount, World, wait_for
from vault import Vault


class ConversationTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.world = World()
        patch = self.world.patch()
        patch.start()
        self.addCleanup(patch.stop)
        self.events = []
        self.ran = []
        self.store = Store(root / "veyra.db")
        self.vault = Vault(root / "secrets", env={})
        self.conversation = Conversation(
            post=lambda text, role="assistant", kind="message", **fields: self.events.append(
                {"text": self.vault.redact(str(text)), "role": role, "kind": kind, **fields}),
            settings=self.store, root=root, instructions="Be Veyra.",
            context=providers.Context(env={}, vault=self.vault, claude_dir=root / "claude"),
            run_command=self.run_command)
        self.addCleanup(self.cancel_sign_ins)

    def cancel_sign_ins(self):
        for attempt in list(self.conversation.sign_ins.values()):
            attempt.cancelled.set()

    def run_command(self, command, cwd):
        self.ran.append(command)
        return CommandResult(command, "output of " + command + " " + self.vault.api_key("openai") if
                             self.vault.api_key("openai") else "output of " + command, "", 0)

    def say(self, text, approval_id=None):
        self.conversation.handle(text, approval_id)

    def texts(self, kind=None):
        return [event["text"] for event in self.events if kind in (None, event["kind"])]

    def approve(self):
        self.say("Approve these commands.", self.conversation.status["approval_id"])

    def connect_api(self, name="openai"):
        self.vault.save_api_key(name, "sk-test-" + name + "-12345678")
        self.say(f"Use the {name} API.")


class FirstStart(ConversationTest):
    def test_first_start_waits_quietly_for_a_choice(self):
        # The chat page offers the services on an empty chat; nothing is posted.
        self.conversation.start()
        self.assertEqual(self.events, [])
        self.say("/start")
        self.assertEqual(self.events[-1]["kind"], "setup")
        self.assertIn("ChatGPT subscription", self.events[-1]["text"])
        self.assertIn("API key form", self.events[-1]["text"])
        self.assertEqual(self.conversation.status, {"provider": None, "model": None, "connected": False,
                                                    "sign_in_url": None, "code_shown_by": None, "pastes": None,
                                                    "approval_id": None, "approval_chat": None, "web_search": True, "auto_approve": False,
                                                    "images": None})
        self.assertEqual(self.world.logins + [p.name for p in self.world.created], [])

    def test_chat_before_choosing_points_to_setup_without_a_model(self):
        self.vault.save_api_key("openai", "sk-test-openai-12345678")
        self.conversation.start()
        self.say("Hello")
        self.assertEqual(self.events[-1], {"text": SETUP_HELP, "role": "assistant", "kind": "setup"})
        self.assertEqual(self.world.created, [], "A saved key must not imply API billing.")

    def test_sign_in_alone_offers_both_subscriptions(self):
        self.say("Sign in.")
        self.assertIn("Continue with ChatGPT, Continue with Claude or Continue with Gemini", self.texts()[-1])
        self.assertEqual(self.world.logins, [])


class Approvals(ConversationTest):
    def test_commands_wait_for_the_matching_approval_and_run_once(self):
        self.connect_api()
        self.world.replies[:] = [Reply("Let me look.", ["ls", "pwd"]), Reply("All done.", [])]
        self.say("What's here?")
        approval = self.events[-1]
        self.assertEqual(approval["kind"], "approval")
        self.assertEqual(approval["commands"], ["ls", "pwd"])
        self.assertIn("$ ls\n$ pwd", approval["text"])
        self.assertEqual(self.ran, [])
        self.say("Approve these commands.", "stale-id")
        self.assertEqual(self.ran, [])
        self.assertIn("no longer active", self.texts()[-1])
        self.approve()
        self.assertEqual(self.ran, ["ls", "pwd"])
        self.assertEqual([e["kind"] for e in self.events[-5:]], ["command", "output", "command", "output", "message"])
        self.assertEqual(self.events[-5]["text"], "$ ls")
        self.assertTrue(self.events[-4]["text"].endswith("Exit code 0."))
        self.assertEqual([r.command for r in self.world.provider.reported[0]], ["ls", "pwd"])
        self.say("Approve these commands.", approval["approval_id"])
        self.assertEqual(self.ran, ["ls", "pwd"], "An approval must never run twice.")

    def test_auto_approve_runs_each_new_request_until_turned_off(self):
        self.connect_api()
        self.assertIs(self.conversation.status["auto_approve"], False)
        self.conversation.set_auto_approve(True)
        self.assertIs(self.conversation.status["auto_approve"], True)
        self.world.replies[:] = [Reply("Let me look.", ["ls"]), Reply("And here.", ["pwd", "id"]), Reply("All done.", [])]
        self.say("What's here?")
        self.assertEqual(self.ran, ["ls", "pwd", "id"])
        self.assertEqual([[r.command for r in results] for results in self.world.provider.reported], [["ls"], ["pwd", "id"]])
        self.assertIsNone(self.conversation.status["approval_id"])
        requests = [event for event in self.events if event["kind"] == "approval"]
        self.assertEqual([event["commands"] for event in requests], [["ls"], ["pwd", "id"]])
        # Recorded like any request, marked as run by auto-approve, with nothing left to answer.
        self.assertTrue(all(event["auto"] and "approval_id" not in event for event in requests))
        self.assertEqual(self.texts()[-1], "All done.")
        self.conversation.set_auto_approve(False)
        self.world.replies[:] = [Reply("", ["rm -rf build"])]
        self.say("Clean up")
        self.assertEqual(self.ran, ["ls", "pwd", "id"])
        self.assertTrue(self.conversation.status["approval_id"])

    def test_auto_approve_leaves_a_waiting_request_to_the_owner(self):
        self.connect_api()
        self.world.replies[:] = [Reply("Let me look.", ["ls"]), Reply("Now this.", ["pwd"]), Reply("Done.", [])]
        self.say("What's here?")
        waiting = self.conversation.status["approval_id"]
        self.conversation.set_auto_approve(True)
        self.assertEqual(self.conversation.status["approval_id"], waiting)
        self.assertEqual(self.ran, [])
        self.approve()  # The owner answers that one; the next request runs at once.
        self.assertEqual(self.ran, ["ls", "pwd"])
        self.assertEqual(self.texts()[-1], "Done.")

    def test_stopping_under_auto_approve_runs_no_more(self):
        self.connect_api()
        self.conversation.set_auto_approve(True)
        self.world.replies[:] = [Reply("Running both.", ["first", "second"]), Reply("Never asked.", ["third"])]
        job = Cancellation()

        def run_command(command, cwd):
            self.ran.append(command)
            job.cancel()  # The owner stops while the first command runs.
            return CommandResult(command, "partial", "", None, stopped=True)
        self.conversation.run_command = run_command
        with scope(job):
            self.say("Do it")
        self.assertEqual(self.ran, ["first"])
        self.assertEqual(self.texts()[-1], STOPPED)
        self.assertEqual(self.world.provider.reported, [])
        self.assertIsNone(self.conversation.status["approval_id"])

    def test_denial_runs_nothing_and_forgets_the_context(self):
        self.connect_api()
        self.world.replies[:] = [Reply("", ["rm -rf build"])]
        self.say("Clean up")
        self.say("Deny these commands.", self.conversation.status["approval_id"])
        self.assertEqual(self.ran, [])
        self.assertEqual(self.texts()[-1], "Command request denied. No commands were run.")
        self.assertEqual(self.world.provider.forgotten, 1)
        self.assertIsNone(self.conversation.status["approval_id"])

    def test_new_messages_wait_while_commands_are_pending(self):
        self.connect_api()
        self.world.replies[:] = [Reply("", ["ls"])]
        self.say("List files")
        self.say("Something else")
        self.assertIn("Approve or deny the pending commands first", self.texts()[-1])
        self.assertEqual(self.world.provider.asked, ["List files"])

    def test_switching_service_cancels_the_pending_request(self):
        self.connect_api("openai")
        self.world.replies[:] = [Reply("", ["ls"])]
        self.say("List files")
        old = self.conversation.status["approval_id"]
        self.connect_api("anthropic")
        self.assertIsNone(self.conversation.status["approval_id"])
        self.say("Approve these commands.", old)
        self.assertEqual(self.ran, [])

    def test_keys_in_command_output_are_hidden_from_chat_and_model(self):
        self.connect_api()
        self.world.replies[:] = [Reply("", ["env"])]
        self.say("Show env")
        self.approve()
        key = self.vault.api_key("openai")
        self.assertNotIn(key, self.world.provider.reported[0][0].stdout)
        self.assertFalse(any(key in event["text"] for event in self.events))

    def test_an_empty_reply_is_reported(self):
        self.connect_api()
        self.world.replies[:] = [Reply("", [])]
        self.say("Hi")
        self.assertEqual(self.texts()[-1], "(No text response.)")


class ChoosingServices(ConversationTest):
    def test_api_choice_needs_a_saved_key_and_never_switches_billing(self):
        self.say("Use the OpenAI API.")
        self.assertEqual(self.events[-1]["kind"], "key_request")
        self.assertEqual(self.events[-1]["provider"], "openai")
        self.assertIsNone(self.conversation.status["provider"])
        self.connect_api()
        self.assertEqual(self.conversation.status["provider"], "openai")
        self.assertEqual(self.texts()[-1], "I'm using the OpenAI API. Model in use: gpt-5.6.")

    def test_choice_is_remembered_for_the_next_start(self):
        self.connect_api("anthropic")
        self.assertEqual(self.store.setting("provider"), "anthropic")
        self.events.clear()
        self.conversation.start()
        self.assertEqual(self.conversation.status["provider"], "anthropic")
        self.assertTrue(self.conversation.status["connected"])

    def test_a_failed_switch_keeps_the_current_service(self):
        self.connect_api("openai")
        self.vault.save_api_key("anthropic", "sk-test-anthropic-1")
        self.world.create_error = ProviderError("The Anthropic API is unavailable.")
        self.say("Use the Anthropic API.")
        self.assertEqual(self.store.setting("provider"), "openai")
        self.assertEqual(self.conversation.status["provider"], "openai")
        self.assertEqual(self.events[-1]["kind"], "error")

    def test_a_new_key_is_used_from_the_next_request(self):
        self.connect_api()
        first = self.world.provider
        self.vault.save_api_key("openai", "sk-test-rotated-12345678")
        self.say("Hello")
        self.assertIsNot(self.world.provider, first)
        self.assertEqual(self.world.provider.asked, ["Hello"])

    def test_status_and_slash_commands(self):
        self.say("What model are you using?")
        self.assertEqual(self.texts()[-1], SETUP_HELP)
        self.say("/start")
        self.assertEqual(self.texts()[-1], INTRO)
        self.say("/provider nonsense")
        self.assertIn("You can use your ChatGPT, Claude or Gemini subscription", self.texts()[-1])
        self.say("/models")
        self.assertEqual(self.texts()[-1], "Available ChatGPT models:\ngpt-plan-1\ngpt-plan-2")

    def test_pasted_keys_open_the_private_form_instead_of_the_model(self):
        self.connect_api()
        self.say("my key is sk-abcdefghijklmnop")
        self.assertEqual(self.events[-1]["kind"], "key_request")
        self.assertEqual(self.world.provider.asked, [])


class SubscriptionSignIn(ConversationTest):
    def test_chatgpt_sign_in_works_on_any_device_and_finishes_on_its_own_on_this_computer(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.assertEqual(self.store.setting("provider"), "chatgpt")
        self.assertEqual(self.conversation.status["sign_in_url"], "https://sign-in.example/chatgpt")
        self.assertEqual(self.conversation.status["pastes"], "address")
        self.assertIsNone(self.conversation.status["code_shown_by"])
        prompt = self.texts("sign_in")[-1]
        self.assertIn("in any browser, on any device", prompt)
        self.assertIn("On the computer running Veyra, sign-in then finishes on its own", prompt)
        self.assertIn("copy its address and paste it into the box below", prompt)
        self.assertFalse(self.conversation.status["connected"])
        self.world.finish["chatgpt"].set()  # The last page reached Veyra's own computer.
        wait_for(lambda: self.texts()[-1] == "I'm using your ChatGPT subscription. Model in use: gpt-plan-1.")
        self.assertTrue(self.conversation.status["connected"])
        self.assertIsNone(self.conversation.status["sign_in_url"])
        self.assertIsNone(self.conversation.status["pastes"])

    def test_chatgpt_sign_in_on_another_device_finishes_with_the_pasted_address(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        with self.assertRaisesRegex(ProviderError, "isn't a ChatGPT sign-in address"):
            self.conversation.enter_sign_in_code("http://127.0.0.1:1455/auth/callback?code=bad&state=other")
        self.conversation.enter_sign_in_code(" " + FakeCodeAccount.GOOD_ADDRESS + "\n")
        self.assertEqual(self.texts("notice"), ["Finishing ChatGPT sign-in…"])
        wait_for(lambda: self.conversation.status["connected"])
        self.assertNotIn("code=good", str(self.events), "Addresses never enter the chat log.")

    def test_a_pasted_address_goes_to_the_chatgpt_sign_in_and_a_code_to_claude(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.conversation.status["provider"] == "claude" and self.conversation.status["sign_in_url"])
        self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_ADDRESS)
        wait_for(lambda: any("Your ChatGPT subscription is connected" in text for text in self.texts()))
        self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_CODE)
        wait_for(lambda: self.conversation.status["connected"])
        self.assertEqual(self.world.codes, [FakeCodeAccount.GOOD_ADDRESS, FakeCodeAccount.GOOD_CODE])

    def test_claude_sign_in_works_on_any_device_and_finishes_with_a_pasted_code(self):
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.assertEqual(self.conversation.status["code_shown_by"], "Claude")
        self.assertEqual(self.conversation.status["pastes"], "code")
        prompts = self.texts("sign_in")
        self.assertEqual(len(prompts), 1)
        self.assertIn("in any browser, on any device", prompts[0])
        self.assertIn("Claude then shows a code: paste it into the sign-in code box below.", prompts[0])

        with self.assertRaisesRegex(ProviderError, "isn't a Claude sign-in code"):
            self.conversation.enter_sign_in_code("nonsense")
        self.assertFalse(self.conversation.status["connected"])
        self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_CODE)
        self.assertEqual(self.texts("notice"), ["Finishing Claude sign-in…"])
        # Connected is published a moment before the message says so: wait for the message.
        wait_for(lambda: self.texts()[-1] == "I'm using your Claude subscription. Model in use: sonnet.")
        self.assertTrue(self.conversation.status["connected"])
        self.assertIsNone(self.conversation.status["sign_in_url"])
        self.assertIsNone(self.conversation.status["code_shown_by"])
        self.assertNotIn("good-code", str(self.events), "Codes never enter the chat log.")

    def test_asking_again_repeats_how_to_finish_the_code_sign_in(self):
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.say("Sign in with Claude.")
        self.assertEqual(len(self.texts("sign_in")), 2)
        self.assertEqual(self.world.logins, ["claude"], "The waiting sign-in is reused.")

    def test_a_code_goes_only_to_a_sign_in_waiting_for_one(self):
        with self.assertRaisesRegex(ProviderError, "No sign-in is waiting for a code"):
            self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_CODE)
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.say("Log out.")
        with self.assertRaisesRegex(ProviderError, "No sign-in is waiting for a code"):
            self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_CODE)
        self.assertEqual(self.world.codes, [])

    def test_gemini_signs_in_with_the_code_google_shows(self):
        self.say("Use my Gemini subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.assertEqual(self.conversation.status["code_shown_by"], "Google")
        self.assertIn("Google then shows a code", self.texts("sign_in")[-1])
        self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_CODE)
        self.assertEqual(self.texts("notice"), ["Finishing Gemini sign-in…"])
        wait_for(lambda: self.texts()[-1] == "I'm using your Gemini subscription. Model in use: gemini-plan.")
        self.assertTrue(self.conversation.status["connected"])

    def test_a_missing_official_client_is_downloaded_first(self):
        original = self.world.account

        def account(name, context):
            found = original(name, context)
            found.missing_client = lambda: "Claude Code"
            return found

        self.world.account = account
        patch = self.world.patch()
        patch.start()
        self.addCleanup(patch.stop)
        self.world.link_ready.clear()
        self.say("Use my Claude subscription.")
        self.assertIn("First Veyra downloads Claude Code, the official Claude client", self.texts("sign_in")[-1])
        # Until the link exists, the page shows what Veyra is doing instead of an empty entry.
        self.assertEqual(self.conversation.sign_in_step(), "Downloading Claude Code…")
        self.world.link_ready.set()
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.assertIsNone(self.conversation.sign_in_step())

    def test_a_code_sign_in_reports_each_step_until_its_link_exists(self):
        self.world.link_ready.clear()
        self.world.steps = ["Downloading Claude Code: 48 of 112 MB", "Starting Claude sign-in…"]
        self.say("Use my ChatGPT subscription.")
        self.assertEqual(self.conversation.sign_in_step(), "Preparing ChatGPT sign-in…", "No client to download.")
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.conversation.sign_in_step() == "Starting Claude sign-in…")
        self.assertIsNone(self.conversation.status["sign_in_url"])
        self.world.steps = []
        self.say("Use my Gemini subscription.")
        self.assertEqual(self.conversation.sign_in_step(), "Preparing Gemini sign-in…", "The chosen service's step.")
        self.say("Use my Claude subscription.")
        self.assertEqual(self.conversation.sign_in_step(), "Starting Claude sign-in…")
        self.world.link_ready.set()
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.assertIsNone(self.conversation.sign_in_step())
        self.say("Log out.")
        self.assertIsNone(self.conversation.sign_in_step())

    def test_a_code_reaches_a_waiting_claude_sign_in_while_another_service_is_chosen(self):
        self.say("Use my Claude subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.connect_api()
        self.conversation.enter_sign_in_code(FakeCodeAccount.GOOD_CODE)
        wait_for(lambda: any("Your Claude subscription is connected" in text for text in self.texts()))
        self.assertEqual(self.conversation.status["provider"], "openai")

    def test_startup_prepares_sign_in_and_asking_repeats_how_to_finish_it(self):
        self.store.set_setting("provider", "chatgpt")
        self.conversation.start()
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.say("Sign in with ChatGPT.")
        self.assertIn("copy its address", self.texts("sign_in")[-1])
        self.assertEqual(self.world.logins, ["chatgpt"], "The prepared sign-in is reused.")

    def test_finishing_sign_in_does_not_override_a_later_api_choice(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.connect_api()
        self.world.finish["chatgpt"].set()
        wait_for(lambda: "Your ChatGPT subscription is connected" in self.texts()[-1])
        self.assertEqual(self.conversation.status["provider"], "openai")

    def test_failed_sign_in_is_reported_and_keeps_the_choice_waiting(self):
        self.world.login_error = "Claude sign-in timed out."
        self.say("Use my Claude subscription.")
        self.world.finish["claude"].set()
        wait_for(lambda: self.texts("error"))
        self.assertEqual(self.texts("error"), ["Claude sign-in timed out."])
        self.assertEqual(self.conversation.status["provider"], "claude")
        self.assertFalse(self.conversation.status["connected"])

    def test_logout_cancels_sign_in_and_ignores_its_late_completion(self):
        self.say("Use my ChatGPT subscription.")
        wait_for(lambda: self.conversation.status["sign_in_url"])
        self.say("Log out.")
        self.assertIsNone(self.conversation.status["provider"])
        self.assertIsNone(self.store.setting("provider"))
        self.world.finish["chatgpt"].set()
        self.assertEqual(self.events[-1]["kind"], "setup")
        self.assertFalse(self.conversation.status["connected"])
        self.assertNotIn("connected", self.texts()[-1].lower().replace("disconnected", ""))

    def test_remembered_subscription_reconnects_with_its_saved_sign_in(self):
        self.world.signed["claude"] = True
        self.store.set_setting("provider", "claude")
        self.conversation.start()
        self.assertTrue(self.conversation.status["connected"])
        self.assertEqual(self.world.logins, [])


class LoggingOut(ConversationTest):
    def test_logout_clears_choice_context_and_approval_without_a_model(self):
        self.world.signed["chatgpt"] = True
        self.say("Use my ChatGPT subscription.")
        self.world.replies[:] = [Reply("", ["ls"])]
        self.say("List")
        provider = self.world.provider
        self.say("Sign out")
        self.assertEqual(self.world.logouts, ["chatgpt"])
        self.assertEqual(self.conversation.status, {"provider": None, "model": None, "connected": False,
                                                    "sign_in_url": None, "code_shown_by": None, "pastes": None,
                                                    "approval_id": None, "approval_chat": None, "web_search": True, "auto_approve": False,
                                                    "images": None})
        self.assertEqual(self.events[-1]["kind"], "setup")
        self.assertTrue(self.events[-1]["text"].startswith("Signed out of ChatGPT."))
        self.assertEqual(provider.asked, ["List"])
        self.assertEqual(self.ran, [])

    def test_disconnecting_an_api_keeps_its_saved_key(self):
        self.connect_api()
        self.say("Disconnect")
        self.assertTrue(self.texts()[-1].startswith("Veyra is disconnected."))
        self.assertTrue(self.vault.api_key("openai"))
        self.assertEqual(self.world.logins, [])

    def test_signing_out_of_an_unused_subscription_keeps_the_api(self):
        self.connect_api()
        self.say("Log out of Claude.")
        self.assertEqual(self.world.logouts, ["claude"])
        self.assertEqual(self.conversation.status["provider"], "openai")
        self.assertIn("I'm using the OpenAI API", self.texts()[-1])

    def test_an_expired_subscription_returns_to_setup(self):
        self.world.signed["claude"] = True
        self.say("Use my Claude subscription.")
        self.world.signed["claude"] = False
        self.world.replies[:] = [ProviderError("Claude needs signing in.", sign_in_required=True)]
        self.say("Hello")
        self.assertEqual(self.events[-1]["kind"], "setup")
        self.assertTrue(self.events[-1]["text"].startswith("Claude is disconnected."))
        self.assertIsNone(self.conversation.status["provider"])

    def test_a_temporary_error_keeps_the_connection(self):
        self.world.signed["claude"] = True
        self.say("Use my Claude subscription.")
        self.world.replies[:] = [ProviderError("Claude took too long to respond. Try again.")]
        self.say("Hello")
        self.assertEqual(self.events[-1]["kind"], "error")
        self.assertTrue(self.conversation.status["connected"])


class ModelResolution(ConversationTest):
    def test_a_resolved_model_name_is_shown(self):
        self.world.signed["claude"] = True
        self.say("Use my Claude subscription.")

        def resolve(instructions, text, **options):
            self.world.provider.model = "claude-sonnet-5-5"
            return Reply("Hi!", [])
        self.world.provider.ask = resolve
        self.say("Hello")
        self.assertEqual(self.conversation.status["model"], "claude-sonnet-5-5")
        self.assertEqual(self.texts()[-2:], ["I'm using your Claude subscription. Model in use: claude-sonnet-5-5.", "Hi!"])


if __name__ == "__main__":
    unittest.main()


class WebSearch(ConversationTest):
    def test_search_is_on_by_default_for_questions_and_command_results(self):
        self.connect_api()
        self.world.replies[:] = [Reply("Let me check.", ["date"]), Reply("Done.", [])]
        self.say("What day is it?")
        self.approve()
        self.assertEqual(self.world.provider.searching, [True, True])
        self.assertIs(self.conversation.status["web_search"], True)
        self.say("Show settings.")
        self.assertTrue(self.texts()[-1].endswith("Web search is on."))

    def test_turning_search_off_is_saved_and_starts_a_new_model_conversation(self):
        self.connect_api()
        self.say("/SEARCH  off")
        self.assertIs(self.store.setting("web_search"), False)
        self.assertIs(self.conversation.status["web_search"], False)
        self.assertEqual(self.world.provider.forgotten, 1)
        self.assertTrue(self.texts()[-1].startswith("Web search is off."))
        self.assertIn("new conversation", self.texts()[-1])
        self.say("Hello")
        self.assertEqual(self.world.provider.searching, [False])
        self.say("/search")
        self.assertTrue(self.texts()[-1].startswith("Web search is off."))
        self.say("/search off")
        self.assertEqual(self.world.provider.forgotten, 1)  # Unchanged: nothing to start over.
        self.say("/search on")
        self.assertEqual((self.store.setting("web_search"), self.world.provider.forgotten), (True, 2))
        self.say("/search maybe")
        self.assertIn("/search on", self.texts()[-1])
        self.assertEqual(self.world.provider.asked, ["Hello"])  # Search commands never reach the model.

    def test_the_choice_is_remembered_after_a_restart(self):
        self.say("/search off")
        restarted = Conversation(post=lambda *args, **fields: None, settings=self.store, root=self.conversation.root,
                                 instructions="Be Veyra.", context=self.conversation.context)
        self.assertIs(restarted.status["web_search"], False)

    def test_search_can_change_before_a_service_is_chosen(self):
        self.say("/search off")
        self.assertEqual(self.texts()[-1], "Web search is off. Turn it back on in Settings or with /search on.")
        self.connect_api()
        self.say("Hello")
        self.assertEqual(self.world.provider.searching, [False])

    def test_search_waits_for_a_pending_command_request(self):
        self.connect_api()
        self.world.replies[:] = [Reply("Let me look.", ["ls"])]
        self.say("What's here?")
        self.say("/search off")
        self.assertIn("pending command request", self.texts()[-1])
        self.assertIsNot(self.store.setting("web_search"), False)
        self.assertEqual(self.world.provider.forgotten, 0)

    def test_the_settings_switch_changes_search_without_a_chat_message(self):
        self.connect_api()
        posted, forgotten = len(self.events), self.world.provider.forgotten
        self.assertIsNone(self.conversation.switch_search(False))
        self.assertIs(self.store.setting("web_search"), False)
        self.assertIs(self.conversation.status["web_search"], False)
        self.assertEqual(self.world.provider.forgotten, forgotten + 1)  # The model starts a new conversation.
        self.assertIsNone(self.conversation.switch_search(False))
        self.assertEqual(self.world.provider.forgotten, forgotten + 1)  # Unchanged: nothing to start over.
        self.assertEqual(len(self.events), posted)
        self.say("Hello")
        self.assertEqual(self.world.provider.searching, [False])

    def test_the_settings_switch_waits_for_a_pending_command_request(self):
        self.connect_api()
        self.world.replies[:] = [Reply("Let me look.", ["ls"])]
        self.say("What's here?")
        forgotten = self.world.provider.forgotten
        self.assertIn("pending command request", self.conversation.switch_search(False))
        self.assertIsNot(self.store.setting("web_search"), False)
        self.assertEqual(self.world.provider.forgotten, forgotten)
        self.assertIsNone(self.conversation.switch_search(True))  # Already on: nothing to change.

    def test_sources_travel_with_the_reply(self):
        self.connect_api()
        found = providers.web_search.Search(searches=2, failures=1, sources=[
            {"title": "Docs", "url": "https://docs.example/a"}])
        self.world.replies[:] = [Reply("Here's what I found.", [], found), Reply("", [], found),
                                 Reply("", ["date"], None)]
        self.say("Search the docs")
        self.assertEqual(self.events[-1]["text"], "Here's what I found.")
        self.assertEqual(self.events[-1]["search"], {"searches": 2, "failures": 1, "sources": [
            {"title": "Docs", "url": "https://docs.example/a"}]})
        self.say("Again")
        self.assertEqual((self.events[-1]["text"], self.events[-1]["search"]["searches"]), ("(No text response.)", 2))
        self.say("Check the date")
        self.assertEqual([event["kind"] for event in self.events[-1:]], ["approval"])
        self.assertNotIn("search", self.events[-1])


class Stopping(ConversationTest):
    def stop_inside(self, job):
        """A stand-in model request that the owner stops while it runs."""
        def ask(instructions, text, **options):
            job.cancel()
            return job.check()
        return ask

    def test_a_stopped_model_request_leaves_a_short_note(self):
        self.connect_api()
        job = Cancellation()
        self.world.provider.ask = self.stop_inside(job)
        with scope(job):
            self.say("Think for a long time")
        self.assertEqual((self.events[-1]["text"], self.events[-1]["role"]), (STOPPED, "system"))
        self.assertEqual(self.texts(kind="error"), [])

    def test_a_service_error_caused_by_stopping_reads_as_stopped(self):
        self.connect_api()
        job = Cancellation()

        def ask(instructions, text, **options):
            job.cancel()
            raise ProviderError("Connection to OpenAI was interrupted. Try again later.")
        self.world.provider.ask = ask
        with scope(job):
            self.say("Hello")
        self.assertEqual(self.texts()[-1], STOPPED)
        self.assertEqual(self.texts(kind="error"), [])

    def test_stopping_between_commands_runs_no_more_and_tells_the_model_nothing(self):
        self.connect_api()
        self.world.replies[:] = [Reply("Running both.", ["first", "second"])]
        self.say("Do it")
        job = Cancellation()

        def run_command(command, cwd):
            job.cancel()  # The owner stops while the first command runs.
            return CommandResult(command, "partial", "", None, stopped=True)
        self.conversation.run_command = run_command
        with scope(job):
            self.approve()
        self.assertEqual([event["text"] for event in self.events[-3:]],
                         ["$ first", "partial\nStopped before it finished.", STOPPED])
        self.assertEqual(self.world.provider.reported, [])
        self.assertIsNone(self.conversation.status["approval_id"])

    def test_a_request_stopped_before_it_starts_does_nothing(self):
        self.connect_api()
        job = Cancellation()
        job.cancel()
        with scope(job):
            self.say("Hello")
        self.assertEqual(self.world.provider.asked, [])
        self.assertEqual(self.texts()[-1], STOPPED)
