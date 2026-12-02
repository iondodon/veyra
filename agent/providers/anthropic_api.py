"""The Anthropic Messages API, billed to the saved or exported ANTHROPIC_API_KEY.

The API is stateless: every request carries the whole conversation, with the model's content
blocks (thinking included) replayed exactly as they came back.
"""

import json

from vault import VaultError

from . import Call, Conversation, ProviderError, Turn, api_error, http, valid_commands

URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
DEFAULT_MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
TIMEOUT = 600
DECLINED = "The model declined this request."

# A safety-declined request is re-run server-side on a model Anthropic picks for the decline's
# category, instead of surfacing the refusal. Only these model families offer it.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODEL_PREFIXES = ("claude-opus-5", "claude-fable-5", "claude-mythos-5", "claude-sonnet-5-5")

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
        self._key()

    def _key(self):
        try:
            key = self._vault.api_key("anthropic")
        except VaultError as error:
            raise ProviderError(str(error)) from None
        if not key:
            raise ProviderError("Add an Anthropic API key to use the Anthropic API.")
        return key

    def _user_turns(self, text):
        return [{"role": "user", "content": text}]

    def _result_turns(self, calls, results):
        return [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call.id, "content": json.dumps(outputs, ensure_ascii=False)}
            for call, outputs in zip(calls, results)
        ]}]

    def _send(self, instructions, messages):
        body = {"model": self.model, "max_tokens": MAX_TOKENS, "system": instructions or "",
                "messages": messages, "tools": [SHELL_TOOL]}
        headers = {"x-api-key": self._key(), "anthropic-version": API_VERSION}
        if self.model.startswith(FALLBACK_MODEL_PREFIXES):
            body["fallbacks"] = "default"
            headers["anthropic-beta"] = FALLBACK_BETA
        try:
            response = http.request("POST", URL, headers=headers, json_body=body, timeout=TIMEOUT, retries=2)
            data = response.json()
        except http.Unreachable:
            raise ProviderError("Couldn't reach the Anthropic API. Check the network connection and try again.") from None
        if not response.ok:
            error = data.get("error") if isinstance(data.get("error"), dict) else {}
            raise api_error("The Anthropic API", error.get("type"), response.status,
                            response.request_id or data.get("request_id"))
        content = data.get("content")
        if not isinstance(content, list) or not all(isinstance(block, dict) for block in content):
            raise ProviderError("The Anthropic API returned an unreadable reply. Try again later.")
        if data.get("stop_reason") == "refusal":
            # Not remembered: the declined request leaves the conversation as it was.
            details = data.get("stop_details") if isinstance(data.get("stop_details"), dict) else {}
            explanation = details.get("explanation")
            text = DECLINED + (f" {explanation}" if isinstance(explanation, str) and explanation else "")
            return Turn([], text, [], keep=False)
        content = replayable(content)
        text = "".join(block["text"] for block in content
                       if block.get("type") == "text" and isinstance(block.get("text"), str))
        calls = []
        for block in content:
            if block.get("type") != "tool_use":
                continue  # Thinking carries no chat text; it is replayed with the rest.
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
        return Turn([{"role": "assistant", "content": content}] if content else [], text, calls)
