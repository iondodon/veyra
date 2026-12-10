"""The OpenAI Responses API, for the ChatGPT plan (OAuth) and the OpenAI API (API key).

Requests are stateless (``store: false``): every request carries the whole conversation,
including encrypted reasoning and hosted web searches, replayed exactly as the API returned it.
"""

import json
import re

from vault import VaultError

from . import (Call, Conversation, ProviderError, Turn, api_error, emit, http, valid_commands)
from . import web_search
from .chatgpt import RESOURCE, error_code, plan_error, plan_models

URL = RESOURCE + "/responses"
DEFAULT_OPENAI_MODEL = "gpt-5.6"
# The OpenAI API lists every model; only these are chat models that answer through Responses.
CHAT_MODEL = re.compile(r"(?:gpt-\d|o\d)[\w.-]*")
NOT_CHAT = re.compile(r"audio|realtime|tts|transcribe|image|search|embedding|instruct|moderation|-\d{4}-\d{2}-\d{2}$")

SHELL_FUNCTION = {
    "type": "function", "name": "shell", "strict": True,
    "description": (
        "Request local shell commands. The owner reviews and approves them in the web chat "
        "before Veyra executes them. Each command runs in a fresh non-interactive shell."
    ),
    "parameters": {
        "type": "object", "properties": {"commands": {"type": "array", "items": {"type": "string"}}},
        "required": ["commands"], "additionalProperties": False,
    },
}
PLAN_TOOLS = [{
    "type": "namespace", "name": "veyra",
    "description": "Tools on the owner's local computer, subject to their approval.",
    "tools": [SHELL_FUNCTION],
}]
API_TOOLS = [SHELL_FUNCTION]
# The service's own web search: it runs the searches and returns web_search_call items.
WEB_SEARCH_TOOL = {"type": "web_search"}


def without_none(value):
    """Drop null fields, as the SDK did when it replayed items."""
    if isinstance(value, dict):
        return {key: without_none(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [without_none(item) for item in value]
    return value


class ResponsesProvider(Conversation):
    label: str               # in messages: "ChatGPT returned …"
    tools: list
    namespace: str | None    # the namespace the shell function is called from
    retries: int

    def _headers(self):
        raise NotImplementedError

    def _error(self, code, status=None, request_id=None):
        raise NotImplementedError

    images = True

    def _user_turns(self, text, images=()):
        if not images:
            return [{"role": "user", "content": text}]
        return [{"role": "user", "content": [
            *({"type": "input_image", "image_url": f"data:{kind};base64,{data}"} for kind, data in images),
            *([{"type": "input_text", "text": text}] if text else [])]}]

    def _result_turns(self, calls, results):
        return [{"type": "function_call_output", "call_id": call.id,
                 "output": json.dumps(outputs, ensure_ascii=False)}
                for call, outputs in zip(calls, results)]

    def _send(self, instructions, items, search):
        body = {
            "model": self.model, "instructions": instructions or "", "input": items,
            "tools": self.tools + ([WEB_SEARCH_TOOL] if search else []), "store": False, "stream": True,
            "include": ["reasoning.encrypted_content"],
        }
        headers = {**self._headers(), "Accept": "text/event-stream"}
        try:
            with http.request("POST", URL, headers=headers, json_body=body, timeout=None,
                              retries=self.retries) as response:
                if not response.ok:
                    raise self._error(error_code(response.json()), response.status, response.request_id)
                finished, final, texts = self._read(response.events())
        except http.Unreachable:
            raise ProviderError(f"Connection to {self.label} was interrupted. Try again later.") from None
        except http.Unreadable:
            raise ProviderError(f"{self.label} returned an unreadable response stream. Try again later.") from None
        if not isinstance(final, dict) or final.get("status") != "completed":
            raise ProviderError(f"{self.label}'s response did not complete. Try again later.")
        # Some streams leave the terminal response's output empty: the finished-item events carry
        # the messages, tool calls and encrypted reasoning. Merge both, in stream order.
        output = [finished[index] for index in sorted(finished)]
        seen = {item.get("id") for item in output if item.get("id")}
        output += [item for item in final.get("output") or []
                   if isinstance(item, dict) and not (item.get("id") and item["id"] in seen)]
        calls = self._calls(output)
        text = "".join(
            piece for item in output if item.get("type") == "message"
            for part in item.get("content") or [] if isinstance(part, dict)
            for piece in [part.get("text") or part.get("refusal")] if isinstance(piece, str)
        ) or "".join(texts[key] for key in sorted(texts))
        if not text and not calls:
            raise ProviderError(f"{self.label} completed without a message or command request. Please try again.")
        replay = [without_none(item) for item in output]
        if text and not any(item.get("type") == "message" for item in output):
            replay.append({"role": "assistant", "content": text})
        return Turn(replay, text, calls, search=web_search.responses(output))

    def _read(self, events):
        """Collect finished items, text and the terminal response; raise on failure events."""
        finished, texts, final = {}, {}, None
        for event in events:
            kind = event.get("type")
            if kind == "response.output_item.done":
                index, item = event.get("output_index"), event.get("item")
                if not isinstance(index, int) or not isinstance(item, dict):
                    raise http.Unreadable()
                finished[index] = item
            elif kind in ("response.output_text.delta", "response.output_text.done"):
                key = (event.get("output_index", 0), event.get("content_index", 0))
                piece = event.get("delta" if kind.endswith("delta") else "text")
                if not isinstance(piece, str) or not all(isinstance(part, int) for part in key):
                    raise http.Unreadable()
                texts[key] = texts.get(key, "") + piece if kind.endswith("delta") else piece
                if kind.endswith("delta"):
                    emit(piece)  # shown as it is written
            elif kind == "response.completed":
                final = event.get("response")
            elif kind == "response.failed":
                error = (event.get("response") or {}).get("error") or {}
                raise self._error(error.get("code") if isinstance(error, dict) else None)
            elif kind in ("response.incomplete", "error"):
                error = event.get("error") if isinstance(event.get("error"), dict) else {}
                raise self._error(event.get("code") or error.get("code") or "incomplete_response")
        return finished, final, texts

    def _calls(self, output):
        """The shell calls in a reply. Web searches already ran at the service; any other tool
        call rejects the whole reply."""
        calls = []
        for item in output:
            kind = item.get("type")
            if kind == "function_call":
                if item.get("name") != "shell" or item.get("namespace") != self.namespace:
                    raise ProviderError(f"{self.label} requested an unknown local tool.")
                try:
                    arguments = json.loads(item.get("arguments"))
                except (ValueError, TypeError):
                    raise ProviderError(f"{self.label} returned invalid shell arguments; "
                                        "no commands were executed.") from None
                commands = arguments.get("commands") if isinstance(arguments, dict) else None
                if not valid_commands(commands) or not isinstance(item.get("call_id"), str):
                    raise ProviderError(f"{self.label} returned invalid shell commands; no commands were executed.")
                calls.append(Call(item["call_id"], commands))
            elif isinstance(kind, str) and kind.endswith("_call") and kind != "web_search_call":
                raise ProviderError(f"{self.label} requested an unknown local tool.")
        return calls


class ChatGPTPlan(ResponsesProvider):
    """The ChatGPT plan, through the account's OAuth token. Never retried: turns are metered."""

    name = "chatgpt"
    label = "ChatGPT"
    tools = PLAN_TOOLS
    namespace = "veyra"
    retries = 0

    def __init__(self, account, model=None):
        super().__init__()
        self._account = account
        self._client_id = account.account()["client_id"]
        slugs = [entry["slug"] for entry in plan_models(account.access_token(self._client_id))]
        self._choices = slugs
        self.model = model or slugs[0]
        if self.model not in slugs:
            raise ProviderError("CHATGPT_MODEL names a model this ChatGPT account can't use. "
                                "Choose one of the account's listed models.")

    def models(self):
        return list(self._choices)

    def _headers(self):
        # Only the plan token: no organization or project from the environment.
        return {"Authorization": "Bearer " + self._account.access_token(self._client_id)}

    def _error(self, code, status=None, request_id=None):
        return plan_error(code, status, request_id)


class OpenAIAPI(ResponsesProvider):
    """The OpenAI API, billed to the saved or exported OPENAI_API_KEY."""

    name = "openai"
    label = "OpenAI"
    tools = API_TOOLS
    namespace = None
    retries = 2

    def __init__(self, vault, env):
        super().__init__()
        self._vault, self._env = vault, env
        self.model = env.get("OPENAI_MODEL") or DEFAULT_OPENAI_MODEL
        self._headers()

    def _headers(self):
        try:
            key = self._vault.api_key("openai")
        except VaultError as error:
            raise ProviderError(str(error)) from None
        if not key:
            raise ProviderError("Add an OpenAI API key to use the OpenAI API.")
        headers = {"Authorization": "Bearer " + key}
        for variable, header in (("OPENAI_ORG_ID", "OpenAI-Organization"), ("OPENAI_PROJECT_ID", "OpenAI-Project")):
            if self._env.get(variable):
                headers[header] = self._env[variable]
        return headers

    def _error(self, code, status=None, request_id=None):
        return api_error("The OpenAI API", code, status, request_id)

    def models(self):
        try:
            response = http.request("GET", RESOURCE + "/models", headers=self._headers(), timeout=30)
        except http.Unreachable:
            return []
        listed = response.json().get("data") if response.ok else None
        found = [model for model in listed if isinstance(model, dict) and isinstance(model.get("id"), str)
                 and CHAT_MODEL.fullmatch(model["id"]) and not NOT_CHAT.search(model["id"])] \
            if isinstance(listed, list) else []
        found.sort(key=lambda model: model.get("created") if isinstance(model.get("created"), int) else 0, reverse=True)
        return [model["id"] for model in found]
