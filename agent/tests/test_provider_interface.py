import unittest

from test_provider_support import context, temp_dir, temp_vault

import providers
from providers import CommandResult, Context, Conversation, ProviderError, Turn, Call
from providers.chatgpt import ChatGPTAccount
from providers.web_search import Search


class ChoiceTests(unittest.TestCase):
    def test_choice_parsing_is_forgiving_about_case_and_spacing(self):
        self.assertEqual(providers.parse_choice("openai"), "openai")
        self.assertEqual(providers.parse_choice(" Anthropic "), "anthropic")
        self.assertEqual(providers.parse_choice("CHATGPT\n"), "chatgpt")

    def test_only_known_services_parse(self):
        for junk in ("bard", "", None, 7, "openai anthropic", "OpenAI API", "claude subscription", "gemini api"):
            self.assertIsNone(providers.parse_choice(junk))

    def test_names_labels_and_subscriptions_agree(self):
        self.assertEqual(providers.NAMES, ("chatgpt", "claude", "gemini_plan", "openai", "anthropic", "gemini_api"))
        self.assertEqual(set(providers.LABELS), set(providers.NAMES))
        self.assertEqual(providers.SUBSCRIPTIONS, ("chatgpt", "claude", "gemini_plan"))


class CreateTests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self, env={"OPENAI_API_KEY": "sk-env-openai-key", "ANTHROPIC_API_KEY": "sk-env-ant-key"})

    def test_available_keys_do_not_imply_a_choice(self):
        for missing in (None, "", "bard", "gemini_api"):
            with self.assertRaises(ProviderError):
                providers.create(missing, context(self.vault))

    def test_each_api_requires_its_own_key(self):
        vault = temp_vault(self)
        vault.save_api_key("openai", "sk-saved-openai-key")
        with self.assertRaisesRegex(ProviderError, "Anthropic API key"):
            providers.create("anthropic", context(vault))
        self.assertTrue(providers.signed_in("openai", context(vault)))
        self.assertFalse(providers.signed_in("anthropic", context(vault)))
        vault = temp_vault(self, env={"ANTHROPIC_API_KEY": "sk-env-ant-key"})
        with self.assertRaisesRegex(ProviderError, "OpenAI API key"):
            providers.create("openai", context(vault))

    def test_apis_build_with_saved_or_exported_keys_and_default_models(self):
        openai = providers.create("openai", context(self.vault))
        self.assertEqual((openai.name, openai.model), ("openai", "gpt-5.6"))
        anthropic = providers.create(" Anthropic ", context(self.vault))
        self.assertEqual((anthropic.name, anthropic.model), ("anthropic", "claude-opus-5-5"))

    def test_model_overrides_come_from_the_environment(self):
        env = {"OPENAI_MODEL": "gpt-test", "ANTHROPIC_MODEL": "claude-test"}
        self.assertEqual(providers.create("openai", context(self.vault, env)).model, "gpt-test")
        self.assertEqual(providers.create("anthropic", context(self.vault, env)).model, "claude-test")

    def test_account_is_only_for_subscriptions(self):
        self.assertIsInstance(providers.account("chatgpt", context(self.vault)), ChatGPTAccount)
        for name in ("openai", "anthropic", "gemini_api", "bard", None):
            with self.assertRaises(ProviderError):
                providers.account(name, context(self.vault))
        with self.assertRaisesRegex(ProviderError, "isn't set up"):
            providers.account("gemini_plan", context(self.vault))  # No private folder for the CLI.

    def test_unknown_names_are_never_signed_in(self):
        for name in ("bard", "gemini", "antigravity", "gemini_api", None, ""):
            self.assertFalse(providers.signed_in(name, context(self.vault)))

    def test_missing_official_clients_mean_not_signed_in(self):
        home = temp_dir(self)
        env = {"HOME": str(home), "PATH": str(home)}
        ready = Context(env=env, vault=self.vault, claude_dir=home / "claude", gemini_dir=home / "gemini",
                        tools_dir=home / "tools")
        for name, client in (("claude", "Claude Code"), ("gemini_plan", "The Antigravity CLI")):
            self.assertFalse(providers.signed_in(name, ready))
            with self.assertRaisesRegex(ProviderError, client + " isn't installed yet") as raised:
                providers.create(name, ready)
            self.assertTrue(raised.exception.sign_in_required)
        self.assertFalse((home / "tools").exists(), "Nothing downloads before a sign-in.")

    def test_chatgpt_without_a_sign_in_never_uses_the_api_key(self):
        with self.assertRaises(ProviderError) as raised:
            providers.create("chatgpt", context(self.vault))
        self.assertTrue(raised.exception.sign_in_required)
        self.assertFalse(providers.signed_in("chatgpt", context(self.vault)))


class Scripted(Conversation):
    """A provider whose replies come from a list; records what each request carried."""

    name = "scripted"
    model = "scripted-model"

    def __init__(self, *turns):
        super().__init__()
        self.turns = list(turns)
        self.sent = []
        self.searching = []

    def _user_turns(self, text):
        return [("user", text)]

    def _result_turns(self, calls, results):
        return [("results", [(call.id, outputs) for call, outputs in zip(calls, results)])]

    def _send(self, instructions, history, web_search):
        self.sent.append(list(history))
        self.searching.append(web_search)
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return turn


def exited(command, code=0):
    return CommandResult(command=command, stdout="out", stderr="err", exit_code=code)


class ConversationTests(unittest.TestCase):
    def test_commands_wait_for_results_and_results_follow_their_call(self):
        provider = Scripted(
            Turn([("assistant", "plan")], "Checking.", [Call("c1", ["pwd", "ls"]), Call("c2", ["id"])]),
            Turn([("assistant", "done")], "Done.", []),
        )
        reply = provider.ask("rules", "Where?")
        self.assertEqual((reply.text, reply.commands), ("Checking.", ["pwd", "ls", "id"]))
        stopped = CommandResult(command="id", stdout="", stderr="", exit_code=None, stopped=True)
        reply = provider.report("rules", [exited("pwd"), exited("ls", 2), stopped])
        self.assertEqual((reply.text, reply.commands), ("Done.", []))
        self.assertEqual(provider.sent[1], [
            ("user", "Where?"), ("assistant", "plan"),
            ("results", [
                ("c1", [{"command": "pwd", "stdout": "out", "stderr": "err", "outcome": {"type": "exit", "exit_code": 0}},
                        {"command": "ls", "stdout": "out", "stderr": "err", "outcome": {"type": "exit", "exit_code": 2}}]),
                ("c2", [{"command": "id", "stdout": "", "stderr": "", "outcome": {"type": "stopped"}}]),
            ]),
        ])

    def test_report_needs_a_reply_with_commands(self):
        provider = Scripted(Turn([("assistant", "hi")], "Hi", []))
        with self.assertRaises(ProviderError):
            provider.report("rules", [])
        provider.ask("rules", "Hello")
        with self.assertRaises(ProviderError):
            provider.report("rules", [exited("pwd")])
        self.assertEqual(len(provider.sent), 1)

    def test_results_must_match_the_proposed_commands(self):
        provider = Scripted(Turn([("assistant", "plan")], "", [Call("c1", ["pwd", "ls"])]))
        provider.ask("rules", "Where?")
        for results in ([], [exited("pwd")], [exited("pwd"), exited("ls"), exited("id")]):
            with self.assertRaises(ProviderError):
                provider.report("rules", results)
        self.assertEqual(len(provider.sent), 1)

    def test_failed_request_changes_nothing(self):
        provider = Scripted(
            Turn([("assistant", "hi")], "Hi", []),
            ProviderError("offline"),
            Turn([("assistant", "again")], "Again", []),
        )
        provider.ask("rules", "Hello")
        with self.assertRaises(ProviderError):
            provider.ask("rules", "Failing turn")
        provider.ask("rules", "Retry")
        self.assertEqual(provider.sent[2], [("user", "Hello"), ("assistant", "hi"), ("user", "Retry")])

    def test_failed_report_keeps_the_commands_waiting(self):
        provider = Scripted(
            Turn([("assistant", "plan")], "", [Call("c1", ["pwd"])]),
            ProviderError("offline"),
            Turn([("assistant", "done")], "Done", []),
        )
        provider.ask("rules", "Where?")
        with self.assertRaises(ProviderError):
            provider.report("rules", [exited("pwd")])
        self.assertEqual(provider.report("rules", [exited("pwd")]).text, "Done")

    def test_asking_again_abandons_unreported_commands(self):
        provider = Scripted(
            Turn([("assistant", "plan")], "", [Call("c1", ["rm -rf build"])]),
            Turn([("assistant", "ok")], "OK", []),
        )
        provider.ask("rules", "Clean up")
        provider.ask("rules", "Never mind")
        # The unanswered tool call never reaches the model; the history stays valid.
        self.assertEqual(provider.sent[1], [("user", "Clean up"), ("user", "Never mind")])
        with self.assertRaises(ProviderError):
            provider.report("rules", [exited("rm -rf build")])

    def test_declined_request_is_not_remembered(self):
        provider = Scripted(
            Turn([("assistant", "hi")], "Hi", []),
            Turn([], "The model declined this request.", [], keep=False),
            Turn([("assistant", "ok")], "OK", []),
        )
        provider.ask("rules", "Hello")
        self.assertEqual(provider.ask("rules", "Something declined").commands, [])
        provider.ask("rules", "Next")
        self.assertEqual(provider.sent[2], [("user", "Hello"), ("assistant", "hi"), ("user", "Next")])

    def test_forget_drops_history_and_waiting_commands(self):
        provider = Scripted(
            Turn([("assistant", "plan")], "", [Call("c1", ["pwd"])]),
            Turn([("assistant", "fresh")], "Fresh", []),
        )
        provider.ask("rules", "Where?")
        provider.forget()
        with self.assertRaises(ProviderError):
            provider.report("rules", [exited("pwd")])
        provider.ask("rules", "Start over")
        self.assertEqual(provider.sent[1], [("user", "Start over")])

    def test_search_is_offered_only_when_asked_and_reported_only_when_it_ran(self):
        found = Search(searches=1, sources=[{"title": "Docs", "url": "https://docs.example/"}])
        provider = Scripted(
            Turn([("assistant", "plan")], "Checking", [Call("c1", ["date"])], search=Search()),
            Turn([("assistant", "done")], "Done", [], search=found),
        )
        first = provider.ask("rules", "What changed?", web_search=True)
        self.assertIsNone(first.search)  # A search summary with nothing in it is no search.
        second = provider.report("rules", [exited("date")], web_search=True)
        self.assertIs(second.search, found)
        self.assertEqual(provider.searching, [True, True])
        provider = Scripted(Turn([("assistant", "hi")], "Hi", []))
        provider.ask("rules", "Hello")
        self.assertEqual(provider.searching, [False])


class ErrorTests(unittest.TestCase):
    def test_provider_error_carries_sign_in_flag(self):
        self.assertFalse(ProviderError("x").sign_in_required)
        self.assertTrue(ProviderError("x", sign_in_required=True).sign_in_required)

    def test_api_errors_show_only_safe_codes(self):
        error = providers.api_error("The OpenAI API", "bad code <script>", 400, "req_1")
        self.assertIn("HTTP 400", str(error))
        self.assertIn("unknown", str(error))
        self.assertIn("req_1", str(error))
        self.assertNotIn("<script>", str(error))
        self.assertIn("API key", str(providers.api_error("The Anthropic API", "authentication_error", 401)))



class SearchTests(unittest.TestCase):
    def test_every_source_and_suggestion_is_kept_whole(self):
        found = Search(searches=1)
        title, long_address = "A title " * 60, "https://example.com/" + "a" * 5000
        for n in range(50):
            found.add(f"https://example.com/{n}", title)
        found.add(long_address)
        found.add("javascript:alert(1)")  # still only plain web addresses
        for n in range(8):
            found.suggest(f"query {n} " + "q" * 300)
        self.assertEqual(len(found.sources), 51)
        self.assertEqual(found.sources[0]["title"], title.strip())
        self.assertEqual(found.sources[-1]["url"], long_address)
        self.assertEqual(len(found.suggestions), 8)
        self.assertTrue(found.suggestions[0].endswith("q" * 300))


if __name__ == "__main__":
    unittest.main()
