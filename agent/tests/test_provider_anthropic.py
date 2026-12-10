import json
import unittest

from test_provider_support import FakeResponse, Network, context, temp_vault

import providers
from providers import CommandResult, ProviderError, http
from providers.anthropic_api import CURRENT_MAX_TOKENS, FALLBACK_BETA, URL

KEY = "sk-ant-test-key-123"
MODELS = "https://api.anthropic.com/v1/models/"
MODEL_MAX = 64000  # what the fake Models API reports, unlike any number Veyra knows


class Service(Network):
    """The Anthropic API: the Models API answers by itself (``models`` records it); every other
    request as Network answers it."""

    def __init__(self, *answers, max_tokens=MODEL_MAX, **kwargs):
        super().__init__(*answers, **kwargs)
        self.models, self.max_tokens = [], max_tokens

    def __call__(self, request, timeout):
        if not request.full_url.startswith(MODELS):
            return super().__call__(request, timeout)
        self.models.append(request.full_url[len(MODELS):])
        if isinstance(self.max_tokens, BaseException):
            raise self.max_tokens
        return FakeResponse(200, {"id": request.full_url[len(MODELS):], "max_tokens": self.max_tokens})


def message(*content, stop_reason="end_turn", message_id="msg_1", stop_details=None):
    """The API's reply, streamed as the API streams it: each block opens empty and grows."""
    reply = {"id": message_id, "type": "message", "role": "assistant", "model": "claude-opus-5-5",
             "content": [], "stop_reason": None, "stop_details": None,
             "usage": {"input_tokens": 10, "output_tokens": 1}}
    events = [{"type": "message_start", "message": reply}, {"type": "ping"}]
    for index, block in enumerate(content):
        events += streamed(index, block)
    events += [{"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_details": stop_details},
                "usage": {"output_tokens": 5}},
               {"type": "message_stop"}]
    return 200, stream(*events), {"content-type": "text/event-stream"}


def stream(*events):
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


def streamed(index, block):
    def delta(**fields):
        return {"type": "content_block_delta", "index": index, "delta": fields}
    kind, deltas = block["type"], []
    if kind == "text":
        start = {"type": "text", "text": ""}
        deltas += [delta(type="citations_delta", citation=citation) for citation in block.get("citations", [])]
        half = len(block["text"]) // 2
        deltas += [delta(type="text_delta", text=block["text"][:half]), delta(type="text_delta", text=block["text"][half:])]
    elif kind == "thinking":
        start = {"type": "thinking", "thinking": "", "signature": ""}
        deltas += [delta(type="thinking_delta", thinking=block["thinking"]),
                   delta(type="signature_delta", signature=block["signature"])]
    elif kind in ("tool_use", "server_tool_use"):
        start = {**block, "input": {}}
        data = json.dumps(block["input"])
        deltas += [delta(type="input_json_delta", partial_json=data[:3]),
                   delta(type="input_json_delta", partial_json=data[3:])]
    else:  # search results and fallback switches arrive whole
        start = block
    return [{"type": "content_block_start", "index": index, "content_block": start}, *deltas,
            {"type": "content_block_stop", "index": index}]


def text(value):
    return {"type": "text", "text": value}


def tool_use(commands, block_id="tu_1", name="shell"):
    return {"type": "tool_use", "id": block_id, "name": name, "input": {"commands": commands}}


THINKING = {"type": "thinking", "thinking": "", "signature": "opaque-signature"}


def ran(command, stdout=""):
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=0)


class AnthropicAPITests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self, env={"ANTHROPIC_API_KEY": KEY})

    def provider(self, env=None):
        return providers.create("anthropic", context(self.vault, env))

    def test_conversation_round_trip_with_tool_results(self):
        network = Service(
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
        # No output limit of Veyra's own: the model's maximum, asked of the Models API once.
        self.assertEqual((body["model"], body["max_tokens"], body["system"]), ("claude-opus-5-5", MODEL_MAX, "sys prompt"))
        self.assertEqual(network.models, ["claude-opus-5-5"])
        self.assertEqual(second_request.json()["max_tokens"], MODEL_MAX)
        # Streamed, with no time limit: a long reply takes as long as it needs.
        self.assertIs(body["stream"], True)
        self.assertEqual(first_request.headers["accept"], "text/event-stream")
        self.assertIsNone(first_request.timeout)
        self.assertEqual(body["fallbacks"], "default")
        self.assertEqual(body["messages"], [{"role": "user", "content": "list files"}])
        for absent in ("temperature", "top_p", "top_k", "thinking"):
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
        network = Service(message(text("hi"))).install(self)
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
        network = Service(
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
        self.assertEqual(first["tools"][1], {"type": "web_search_20260209", "name": "web_search"})  # no use limit
        # Resuming sends the paused turn back as it came, with no extra user message.
        self.assertEqual(resumed["messages"], [{"role": "user", "content": "Latest Python?"},
                                               {"role": "assistant", "content": [search, results, text("Searching. ")]}])
        # The history keeps the whole turn as one assistant message, followed by the command results.
        self.assertEqual([m["role"] for m in reported["messages"]], ["user", "assistant", "user"])
        self.assertEqual(reported["messages"][1]["content"],
                         [search, results, text("Searching. "), cited, tool_use(["python3 --version"])])

    def test_search_version_follows_the_model_and_search_is_off_unless_asked(self):
        network = Service(message(text("a")), message(text("b"))).install(self)
        self.provider({"ANTHROPIC_MODEL": "claude-haiku-4-5"}).ask("", "hi", web_search=True)
        self.provider().ask("", "hi")
        older, plain = (seen.json()["tools"] for seen in network.seen)
        self.assertEqual(older[1]["type"], "web_search_20250305")
        self.assertEqual([tool["name"] for tool in plain], ["shell"])

    def test_failed_searches_are_reported_and_long_searches_resume_until_done(self):
        failed = {"type": "web_search_tool_result", "tool_use_id": "srvtoolu_1",
                  "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"}}
        Service(message(failed, text("Search is unavailable right now."))).install(self)
        answer = self.provider().ask("", "news?", web_search=True)
        self.assertEqual((answer.search.searches, answer.search.failures, answer.search.sources), (0, 1, []))
        network = Service(*[message(text("."), stop_reason="pause_turn")] * 12, message(text("done"))).install(self)
        self.assertEqual(self.provider().ask("", "news?", web_search=True).text, "." * 12 + "done")
        self.assertEqual(len(network.seen), 13)

    def test_parallel_tool_calls_get_results_in_one_turn(self):
        network = Service(
            message(tool_use(["ls"], "tu_1"), tool_use(["id", "pwd"], "tu_2"), stop_reason="tool_use"),
            message(text("ok")),
        ).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("", "go").commands, ["ls", "id", "pwd"])
        provider.report("", [ran("ls"), ran("id"), ran("pwd")])
        results = network.seen[1].json()["messages"][2]["content"]
        self.assertEqual([r["tool_use_id"] for r in results], ["tu_1", "tu_2"])
        self.assertEqual([[c["command"] for c in json.loads(r["content"])] for r in results], [["ls"], ["id", "pwd"]])

    def test_text_is_shown_as_it_is_written(self):
        Service(message(THINKING, text("Hello there"))).install(self)
        shown = []
        with providers.streaming(shown.append):
            self.assertEqual(self.provider().ask("", "hi").text, "Hello there")
        self.assertEqual(shown, ["Hello", " there"])

    def test_thinking_blocks_carry_no_chat_text(self):
        Service(message(THINKING, text("Done"))).install(self)
        self.assertEqual(self.provider().ask("", "hi").text, "Done")

    def test_fallbacks_only_for_models_that_offer_them(self):
        for model, offered in (("claude-opus-5-5", True), ("claude-opus-5", True), ("claude-fable-5-2", True),
                               ("claude-sonnet-5-5", True), ("claude-sonnet-5", False), ("claude-haiku-5-5", False),
                               ("claude-opus-4-8", False)):
            with self.subTest(model=model):
                network = Service(message(text("hi"))).install(self)
                self.provider({"ANTHROPIC_MODEL": model}).ask("", "hi")
                seen = network.seen[0]
                self.assertEqual(seen.json()["model"], model)
                self.assertEqual("fallbacks" in seen.json(), offered)
                self.assertEqual("anthropic-beta" in seen.headers, offered)

    def test_refusal_is_explained_and_never_remembered(self):
        network = Service(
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
        network = Service(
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
                Service(message(text("Running."), block, stop_reason="tool_use")).install(self)
                provider = self.provider()
                with self.assertRaises(ProviderError):
                    provider.ask("", "go")
                self.assertEqual(provider._history, [])

    def test_cut_off_command_request_is_never_returned(self):
        Service(message(text("Running"), tool_use(["make"]), stop_reason="max_tokens")).install(self)
        provider = self.provider()
        with self.assertRaisesRegex(ProviderError, "cut off"):
            provider.ask("", "build")
        with self.assertRaises(ProviderError):
            provider.report("", [ran("make")])

    def test_empty_reply_keeps_the_history_valid(self):
        network = Service(message(), message(text("ok"))).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("", "first").text, "")
        provider.ask("", "second")
        self.assertEqual(network.seen[1].json()["messages"],
                         [{"role": "user", "content": "first"}, {"role": "user", "content": "second"}])

    def test_errors_name_status_and_type_but_not_the_body(self):
        network = Service((400, {"type": "error", "error": {"type": "invalid_request_error", "message": "secret detail"},
                                 "request_id": "req_body"}, {"request-id": "req_header"})).install(self)
        provider = self.provider()
        with self.assertRaisesRegex(ProviderError, r"HTTP 400, invalid_request_error, request req_header") as raised:
            provider.ask("", "hi")
        self.assertNotIn("secret detail", str(raised.exception))
        self.assertEqual(provider._history, [])
        self.assertEqual(len(network.seen), 1)

    def test_overload_and_connection_failures_are_retried(self):
        network = Service((529, {"type": "error", "error": {"type": "overloaded_error"}}, {"retry-after": "3"}),
                          http.Unreachable(), message(text("ok"))).install(self)
        self.assertEqual(self.provider().ask("", "hi").text, "ok")
        self.assertEqual(len(network.seen), 3)
        self.assertEqual(network.slept[0], 3)

    def test_persistent_failures_end_with_a_plain_error(self):
        Service(http.Unreachable(), http.Unreachable(), http.Unreachable()).install(self)
        with self.assertRaisesRegex(ProviderError, "Couldn't reach the Anthropic API"):
            self.provider().ask("", "hi")
        Service(*[(529, {"error": {"type": "overloaded_error"}})] * 3).install(self)
        with self.assertRaisesRegex(ProviderError, "HTTP 529, overloaded_error"):
            self.provider().ask("", "hi")

    def test_unreadable_or_unfinished_streams_are_errors(self):
        start = {"type": "message_start", "message": {"id": "m", "content": []}}
        opened = {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t",
                                                                                "name": "shell", "input": {}}}
        broken_json = {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": "{"}}
        for body in ("not json", {"content": "text"}, "data: [1]\n\n", stream(start),
                     stream(start, opened, broken_json, {"type": "content_block_stop", "index": 0}),
                     stream(start, {"type": "content_block_delta", "index": 3, "delta": {"type": "text_delta"}})):
            with self.subTest(body=body):
                Service((200, body)).install(self)
                provider = self.provider()
                with self.assertRaisesRegex(ProviderError, "unreadable"):
                    provider.ask("", "hi")
                self.assertEqual(provider._history, [])

    def test_an_error_in_the_middle_of_a_stream_names_its_type(self):
        events = stream({"type": "message_start", "message": {"id": "m", "content": []}},
                        {"type": "error", "error": {"type": "overloaded_error", "message": "secret detail"}})
        Service((200, events, {"request-id": "req_1"})).install(self)
        with self.assertRaisesRegex(ProviderError, "overloaded_error, request req_1") as raised:
            self.provider().ask("", "hi")
        self.assertNotIn("secret detail", str(raised.exception))

    def test_output_maximum_is_each_models_own_and_asked_again_until_known(self):
        network = Service(message(text("a")), message(text("b")), message(text("c")),
                          max_tokens=http.Unreachable()).install(self)
        provider = self.provider({"ANTHROPIC_MODEL": "claude-haiku-4-5"})
        provider.ask("", "one")
        self.assertEqual(network.seen[0].json()["max_tokens"], CURRENT_MAX_TOKENS)
        network.max_tokens = 64000
        provider.ask("", "two")
        provider.ask("", "three")
        self.assertEqual([seen.json()["max_tokens"] for seen in network.seen[1:]], [64000, 64000])
        # Three tries while the Models API can't be reached, then one answer that is kept.
        self.assertEqual(network.models, ["claude-haiku-4-5"] * 4)

    def test_key_is_required(self):
        vault = temp_vault(self)
        with self.assertRaisesRegex(ProviderError, "Anthropic API key"):
            providers.create("anthropic", context(vault))

    def test_images_go_before_the_question_as_base64_blocks(self):
        network = Service(message(text("A cat"))).install(self)
        self.provider().ask("Rules", "What is it?", images=[("image/jpeg", "/9j/4AAQ")])
        content = network.requests("POST", URL)[0].json()["messages"][-1]["content"]
        self.assertEqual(content, [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "/9j/4AAQ"}},
                                   {"type": "text", "text": "What is it?"}])

    def test_the_model_list_is_the_apis_own(self):
        listed = {"data": [{"id": "claude-opus-5-5"}, {"id": "claude-sonnet-5-5"}]}
        Service(routes={"GET https://api.anthropic.com/v1/models": (200, listed)}).install(self)
        self.assertEqual(self.provider().models(), ["claude-opus-5-5", "claude-sonnet-5-5"])


if __name__ == "__main__":
    unittest.main()
