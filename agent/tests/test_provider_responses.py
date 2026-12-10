import json
import unittest

from test_provider_support import Network, context, sse, temp_vault

import providers
from providers import CommandResult, ProviderError, http
from providers.chatgpt import ISSUER, RESOURCE, SCOPES, token_record
from providers.responses import ChatGPTPlan, OpenAIAPI, URL

MODELS_URL = RESOURCE + "/models"
CATALOG = {"models": [{"slug": "plan-model", "display_name": "Plan Model", "visibility": "list"},
                      {"slug": "hidden-model", "visibility": "hide"},
                      {"slug": "other-model", "visibility": "list"}]}
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque-reasoning",
             "status": None}


def response(response_id="resp_1", output=None, status="completed"):
    return {"id": response_id, "object": "response", "created_at": 1, "status": status,
            "model": "plan-model", "output": output or [], "error": None}


def message(text, item_id="msg_1"):
    return {"type": "message", "id": item_id, "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def shell_call(namespace="veyra", **changes):
    item = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "shell",
            "arguments": '{"commands":["pwd"]}', "status": "completed", **changes}
    if namespace:
        item["namespace"] = namespace
    return item


def completed(*output, response_id="resp_1"):
    return 200, sse({"type": "response.completed", "response": response(response_id, list(output))})


def stream(*events):
    return 200, sse(*events)


def ran(command, stdout="", exit_code=0):
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=exit_code)


class ChatGPTPlanTests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self, env={"OPENAI_API_KEY": "sk-paid-api-key"})
        profile = {"client_id": "oaiapp_test", "issuer": ISSUER, "subject": "user", "email": "owner@example.test",
                   **token_record({"access_token": "subscription-token", "refresh_token": "refresh",
                                   "expires_in": 3600, "token_type": "Bearer", "scope": SCOPES})}
        self.vault.put("chatgpt", {"host_id": "urn:uuid:host", "active_client_id": "oaiapp_test",
                                   "profiles": {"oaiapp_test": profile}})
        self.context = context(self.vault, {"OPENAI_ORG_ID": "paid-org", "OPENAI_PROJECT_ID": "paid-project"})

    def network(self, *answers):
        return Network(*answers, routes={f"GET {MODELS_URL}": (200, CATALOG)}).install(self)

    def provider(self, model=None):
        env = {**self.context.env, **({"CHATGPT_MODEL": model} if model else {})}
        return providers.create("chatgpt", context(self.vault, env))

    def bodies(self, network):
        return [seen.json() for seen in network.requests("POST", URL)]

    def test_the_model_list_is_the_plans_own(self):
        self.network()
        self.assertEqual(self.provider().models(), ["plan-model", "other-model"])

    def test_default_uses_account_catalog_and_explicit_model_must_be_listed(self):
        self.network()
        self.assertEqual(self.provider().model, "plan-model")
        self.assertEqual(self.provider("other-model").model, "other-model")
        for unavailable in ("api-only-model", "hidden-model"):
            with self.assertRaisesRegex(ProviderError, "CHATGPT_MODEL"):
                self.provider(unavailable)

    def test_stream_replays_history_and_sends_command_results(self):
        network = self.network(
            completed(REASONING, shell_call()),
            completed(message("Done"), response_id="resp_2"),
            completed(message("Yes"), response_id="resp_3"),
        )
        provider = self.provider()
        first = provider.ask("Be helpful", "Where am I?")
        self.assertEqual((first.text, first.commands), ("", ["pwd"]))
        second = provider.report("Be helpful", [ran("pwd", "/workspace\n")])
        self.assertEqual((second.text, second.commands), ("Done", []))
        self.assertEqual(provider.ask("Be helpful", "Remember that?").text, "Yes")
        requests = network.requests("POST", URL)
        bodies = self.bodies(network)
        for seen, body in zip(requests, bodies):
            self.assertEqual(seen.headers["authorization"], "Bearer subscription-token")
            self.assertEqual(seen.headers["accept"], "text/event-stream")
            self.assertNotIn("openai-organization", seen.headers)
            self.assertNotIn("openai-project", seen.headers)
            self.assertEqual(body["model"], "plan-model")
            self.assertEqual(body["instructions"], "Be helpful")
            self.assertIs(body["store"], False)
            self.assertIs(body["stream"], True)
            self.assertEqual(body["include"], ["reasoning.encrypted_content"])
            self.assertNotIn("previous_response_id", body)
            self.assertNotIn("max_output_tokens", body)
        tool = bodies[0]["tools"][0]
        self.assertEqual((tool["type"], tool["name"]), ("namespace", "veyra"))
        self.assertEqual(tool["tools"][0]["name"], "shell")
        self.assertIs(tool["tools"][0]["strict"], True)
        self.assertEqual(bodies[0]["input"], [{"role": "user", "content": "Where am I?"}])
        # Reasoning is replayed verbatim, minus null fields, and results follow their call.
        self.assertEqual(bodies[1]["input"][1], {"type": "reasoning", "id": "rs_1", "summary": [],
                                                 "encrypted_content": "opaque-reasoning"})
        self.assertEqual(bodies[1]["input"][2]["namespace"], "veyra")
        result = bodies[1]["input"][-1]
        self.assertEqual((result["type"], result["call_id"]), ("function_call_output", "call_1"))
        self.assertEqual(json.loads(result["output"]), [{"command": "pwd", "stdout": "/workspace\n", "stderr": "",
                                                         "outcome": {"type": "exit", "exit_code": 0}}])
        self.assertEqual(bodies[2]["input"][-2]["content"][0]["text"], "Done")
        self.assertEqual(bodies[2]["input"][-1], {"role": "user", "content": "Remember that?"})

    def test_limit_after_streaming_does_not_return_partial_text_or_remember_failure(self):
        network = self.network(
            completed(message("Good")),
            stream({"type": "response.output_text.delta", "delta": "partial", "item_id": "msg_2",
                    "content_index": 0, "output_index": 0},
                   {"type": "response.failed", "response": {
                       **response("resp_failed", status="failed"),
                       "error": {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}}}),
            completed(message("Recovered"), response_id="resp_3"),
        )
        provider = self.provider()
        provider.ask("", "hello")
        with self.assertRaisesRegex(ProviderError, "Settings → Usage") as raised:
            provider.ask("", "failing turn")
        self.assertNotIn("partial", str(raised.exception))
        provider.ask("", "retry")
        last = self.bodies(network)[-1]["input"]
        self.assertNotIn("failing turn", json.dumps(last))
        self.assertEqual([item.get("content") for item in last if item.get("role") == "user"], ["hello", "retry"])
        self.assertEqual(len(network.requests("POST", URL)), 3)  # No automatic paid retry or fallback.

    def test_finalized_stream_items_survive_empty_terminal_output_and_replay(self):
        reply = {**message("Hello"), "phase": "final_answer"}
        network = self.network(
            stream({"type": "response.output_item.done", "output_index": 0, "item": REASONING},
                   {"type": "response.output_item.done", "output_index": 1, "item": reply},
                   {"type": "response.completed", "response": response()}),
            completed(message("Remembered")),
        )
        provider = self.provider()
        self.assertEqual(provider.ask("", "hello").text, "Hello")
        provider.ask("", "remember?")
        history = self.bodies(network)[1]["input"]
        self.assertEqual(history[1]["encrypted_content"], "opaque-reasoning")
        self.assertEqual(history[2]["phase"], "final_answer")
        self.assertEqual(history[2]["content"][0]["text"], "Hello")
        self.assertEqual(len(history), 4)

    def test_terminal_output_merges_with_finished_items_without_duplicates(self):
        network = self.network(
            stream({"type": "response.output_item.done", "output_index": 0, "item": REASONING},
                   {"type": "response.completed", "response": response(output=[REASONING, message("Hi")])}),
            completed(message("Again")),
        )
        provider = self.provider()
        self.assertEqual(provider.ask("", "hello").text, "Hi")
        provider.ask("", "again")
        history = self.bodies(network)[1]["input"]
        self.assertEqual([item.get("type") or item.get("role") for item in history],
                         ["user", "reasoning", "message", "user"])

    def test_streamed_tool_call_is_used_and_failed_completion_never_proposes_commands(self):
        failed = {"type": "response.failed", "response": {
            **response(status="failed"), "error": {"code": "subscription_sharing_usage_limit_exceeded"}}}
        for terminal in ({"type": "response.completed", "response": response()}, failed):
            with self.subTest(terminal=terminal["type"]):
                self.network(stream({"type": "response.output_item.done", "output_index": 0, "item": shell_call()},
                                    terminal))
                provider = self.provider()
                if terminal is failed:
                    with self.assertRaises(ProviderError):
                        provider.ask("", "where?")
                    with self.assertRaises(ProviderError):
                        provider.report("", [ran("pwd")])
                else:
                    self.assertEqual(provider.ask("", "where?").commands, ["pwd"])

    def test_text_events_are_collected_without_duplicate_deltas_or_done_text(self):
        network = self.network(
            stream({"type": "response.output_text.delta", "delta": "Hello", "output_index": 0, "content_index": 0},
                   {"type": "response.output_text.delta", "delta": " world", "output_index": 0, "content_index": 0},
                   {"type": "response.output_text.done", "text": "Hello world", "output_index": 0, "content_index": 0},
                   {"type": "response.completed", "response": response()}),
            completed(message("Next")),
        )
        provider = self.provider()
        shown = []
        with providers.streaming(shown.append):
            self.assertEqual(provider.ask("", "hello").text, "Hello world")
        self.assertEqual(shown, ["Hello", " world"])  # each piece once, as it was written
        provider.ask("", "next")
        self.assertEqual(self.bodies(network)[1]["input"][1], {"role": "assistant", "content": "Hello world"})

    def test_http_errors_keep_status_code_and_request_id(self):
        self.network((403, {"error": {"code": "subscription_sharing_user_not_eligible", "message": "body text"}},
                      {"x-request-id": "req_test"}))
        provider = self.provider()
        with self.assertRaisesRegex(ProviderError, "HTTP 403.*req_test") as raised:
            provider.ask("", "hello")
        self.assertNotIn("body text", str(raised.exception))
        self.assertFalse(raised.exception.sign_in_required)

    def test_unauthorized_or_invalid_user_needs_sign_in(self):
        for answer in ((401, {"error": {"code": "invalid_token"}}),
                       (403, {"error": {"code": "subscription_sharing_invalid_user"}})):
            with self.subTest(answer=answer):
                self.network(answer)
                with self.assertRaises(ProviderError) as raised:
                    self.provider().ask("", "hello")
                self.assertTrue(raised.exception.sign_in_required)

    def test_incomplete_interrupted_unreadable_and_error_streams_never_succeed(self):
        for answer in (
            stream(),
            stream({"type": "response.incomplete", "response": {**response(), "status": "incomplete"}}),
            stream({"type": "error", "code": "bad_request", "message": "bad", "param": None}),
            stream({"type": "response.completed", "response": response(status="in_progress")}),
            (200, b"data: {not json}\n\n"),
            http.Unreachable(),
            (200, b'data: {"type": "response.output_text.delta", "delta": "cut'),
        ):
            with self.subTest(answer=answer):
                self.network(answer)
                provider = self.provider()
                with self.assertRaises(ProviderError):
                    provider.ask("", "hello")
                self.assertEqual(provider._history, [])

    def test_completed_reply_without_message_or_commands_is_an_error(self):
        self.network(completed(REASONING))
        with self.assertRaisesRegex(ProviderError, "without a message"):
            self.provider().ask("", "hello")

    def test_unknown_tool_or_invalid_commands_never_become_commands(self):
        for change in ({"name": "delete"}, {"namespace": "other"}, {"namespace": None}, {"arguments": "not-json"},
                       {"arguments": "[]"}, {"arguments": '{"commands":[7]}'}, {"arguments": '{"commands":[]}'},
                       {"arguments": '{"commands":[""]}'}, {"call_id": None}):
            with self.subTest(change=change):
                namespace = change.pop("namespace", "veyra")
                self.network(completed(message("I'll run it"), shell_call(namespace=namespace, **change)))
                provider = self.provider()
                with self.assertRaises(ProviderError):
                    provider.ask("", "hello")
                with self.assertRaises(ProviderError):
                    provider.report("", [ran("pwd")])
        self.network(completed({"type": "custom_tool_call", "id": "ct_1", "call_id": "c", "name": "x", "input": ""}))
        with self.assertRaisesRegex(ProviderError, "unknown local tool"):
            self.provider().ask("", "hello")

    def test_web_search_is_a_hosted_tool_whose_calls_and_citations_are_reported(self):
        cited = message("Python 3.14 is current, per python.org.")
        cited["content"][0]["annotations"] = [
            {"type": "url_citation", "start_index": 0, "end_index": 10, "url": "https://www.python.org/downloads/",
             "title": "Download Python"},
            {"type": "url_citation", "start_index": 11, "end_index": 20, "url": "https://www.python.org/downloads/",
             "title": "Duplicate"},
            {"type": "url_citation", "start_index": 0, "end_index": 1, "url": "file:///etc/passwd", "title": "Local"},
            {"type": "file_citation", "file_id": "f", "filename": "notes.txt"}]
        search_call = {"type": "web_search_call", "id": "ws_1", "status": "completed",
                       "action": {"type": "search", "query": "latest python"}}
        failed_call = {"type": "web_search_call", "id": "ws_2", "status": "failed", "action": {"type": "search"}}
        network = self.network(completed(REASONING, search_call, failed_call, cited),
                               completed(message("Plain"), response_id="resp_2"))
        provider = self.provider()
        answer = provider.ask("", "Latest Python?", web_search=True)
        self.assertEqual(answer.text, "Python 3.14 is current, per python.org.")
        self.assertEqual((answer.search.searches, answer.search.failures), (1, 1))
        self.assertEqual(answer.search.sources, [{"title": "Download Python", "url": "https://www.python.org/downloads/"}])
        self.assertIsNone(provider.ask("", "Thanks", web_search=True).search)
        first, second = self.bodies(network)
        # Hosted search sits beside the namespace; it is never a local tool.
        self.assertEqual(first["tools"][-1], {"type": "web_search"})
        self.assertEqual(first["tools"][0]["type"], "namespace")
        # The search calls are replayed as they came back (null fields are always dropped).
        reasoning = {key: value for key, value in REASONING.items() if value is not None}
        self.assertEqual(second["input"][1:4], [reasoning, search_call, failed_call])

    def test_search_is_off_unless_asked(self):
        network = self.network(completed(message("Hi")))
        self.provider().ask("", "Hello")
        self.assertNotIn({"type": "web_search"}, self.bodies(network)[0]["tools"])

    def test_refreshed_token_is_used_for_the_next_request(self):
        network = self.network(completed(message("One")), completed(message("Two")))
        provider = self.provider()
        provider.ask("", "one")
        profiles = self.vault.get("chatgpt")
        profiles["profiles"]["oaiapp_test"]["access_token"] = "rotated-token"
        self.vault.put("chatgpt", profiles)
        provider.ask("", "two")
        self.assertEqual(network.requests("POST", URL)[1].headers["authorization"], "Bearer rotated-token")


class OpenAIAPITests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self)
        self.vault.save_api_key("openai", "sk-saved-openai-key")

    def provider(self, env=None):
        return providers.create("openai", context(self.vault, env))

    def test_api_key_bearer_plain_function_tool_and_stateless_stream(self):
        network = Network(completed(message("Checking"), shell_call(namespace=None)),
                          completed(message("Done"))).install(self)
        provider = self.provider({"OPENAI_ORG_ID": "org-1", "OPENAI_PROJECT_ID": "proj-1"})
        self.assertIsInstance(provider, OpenAIAPI)
        reply = provider.ask("Rules", "Where?")
        self.assertEqual((reply.text, reply.commands), ("Checking", ["pwd"]))
        provider.report("Rules", [ran("pwd", "/repo")])
        first, second = network.seen
        self.assertEqual(first.url, "https://api.openai.com/v1/responses")
        self.assertEqual(first.headers["authorization"], "Bearer sk-saved-openai-key")
        self.assertEqual((first.headers["openai-organization"], first.headers["openai-project"]), ("org-1", "proj-1"))
        body = first.json()
        self.assertEqual(body["model"], "gpt-5.6")
        self.assertEqual(body["tools"], [{
            "type": "function", "name": "shell", "strict": True, "description": body["tools"][0]["description"],
            "parameters": {"type": "object", "properties": {"commands": {"type": "array", "items": {"type": "string"}}},
                           "required": ["commands"], "additionalProperties": False}}])
        self.assertEqual((body["store"], body["stream"], body["include"]), (False, True, ["reasoning.encrypted_content"]))
        self.assertNotIn("previous_response_id", body)
        result = second.json()["input"][-1]
        self.assertEqual(json.loads(result["output"])[0]["stdout"], "/repo")

    def test_web_search_is_offered_after_the_shell_function(self):
        network = Network(completed({"type": "web_search_call", "id": "ws_1", "status": "completed"},
                                    message("Found it"))).install(self)
        answer = self.provider().ask("Rules", "Search", web_search=True)
        self.assertEqual((answer.text, answer.search.searches, answer.search.sources), ("Found it", 1, []))
        tools = network.seen[0].json()["tools"]
        self.assertEqual([tool.get("name", tool["type"]) for tool in tools], ["shell", "web_search"])

    def test_model_override_and_namespaced_calls_are_rejected(self):
        network = Network(completed(shell_call(namespace="veyra"))).install(self)
        provider = self.provider({"OPENAI_MODEL": "gpt-test"})
        with self.assertRaisesRegex(ProviderError, "unknown local tool"):
            provider.ask("", "hi")
        self.assertEqual(network.seen[0].json()["model"], "gpt-test")

    def test_transient_failures_are_retried_before_the_stream_starts(self):
        network = Network((500, {"error": {"type": "server_error"}}), http.Unreachable(),
                          completed(message("OK"))).install(self)
        self.assertEqual(self.provider().ask("", "hi").text, "OK")
        self.assertEqual(len(network.seen), 3)
        self.assertEqual(len(network.slept), 2)

    def test_errors_name_status_and_code_but_not_the_body(self):
        Network((401, {"error": {"code": "invalid_api_key", "message": "Incorrect API key sk-saved..."}},
                 {"x-request-id": "req_1"})).install(self)
        with self.assertRaisesRegex(ProviderError, "HTTP 401, invalid_api_key, request req_1") as raised:
            self.provider().ask("", "hi")
        self.assertNotIn("sk-saved", str(raised.exception))
        self.assertFalse(raised.exception.sign_in_required)

    def test_key_removed_after_creation_stops_requests(self):
        network = Network().install(self)
        provider = self.provider()
        self.vault.put("api_keys", {})
        with self.assertRaisesRegex(ProviderError, "OpenAI API key"):
            provider.ask("", "hi")
        self.assertEqual(network.seen, [])

    def test_stream_error_event_is_reported(self):
        Network(stream({"type": "response.failed", "response": {**response(status="failed"),
                                                                 "error": {"code": "server_error"}}})).install(self)
        with self.assertRaisesRegex(ProviderError, "server_error"):
            self.provider().ask("", "hi")

    def test_images_go_before_the_question_as_data_addresses(self):
        network = Network(completed(message("A cat"))).install(self)
        self.provider().ask("Rules", "What is it?", images=[("image/png", "iVBORw0K")])
        content = network.seen[0].json()["input"][-1]["content"]
        self.assertEqual(content, [{"type": "input_image", "image_url": "data:image/png;base64,iVBORw0K"},
                                   {"type": "input_text", "text": "What is it?"}])

    def test_the_model_list_keeps_chat_models_newest_first(self):
        listed = {"data": [{"id": "gpt-5.5", "created": 1}, {"id": "gpt-5.6", "created": 3},
                           {"id": "o4-mini", "created": 2}, {"id": "gpt-5.6-realtime", "created": 4},
                           {"id": "text-embedding-3-large", "created": 5}, {"id": "gpt-5.6-2026-08-01", "created": 6},
                           {"id": "dall-e-3", "created": 7}]}
        network = Network(routes={"GET https://api.openai.com/v1/models": (200, listed)}).install(self)
        self.assertEqual(self.provider().models(), ["gpt-5.6", "o4-mini", "gpt-5.5"])
        self.assertEqual(network.seen[0].headers["authorization"], "Bearer sk-saved-openai-key")


class ChatGPTPlanUnitTests(unittest.TestCase):
    def test_plan_tools_keep_the_veyra_namespace(self):
        self.assertEqual(ChatGPTPlan.tools[0]["type"], "namespace")
        self.assertEqual(ChatGPTPlan.namespace, "veyra")
        self.assertEqual(ChatGPTPlan.retries, 0)


if __name__ == "__main__":
    unittest.main()
