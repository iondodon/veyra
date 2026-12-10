"""The Anthropic Messages API, billed to the saved or exported ANTHROPIC_API_KEY.

The API is stateless: every request carries the whole conversation, with the model's content
blocks (thinking and web searches included) replayed exactly as they came back.

Veyra sets no limit of its own on a reply: each request allows the model's own output maximum (the
Models API reports it), the reply streams so it can take as long as it needs, and web search runs
as often as the model wants, resumed until the reply is complete.
"""

import json
from urllib.parse import quote

from vault import VaultError

from . import Call, Conversation, ProviderError, Turn, api_error, emit, http, valid_commands, web_search

URL = "https://api.anthropic.com/v1/messages"
MODEL_URL = "https://api.anthropic.com/v1/models/{model}"
MODELS_URL = "https://api.anthropic.com/v1/models?limit=100"
API_VERSION = "2026-10-21"
DEFAULT_MODEL = "claude-opus-5-5"
# The API needs max_tokens; Veyra sends the model's own maximum. Every current model's is 128K,
# used when the Models API can't be asked.
CURRENT_MAX_TOKENS = 128000
DECLINED = "The model declined this request."

# A safety-declined request is re-run server-side on a model Anthropic picks for the decline's
# category, instead of surfacing the refusal. Only these model families offer it.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODEL_PREFIXES = ("claude-opus-5", "claude-fable-5", "claude-mythos-5", "claude-sonnet-5-5")

# Anthropic's hosted web search ($10 per 1,000 searches on top of tokens). Newer models get the
# version that filters results before reading them; older ones the basic version.
FILTERING_SEARCH_PREFIXES = ("claude-fable-5", "claude-mythos-5", "claude-opus-5", "claude-opus-4-8",
                             "claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-5", "claude-sonnet-4-6")
# A long server-side search loop ends with stop_reason "pause_turn"; Veyra resumes it until the
# reply is complete.

SHELL_TOOL = {
    "name": "shell",
    "description": (
        "Run shell commands on this local computer. Commands run "
        "sequentially, each in a fresh non-interactive shell, so state such "
        "as the working directory or environment variables does not persist "
        "between commands."
    ),
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "commands": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Shell commands to execute in order",
            }
        },
        "required": ["commands"],
        "additionalProperties": False,
    },
}


def search_tool(model):
    version = "web_search_20260209" if model.startswith(FILTERING_SEARCH_PREFIXES) else "web_search_20250305"
    return {"type": version, "name": "web_search"}


def replayable(content):
    """The blocks to send back. After a server-side fallback, the blocks before the last
    switch point lose everything but their text; the switch point itself stays in place."""
    switches = [index for index, block in enumerate(content) if block.get("type") == "fallback"]
    if not switches:
        return content
    last = switches[-1]
    return [block for block in content[:last] if block.get("type") == "text"] + content[last:]


class AnthropicAPI(Conversation):
    name = "anthropic"

    def __init__(self, vault, env):
        super().__init__()
        self._vault = vault
        self.model = env.get("ANTHROPIC_MODEL") or DEFAULT_MODEL
        self._max_tokens = None  # the model's own output maximum, once the Models API has said
        self._key()

    def _key(self):
        try:
            key = self._vault.api_key("anthropic")
        except VaultError as error:
            raise ProviderError(str(error)) from None
        if not key:
            raise ProviderError("Add an Anthropic API key to use the Anthropic API.")
        return key

    def models(self):
        try:
            response = http.request("GET", MODELS_URL, headers=self._headers(), timeout=30)
        except http.Unreachable:
            return []
        listed = response.json().get("data") if response.ok else None
        return [model["id"] for model in listed if isinstance(model, dict)
                and isinstance(model.get("id"), str) and model["id"]] if isinstance(listed, list) else []

    images = True

    def _user_turns(self, text, images=()):
        if not images:
            return [{"role": "user", "content": text}]
        return [{"role": "user", "content": [
            *({"type": "image", "source": {"type": "base64", "media_type": kind, "data": data}} for kind, data in images),
            *([{"type": "text", "text": text}] if text else [])]}]

    def _result_turns(self, calls, results):
        return [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(outputs, ensure_ascii=False)}
            for call, outputs in zip(calls, results)
        ]}]

    def _send(self, instructions, messages, search):
        tools = [SHELL_TOOL] + ([search_tool(self.model)] if search else [])
        body = {"model": self.model, "max_tokens": self._most_tokens(), "system": instructions or "",
                "messages": messages, "tools": tools, "stream": True}
        content, received = [], []  # the turn as it is replayed; every block as it arrived
        while True:
            data = self._post(body)
            if data.get("stop_reason") == "refusal":
                # Not remembered: the declined request leaves the conversation as it was.
                details = data.get("stop_details") if isinstance(data.get("stop_details"), dict) else {}
                explanation = details.get("explanation")
                text = DECLINED + (f" {explanation}" if isinstance(explanation, str) and explanation else "")
                return Turn([], text, [], keep=False)
            # A resumed response continues the same assistant turn, so its blocks join the earlier ones.
            received += data["content"]
            content = replayable(content + data["content"])
            if data.get("stop_reason") != "pause_turn":
                break
            # Resume the paused turn: the same request with the turn so far as the last message.
            body = {**body, "messages": messages + [{"role": "assistant", "content": content}]}
        text = "".join(block["text"] for block in content
                       if block.get("type") == "text" and isinstance(block.get("text"), str))
        calls = []
        for block in content:
            if block.get("type") != "tool_use":
                continue  # Thinking and the service's own searches are replayed, never run here.
            commands = block.get("input", {}).get("commands") if isinstance(block.get("input"), dict) else None
            if block.get("name") != "shell":
                raise ProviderError("The model requested an unknown local tool.")
            if not valid_commands(commands) or not isinstance(block.get("id"), str):
                raise ProviderError("The model returned invalid shell commands; no commands were executed.")
            calls.append(Call(block["id"], commands))
        if calls and data.get("stop_reason") == "max_tokens":
            raise ProviderError("The model's reply was cut off before its command request was complete; "
                                "no commands were executed.")
        # An empty reply adds nothing: the API refuses an assistant turn without content.
        return Turn([{"role": "assistant", "content": content}] if content else [], text, calls,
                    search=web_search.anthropic(received))

    def _headers(self):
        return {"x-api-key": self._key(), "anthropic-version": API_VERSION}

    def _most_tokens(self):
        """The model's own output maximum. Asked once; until the Models API answers, every current
        model's maximum."""
        if self._max_tokens is None:
            try:
                response = http.request("GET", MODEL_URL.format(model=quote(self.model, safe="")),
                                        headers=self._headers(), timeout=30, retries=2)
                most = response.json().get("max_tokens") if response.ok else None
            except http.Unreachable:
                most = None
            if isinstance(most, int) and not isinstance(most, bool) and most > 0:
                self._max_tokens = most
            else:
                return CURRENT_MAX_TOKENS
        return self._max_tokens

    def _post(self, body):
        """One streamed request; the finished message as JSON, with a content list of objects."""
        headers = {**self._headers(), "Accept": "text/event-stream"}
        if self.model.startswith(FALLBACK_MODEL_PREFIXES):
            body = {**body, "fallbacks": "default"}
            headers["anthropic-beta"] = FALLBACK_BETA
        try:
            with http.request("POST", URL, headers=headers, json_body=body, timeout=None, retries=2) as response:
                if not response.ok:
                    data = response.json()
                    error = data.get("error") if isinstance(data.get("error"), dict) else {}
                    raise api_error("The Anthropic API", error.get("type"), response.status,
                                    response.request_id or data.get("request_id"))
                data = assemble(response.events(), response.request_id)
        except http.Unreachable:
            raise ProviderError("Couldn't reach the Anthropic API, or the connection broke. "
                                "Check the network connection and try again.") from None
        except http.Unreadable:
            data = None
        content = data.get("content") if isinstance(data, dict) else None
        if not isinstance(content, list) or not all(isinstance(block, dict) for block in content):
            raise ProviderError("The Anthropic API returned an unreadable reply. Try again later.")
        return data


def assemble(events, request_id=None):
    """The message a stream of events builds, shaped as the API's non-streamed reply; None when
    the stream is unreadable or ends before the message does. A ``fallback`` block arrives as an
    ordinary block."""
    message, blocks, inputs = None, {}, {}
    for event in events:
        kind = event.get("type")
        if kind == "error":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            raise api_error("The Anthropic API", error.get("type"), None, request_id)
        if kind == "message_start" and isinstance(event.get("message"), dict):
            message = {**event["message"], "content": []}
            continue
        if kind == "ping" or message is None:
            if kind != "ping":
                return None
            continue
        index = event.get("index")
        if kind == "content_block_start":
            if not isinstance(index, int) or not isinstance(event.get("content_block"), dict):
                return None
            blocks[index] = dict(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = blocks.get(index), event.get("delta")
            if block is None or not isinstance(delta, dict):
                return None
            if delta.get("type") == "input_json_delta":
                if not isinstance(delta.get("partial_json"), str):
                    return None
                inputs.setdefault(index, []).append(delta["partial_json"])
            elif delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                if not isinstance(block.get("text"), str):
                    return None
                block["text"] += delta["text"]
                emit(delta["text"])  # shown as it is written
            elif delta.get("type") == "citations_delta":
                block.setdefault("citations", []).append(delta.get("citation"))
            else:  # text_delta, thinking_delta, signature_delta, ...: extend the field it names
                for key, value in delta.items():
                    if key == "type":
                        continue
                    if isinstance(value, str) and isinstance(block.get(key), str):
                        block[key] += value
                    else:
                        block[key] = value
        elif kind == "content_block_stop":
            if index in inputs:
                try:
                    blocks[index]["input"] = json.loads("".join(inputs.pop(index)) or "{}")
                except ValueError:
                    return None
        elif kind == "message_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            message.update(delta)
            if isinstance(event.get("usage"), dict):
                message["usage"] = {**(message.get("usage") or {}), **event["usage"]}
        elif kind == "message_stop":
            message["content"] = [blocks[position] for position in sorted(blocks)]
            return message
    return None
