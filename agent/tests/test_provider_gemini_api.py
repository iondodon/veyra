import unittest

from test_provider_support import Network, context, temp_vault

import providers
from providers import CommandResult, ProviderError, http
from providers.gemini_api import DECLINED, URL

KEY = "AIzaSyFixtureFixtureFixtureFixture12345"
ENDPOINT = URL.format(model="gemini-4-hydrogen")


def answer(*parts, finish="STOP", grounding=None, **fields):
    candidate = {"content": {"role": "model", "parts": list(parts)}, "finishReason": finish}
    if grounding:
        candidate["groundingMetadata"] = grounding
    return 200, {"candidates": [candidate], "responseId": "r1", "modelVersion": "gemini-4-hydrogen", **fields}


def text(value, **fields):
    return {"text": value, **fields}


def call(commands, call_id="fc_1", name="shell", signature="sig-1"):
    part = {"functionCall": {"name": name, "id": call_id, "args": {"commands": commands}}}
    if signature:
        part["thoughtSignature"] = signature
    return part


def ran(command, stdout=""):
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=0)


class GeminiAPITests(unittest.TestCase):
    def setUp(self):
        self.vault = temp_vault(self, env={"GEMINI_API_KEY": KEY})

    def provider(self, env=None):
        return providers.create("gemini_api", context(self.vault, env))

    def test_a_request_carries_the_shell_function_and_no_search_unless_asked(self):
        network = Network(answer(text("Hi."))).install(self)
        provider = self.provider()
        self.assertEqual((provider.name, provider.model), ("gemini_api", "gemini-4-hydrogen"))
        reply = provider.ask("Be Veyra.", "Hello")
        self.assertEqual((reply.text, reply.commands, reply.search), ("Hi.", [], None))
        seen = network.requests("POST", ENDPOINT)[0]
        self.assertEqual(seen.headers["x-goog-api-key"], KEY)
        self.assertNotIn(KEY, seen.url)
        self.assertIsNone(seen.timeout)  # A reply takes as long as it needs.
        body = seen.json()
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "Be Veyra."}]})
        self.assertEqual(body["contents"], [{"role": "user", "parts": [{"text": "Hello"}]}])
        self.assertEqual([list(tool) for tool in body["tools"]], [["functionDeclarations"]])
        self.assertEqual(body["tools"][0]["functionDeclarations"][0]["name"], "shell")
        self.assertIs(body["store"], False)
        self.assertNotIn("toolConfig", body)

    def test_commands_round_trip_with_the_model_turn_replayed_exactly(self):
        thought = text("", thought=True, thoughtSignature="sig-0")
        network = Network(answer(thought, text("Checking."), call(["uname -r", "df -h"])),
                          answer(text("All good."))).install(self)
        provider = self.provider()
        reply = provider.ask("Be Veyra.", "Check the system")
        self.assertEqual((reply.text, reply.commands), ("Checking.", ["uname -r", "df -h"]))
        reply = provider.report("Be Veyra.", [ran("uname -r", "7.3"), ran("df -h", "fine")])
        self.assertEqual(reply.text, "All good.")
        contents = network.seen[1].json()["contents"]
        self.assertEqual(contents[1], {"role": "model", "parts": [thought, text("Checking."), call(["uname -r", "df -h"])]})
        response = contents[2]["parts"][0]["functionResponse"]
        self.assertEqual((contents[2]["role"], response["name"], response["id"]), ("user", "shell", "fc_1"))
        self.assertEqual([result["stdout"] for result in response["response"]["results"]], ["7.3", "fine"])
        self.assertEqual(len(provider._history), 4)

    def test_google_search_is_reported_with_its_sources_and_suggestions(self):
        grounding = {"webSearchQueries": ["latest linux kernel", "kernel.org stable"],
                     "groundingChunks": [{"web": {"uri": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc",
                                                  "title": "kernel.org"}},
                                         {"web": {"uri": "javascript:alert(1)", "title": "bad"}}],
                     "searchEntryPoint": {"renderedContent": "<style>...</style>"}}
        network = Network(answer(text("Kernel 7.3.8."), grounding=grounding)).install(self)
        reply = self.provider().ask("Be Veyra.", "Latest kernel?", web_search=True)
        body = network.seen[0].json()
        self.assertEqual(body["tools"][1], {"googleSearch": {}})
        self.assertEqual(body["toolConfig"], {"includeServerSideToolInvocations": True})
        self.assertEqual(reply.search.event(), {
            "searches": 2, "failures": 0,
            "sources": [{"title": "kernel.org", "url": "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"}],
            "suggestions": ["latest linux kernel", "kernel.org stable"]})

    def test_a_blocked_request_is_declined_and_not_remembered(self):
        Network((200, {"promptFeedback": {"blockReason": "SAFETY"}}),
                answer(text(""), finish="PROHIBITED_CONTENT"), answer(text("Fine."))).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("Be Veyra.", "Bad").text, DECLINED)
        self.assertEqual(provider.ask("Be Veyra.", "Bad again").text, DECLINED)
        self.assertEqual(provider._history, [])
        self.assertEqual(provider.ask("Be Veyra.", "Fine").text, "Fine.")

    def test_a_long_reply_continues_in_the_same_turn(self):
        network = Network(answer(text("Part one, "), finish="CONTINUATION", continuationToken="token-1"),
                          answer(text("part two."))).install(self)
        provider = self.provider()
        self.assertEqual(provider.ask("Be Veyra.", "Long").text, "Part one, part two.")
        self.assertEqual(network.seen[1].json()["continuationToken"], "token-1")
        self.assertEqual(provider._history[-1], {"role": "model", "parts": [text("Part one, "), text("part two.")]})

    def test_a_reply_continues_as_often_as_it_needs(self):
        parts = [answer(text(f"{n} "), finish="CONTINUATION", continuationToken=f"token-{n}") for n in range(12)]
        network = Network(*parts, answer(text("end."))).install(self)
        reply = self.provider().ask("Be Veyra.", "Very long")
        self.assertEqual(reply.text, "".join(f"{n} " for n in range(12)) + "end.")
        self.assertEqual(len(network.seen), 13)

    def test_invalid_calls_and_errors_are_plain(self):
        Network(answer(call(["ls"], name="python"))).install(self)
        with self.assertRaisesRegex(ProviderError, "unknown local tool"):
            self.provider().ask("Be Veyra.", "x")
        Network(answer(call([]))).install(self)
        with self.assertRaisesRegex(ProviderError, "invalid shell commands"):
            self.provider().ask("Be Veyra.", "x")
        Network(answer(text(""), finish="MISSING_THOUGHT_SIGNATURE")).install(self)
        with self.assertRaisesRegex(ProviderError, "MISSING_THOUGHT_SIGNATURE"):
            self.provider().ask("Be Veyra.", "x")
        bad_key = (400, {"error": {"code": 400, "status": "INVALID_ARGUMENT", "message": "API key not valid.",
                                   "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                                "reason": "API_KEY_INVALID"}]}})
        Network(bad_key).install(self)
        with self.assertRaisesRegex(ProviderError, "didn't accept the API key.*API_KEY_INVALID"):
            self.provider().ask("Be Veyra.", "x")
        busy = (429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})
        Network(busy, busy, busy).install(self)
        with self.assertRaisesRegex(ProviderError, "rate limit or quota"):
            self.provider().ask("Be Veyra.", "x")
        Network((402, {"error": {"code": 402, "status": "RESOURCE_EXHAUSTED"}})).install(self)
        with self.assertRaisesRegex(ProviderError, "prepaid credits"):
            self.provider().ask("Be Veyra.", "x")
        Network(http.Unreachable(), http.Unreachable(), http.Unreachable()).install(self)
        with self.assertRaisesRegex(ProviderError, "Couldn't reach the Gemini API"):
            self.provider().ask("Be Veyra.", "x")

    def test_a_key_and_a_safe_model_name_are_required(self):
        with self.assertRaisesRegex(ProviderError, "Add a Gemini API key"):
            providers.create("gemini_api", context(temp_vault(self)))
        self.assertEqual(self.provider({"GEMINI_MODEL": "gemini-4-neon"}).model, "gemini-4-neon")
        with self.assertRaisesRegex(ProviderError, "isn't a Gemini model name"):
            self.provider({"GEMINI_MODEL": "../../other?key=x"})

    def test_images_go_before_the_question_as_inline_data(self):
        network = Network(answer(text("A cat"))).install(self)
        self.provider().ask("Rules", "", images=[("image/png", "iVBORw0K")])
        parts = network.requests("POST", ENDPOINT)[0].json()["contents"][-1]["parts"]
        self.assertEqual(parts, [{"inlineData": {"mimeType": "image/png", "data": "iVBORw0K"}}])

    def test_the_model_list_keeps_gemini_chat_models(self):
        listed = {"models": [
            {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent", "countTokens"]},
            {"name": "models/gemini-embedding-2", "supportedGenerationMethods": ["embedContent"]},
            {"name": "models/gemini-4-hydrogen-tts", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/imagen-5", "supportedGenerationMethods": ["predict"]},
            {"name": "models/gemini-4-helium", "supportedGenerationMethods": ["generateContent"]}]}
        network = Network(routes={"GET https://generativelanguage.googleapis.com/v1beta/models": (200, listed)}).install(self)
        self.assertEqual(self.provider().models(), ["gemini-4-hydrogen", "gemini-4-helium"])
        self.assertEqual(network.seen[0].headers["x-goog-api-key"], KEY)


if __name__ == "__main__":
    unittest.main()
