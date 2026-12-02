import json
import unittest

from test_provider_support import Network, context, temp_vault

import providers
from providers import CommandResult, ProviderError, http
from providers.anthropic_api import FALLBACK_BETA, URL

KEY = "sk-ant-test-key-123"


def message(*content, stop_reason="end_turn", message_id="msg_1", **fields):
    return 200, {"id": message_id, "type": "message", "role": "assistant", "model": "claude-opus-5-5",
                 "content": list(content), "stop_reason": stop_reason, "stop_details": None,
                 "usage": {"input_tokens": 10, "output_tokens": 5}, **fields}


def text(value):
    return {"type": "text", "text": value}


def tool_use(commands, block_id="tu_1", name="shell"):
    return {"type": "tool_use", "id": block_id, "name": name, "input": {"commands": commands}}


THINKING = {"type": "thinking", "thinking": "", "signature": "opaque-signature"}


def ran(command, stdout=""):
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=0, timed_out_after=None)


class AnthropicAPITests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self, env={"ANTHROPIC_API_KEY": KEY})

    def provider(self, env=None):
        return providers.create("anthropic", context(self.vault, env))

    def test_conversation_round_trip_with_tool_results(self):
        network = Network(
            message(THINKING, text("Listing."), tool_use(["ls", "pwd"]), stop_reason="tool_use"),
            message(text("done"), message_id="msg_2"),
            message(text("sure"), message_id="msg_3"),
        ).install(self)
        provider = self.provider()
        first = provider.ask("sys prompt", "list files")
        self.assertEqual((first.text, first.commands), ("Listing.", ["ls", "pwd"]))
        second = provider.report("sys prompt", [ran("ls", "a b c"), ran("pwd", "/repo")])
        self.assertEqual((second.text, second.commands), ("done", []))
        provider.ask("sys prompt", "thanks")
        first_request, second_request, third_request = network.seen
        self.assertEqual(first_request.url, URL)
        self.assertEqual(first_request.headers["x-api-key"], KEY)
        self.assertEqual(first_request.headers["anthropic-version"], "2026-10-21")
        self.assertEqual(first_request.headers["anthropic-beta"], FALLBACK_BETA)
        body = first_request.json()
        self.assertEqual((body["model"], body["max_tokens"], body["system"]), ("claude-opus-5-5", 16000, "sys prompt"))
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(body["messages"], [{"role": "user", "content": "list files"}])
        for absent in ("temperature", "top_p", "top_k", "thinking", "stream"):
            self.assertNotIn(absent, body)
        # The continuation replays the user turn, the assistant blocks verbatim (thinking included),
        # and every command's result in one tool_result turn.
        messages = second_request.json()["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user"])
        self.assertEqual(messages[1]["content"], [THINKING, text("Listing."), tool_use(["ls", "pwd"])])
        result = messages[2]["content"][0]
        self.assertEqual((result["type"], result["tool_use_id"]), ("tool_result", "tu_1"))
        self.assertEqual(json.loads(result["content"]), [
            {"command": "ls", "stdout": "a b c", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}},
            {"command": "pwd", "stdout": "/repo", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}},
        ])
        self.assertEqual([m["role"] for m in third_request.json()["messages"]],
                         ["user", "assistant", "user", "assistant", "user"])

    def test_shell_tool_is_the_strict_commands_tool(self):
        network = Network(message(text("hi"))).install(self)
        self.provider().ask("", "hi")
        (tool,) = network.seen[0].json()["tools"]
        self.assertEqual(tool["name"], "shell")
        self.assertIs(tool["strict"], True)
        self.assertEqual(tool["input_schema"]["required"], ["commands"])
        self.assertIs(tool["input_schema"]["additionalProperties"], False)
        self.assertEqual(tool["input_schema"]["properties"]["commands"]["items"], {"type": "string"})

    def test_web_search_resumes_paused_turns_and_reports_its_sources(self):
        search = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search", "input": {"query": "python"}}
        results = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1", "content": [
            {"type": "web_search_result", "url": "https://docs.example/a", "title": "Docs A", "encrypted_content": "e1"},
            {"type": "web_search_result", "url": "https://news.example/b", "title": "News B", "encrypted_content": "e2"}]}
        cited = {"type": "text", "text": "Python 3.14 is current.", "citations": [
            {"type": "web_search_result_location", "url": "https://news.example/b", "title": "News B",
             "cited_text": "3.14", "encrypted_index": "i"}]}
        network = Network(
            message(search, results, text("Searching. "), stop_reason="pause_turn"),
            message(cited, tool_use(["python3 --version"]), stop_reason="tool_use", message_id="msg_2"),
            message(text("Matches."), message_id="msg_3"),
        ).install(self)
        provider = self.provider()
        answer = provider.ask("", "Latest Python?", web_search=True)
        self.assertEqual((answer.text, answer.commands), ("Searching. Python 3.14 is current.", ["python3 --version"]))
        self.assertEqual((answer.search.searches, answer.search.failures), (1, 0))
        # The cited page comes first, then the rest of what the search returned.
        self.assertEqual([source["url"] for source in answer.search.sources],
                         ["https://news.example/b", "https://docs.example/a"])
        self.assertEqual(provider.report("", [ran("python3 --version")], web_search=True).text, "Matches.")
        first, resumed, reported = (seen.json() for seen in network.seen)
        self.assertEqual(first["tools"][1], {"type": "web_search_20260209", "name": "web_search", "max_uses": 5})
        # Resuming sends the paused turn back as it came, with no extra user message.
        self.assertEqual(resumed["messages"], [{"role": "user", "content": "Latest Python?"},
                                               {"role": "assistant", "content": [search, results, text("Searching. ")]}])
        # The history keeps the whole turn as one assistant message, followed by the command results.
        self.assertEqual([m["role"] for m in reported["messages"]], ["user", "assistant", "user"])
        self.assertEqual(reported["messages"][1]["content"],
                         [search, results, text("Searching. "), cited, tool_use(["python3 --version"])])

    def test_search_version_follows_the_model_and_search_is_off_unless_asked(self):
        network = Network(message(text("a")), message(text("b"))).install(self)
        self.provider({"ANTHROPIC_MODEL": "claude-haiku-4-5"}).ask("", "hi", web_search=True)
        self.provider().ask("", "hi")
        older, plain = (seen.json()["tools"] for seen in network.seen)
        self.assertEqual(older[1]["type"], "web_search_20250305")
        self.assertEqual([tool["name"] for tool in plain], ["shell"])

    def test_failed_searches_and_endless_pauses_are_reported(self):
        failed = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
                  "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"}}
        Network(message(failed, text("Search is unavailable right now."))).install(self)
        answer = self.provider().ask("", "news?", web_search=True)
        self.assertEqual((answer.search.searches, answer.search.failures, answer.search.sources), (0, 1, []))
        Network(*[message(text("."), stop_reason="pause_turn")] * 5).install(self)
        provider = self.provider()
        with self.assertRaisesRegex(ProviderError, "ran too long"):
            provider.ask("", "news?", web_search=True)
        self.assertEqual(provider._history, [])

    def test_parallel_tool_calls_get_results_in_one_turn(self):
        network = Network(
            message(tool_use(["ls"], "tu_1"), tool_use(["id", "pwd"], "tu_2"), stop_reason="tool_use"),
            message(text("ok")),
        ).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("", "go").commands, ["ls", "id", "pwd"])
        provider.report("", [ran("ls"), ran("id"), ran("pwd")])
        results = network.seen[1].json()["messages"][2]["content"]
        self.assertEqual([r["tool_use_id"] for r in results], ["tu_1", "tu_2"])
        self.assertEqual([[c["command"] for c in json.loads(r["content"])] for r in results], [["ls"], ["id", "pwd"]])

    def test_thinking_blocks_carry_no_chat_text(self):
        Network(message(THINKING, text("Done"))).install(self)
        self.assertEqual(self.provider().ask("", "hi").text, "Done")

    def test_fallbacks_only_for_models_that_offer_them(self):
        for model, offered in (("claude-opus-5-5", True), ("claude-opus-5", True), ("claude-fable-5-2", True),
                               ("claude-sonnet-5-5", True), ("claude-sonnet-5", False), ("claude-haiku-5-5", False),
                               ("claude-opus-4-8", False)):
            with self.subTest(model=model):
                network = Network(message(text("hi"))).install(self)
                self.provider({"ANTHROPIC_MODEL": model}).ask("", "hi")
                seen = network.seen[0]
                self.assertEqual(seen.json()["model"], model)
                self.assertEqual("fallbacks" in seen.json(), offered)
                self.assertEqual("anthropic-beta" in seen.headers, offered)

    def test_refusal_is_explained_and_never_remembered(self):
        network = Network(
            message(text("hi")),
            message(stop_reason="refusal", stop_details={"type": "refusal", "category": "cyber",
                                                         "explanation": "This looks like malware."}),
            message(text("partial"), tool_use(["rm -rf /"]), stop_reason="refusal", stop_details=None),
            message(text("ok")),
        ).install(self)
        provider = self.provider()
        provider.ask("", "hello")
        declined = provider.ask("", "declined request")
        self.assertEqual((declined.text, declined.commands),
                         ("The model declined this request. This looks like malware.", []))
        declined = provider.ask("", "another")
        self.assertEqual((declined.text, declined.commands), ("The model declined this request.", []))
        provider.ask("", "next")
        messages = network.seen[3].json()["messages"]
        self.assertEqual([m["content"] if m["role"] == "user" else "reply" for m in messages],
                         ["hello", "reply", "next"])

    def test_fallback_turn_echoes_only_text_before_the_switch(self):
        switch = {"type": "fallback", "from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-4-8"}}
        network = Network(
            message(THINKING, text("Start "), tool_use(["early"], "tu_0"), switch, THINKING, text("rest"),
                    tool_use(["pwd"], "tu_1"), stop_reason="tool_use"),
            message(text("done")),
        ).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("", "go").commands, ["pwd"])
        provider.report("", [ran("pwd")])
        replayed = network.seen[1].json()["messages"][1]["content"]
        self.assertEqual(replayed, [text("Start "), switch, THINKING, text("rest"), tool_use(["pwd"], "tu_1")])

    def test_unknown_tool_or_invalid_commands_never_become_commands(self):
        for block in (tool_use(["ls"], name="delete"), tool_use([]), tool_use([""]), tool_use([7]),
                      {"type": "tool_use", "id": "tu", "name": "shell", "input": {}},
                      {"type": "tool_use", "id": None, "name": "shell", "input": {"commands": ["ls"]}}):
            with self.subTest(block=block):
                Network(message(text("Running."), block, stop_reason="tool_use")).install(self)
                provider = self.provider()
                with self.assertRaises(ProviderError):
                    provider.ask("", "go")
                self.assertEqual(provider._history, [])

    def test_cut_off_command_request_is_never_returned(self):
        Network(message(text("Running"), tool_use(["make"]), stop_reason="max_tokens")).install(self)
        provider = self.provider()
        with self.assertRaisesRegex(ProviderError, "cut off"):
            provider.ask("", "build")
        with self.assertRaises(ProviderError):
            provider.report("", [ran("make")])

    def test_empty_reply_keeps_the_history_valid(self):
        network = Network(message(), message(text("ok"))).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("", "first").text, "")
        provider.ask("", "second")
        self.assertEqual(network.seen[1].json()["messages"],
                         [{"role": "user", "content": "first"}, {"role": "user", "content": "second"}])

    def test_errors_name_status_and_type_but_not_the_body(self):
        network = Network((400, {"type": "error", "error": {"type": "invalid_request_error", "message": "secret detail"},
                                 "request_id": "req_body"}, {"request-id": "req_header"})).install(self)
        provider = self.provider()
        with self.assertRaisesRegex(ProviderError, r"HTTP 400, invalid_request_error, request req_header") as raised:
            provider.ask("", "hi")
        self.assertNotIn("secret detail", str(raised.exception))
        self.assertEqual(provider._history, [])
        self.assertEqual(len(network.seen), 1)

    def test_overload_and_connection_failures_are_retried(self):
        network = Network((529, {"type": "error", "error": {"type": "overloaded_error"}}, {"retry-after": "3"}),
                          http.Unreachable(), message(text("ok"))).install(self)
        self.assertEqual(self.provider().ask("", "hi").text, "ok")
        self.assertEqual(len(network.seen), 3)
        self.assertEqual(network.slept[0], 3)

    def test_persistent_failures_end_with_a_plain_error(self):
        Network(http.Unreachable(), http.Unreachable(), http.Unreachable()).install(self)
        with self.assertRaisesRegex(ProviderError, "Couldn't reach the Anthropic API"):
            self.provider().ask("", "hi")
        Network(*[(529, {"error": {"type": "overloaded_error"}})] * 3).install(self)
        with self.assertRaisesRegex(ProviderError, "HTTP 529, overloaded_error"):
            self.provider().ask("", "hi")

    def test_unreadable_reply_is_an_error(self):
        for body in ("not json", {"content": "text"}, {"content": ["block"]}):
            with self.subTest(body=body):
                Network((200, body)).install(self)
                with self.assertRaisesRegex(ProviderError, "unreadable"):
                    self.provider().ask("", "hi")

    def test_key_is_required(self):
        vault = temp_vault(self)
        with self.assertRaisesRegex(ProviderError, "Anthropic API key"):
            providers.create("anthropic", context(vault))


if __name__ == "__main__":
    unittest.main()
