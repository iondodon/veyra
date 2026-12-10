"""The Gemini API (generateContent), billed to the saved or exported GEMINI_API_KEY.

The API is stateless: every request carries the whole conversation, and each model turn is sent
back exactly as it arrived, with its thought signatures and Google Search steps, as Google
requires. Web search is Grounding with Google Search, which Google bills per search query; its
Search suggestions are shown with the reply, as Google's terms require.
"""

import re

from vault import VaultError

from . import Call, Conversation, ProviderError, Turn, api_error, http, valid_commands, web_search

URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
DEFAULT_MODEL = "gemini-4-hydrogen"
MODEL_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")
MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000"
NOT_CHAT = re.compile(r"embedding|tts|image|live|audio|aqa")
DECLINED = "Gemini declined this request."
BLOCKED = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "IMAGE_SAFETY"}
FAILED = {"MALFORMED_FUNCTION_CALL", "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS", "MISSING_THOUGHT_SIGNATURE",
          "MALFORMED_RESPONSE"}

SHELL = {
    "name": "shell",
    "description": (
        "Run shell commands on this local computer. The owner reviews and approves them first. "
        "Commands run sequentially, each in a fresh non-interactive shell, so state such as the "
        "working directory or environment variables does not persist between commands."
    ),
    "parametersJsonSchema": {
        "type": "object",
        "properties": {"commands": {"type": "array", "items": {"type": "string"},
                                    "description": "Shell commands to execute in order"}},
        "required": ["commands"],
    },
}


class GeminiAPI(Conversation):
    name = "gemini_api"

    def __init__(self, vault, env):
        super().__init__()
        self._vault = vault
        model = env.get("GEMINI_MODEL") or DEFAULT_MODEL
        if not MODEL_NAME.fullmatch(model):
            raise ProviderError("GEMINI_MODEL isn't a Gemini model name.")
        self.model = model
        self._key()

    def models(self):
        try:
            response = http.request("GET", MODELS_URL, headers={"x-goog-api-key": self._key()}, timeout=30)
        except http.Unreachable:
            return []
        listed = response.json().get("models") if response.ok else None
        found = []
        for model in listed if isinstance(listed, list) else []:
            name = str(model.get("name") or "").removeprefix("models/") if isinstance(model, dict) else ""
            methods = model.get("supportedGenerationMethods") if isinstance(model, dict) else None
            if (name.startswith("gemini-") and MODEL_NAME.fullmatch(name) and not NOT_CHAT.search(name)
                    and isinstance(methods, list) and "generateContent" in methods):
                found.append(name)
        return found

    def _key(self):
        try:
            key = self._vault.api_key("gemini_api")
        except VaultError as error:
            raise ProviderError(str(error)) from None
        if not key:
            raise ProviderError("Add a Gemini API key to use the Gemini API.")
        return key

    images = True

    def _user_turns(self, text, images=()):
        return [{"role": "user", "parts": [
            *({"inlineData": {"mimeType": kind, "data": data}} for kind, data in images),
            *([{"text": text}] if text or not images else [])]}]

    def _result_turns(self, calls, results):
        parts = []
        for call, outputs in zip(calls, results):
            response = {"name": "shell", "response": {"results": outputs}}
            if call.id:
                response["id"] = call.id
            parts.append({"functionResponse": response})
        return [{"role": "user", "parts": parts}]

    def _send(self, instructions, contents, search):
        tools = [{"functionDeclarations": [SHELL]}] + ([{"googleSearch": {}}] if search else [])
        body = {"contents": contents, "tools": tools, "store": False}
        if instructions:
            body["systemInstruction"] = {"parts": [{"text": instructions}]}
        if search:  # Google Search and Veyra's function in one request.
            body["toolConfig"] = {"includeServerSideToolInvocations": True}
        parts, found = [], web_search.Search()
        while True:  # A reply longer than one response's output continues until it is complete.
            data = self._post(body)
            blocked = (data.get("promptFeedback") or {}).get("blockReason")
            candidates = data.get("candidates") if isinstance(data.get("candidates"), list) else []
            candidate = candidates[0] if candidates and isinstance(candidates[0], dict) else {}
            reason = candidate.get("finishReason")
            if blocked or reason in BLOCKED:
                # Not remembered: the declined request leaves the conversation as it was.
                return Turn([], DECLINED, [], keep=False)
            content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
            received = content.get("parts") if isinstance(content.get("parts"), list) else []
            if not candidates or not all(isinstance(part, dict) for part in received):
                raise ProviderError("The Gemini API returned an unreadable reply. Try again later.")
            parts += received  # A continued reply goes on in the same model turn.
            grounded = web_search.gemini(candidate.get("groundingMetadata"))
            found.searches += grounded.searches
            for source in grounded.sources:
                found.add(source["url"], source["title"])
            for query in grounded.suggestions:
                found.suggest(query)
            token = data.get("continuationToken")
            if reason != "CONTINUATION" or not isinstance(token, str) or not token:
                break
            body = {**body, "continuationToken": token}
        if reason in FAILED:
            raise ProviderError(f"Gemini couldn't finish that reply ({reason}); no commands were executed. Try again.")
        text = "".join(part["text"] for part in parts
                       if isinstance(part.get("text"), str) and not part.get("thought"))
        calls = []
        for part in parts:
            call = part.get("functionCall")
            if call is None:
                continue  # Text, thoughts and Google Search steps are replayed, never run here.
            if not isinstance(call, dict) or call.get("name") != "shell":
                raise ProviderError("The model requested an unknown local tool.")
            commands = call.get("args", {}).get("commands") if isinstance(call.get("args"), dict) else None
            if not valid_commands(commands):
                raise ProviderError("The model returned invalid shell commands; no commands were executed.")
            calls.append(Call(call.get("id") if isinstance(call.get("id"), str) else "", commands))
        if calls and reason == "MAX_TOKENS":
            raise ProviderError("The model's reply was cut off before its command request was complete; "
                                "no commands were executed.")
        # The model turn goes back exactly as it came: Google checks its thought signatures.
        return Turn([{"role": "model", "parts": parts}] if parts else [], text, calls, search=found)

    def _post(self, body):
        """One request; the response as JSON."""
        try:
            response = http.request("POST", URL.format(model=self.model), headers={"x-goog-api-key": self._key()},
                                    json_body=body, timeout=None, retries=2)
            data = response.json()
        except http.Unreachable:
            raise ProviderError("Couldn't reach the Gemini API. Check the network connection and try again.") from None
        if response.ok:
            return data
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        details = error.get("details") if isinstance(error.get("details"), list) else []
        reasons = [detail.get("reason") for detail in details if isinstance(detail, dict)]
        status = response.status
        if "API_KEY_INVALID" in reasons or (status == 403 and "ACCESS_DENIED" in reasons):
            status = 401  # Google reports a key it doesn't accept as 400 or 403.
        if status == 402:
            raise ProviderError("The Gemini API's prepaid credits are used up. Add credits in Google AI Studio, "
                                "then try again.")
        raise api_error("The Gemini API", next((reason for reason in reasons if reason), None) or error.get("status"),
                        status, response.headers.get("x-goog-request-id"))
