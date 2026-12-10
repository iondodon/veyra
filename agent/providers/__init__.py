"""The model services behind one interface: three subscriptions and three APIs.

    context = Context(env=os.environ, vault=vault, claude_dir=state / "secrets/claude",
                      gemini_dir=state / "secrets/gemini", tools_dir=state / "tools")
    provider = create("claude", context)
    reply = provider.ask(instructions, "Hello", web_search=True)  # Reply(text="…", commands=["ls"])
    reply = provider.report(instructions, [CommandResult(...)], web_search=True)
    provider.forget()

There is no default service: a service is used only when it is named. Subscriptions never fall
back to API billing, and API keys never imply a choice.

``web_search`` offers the service's own hosted web search for that request. The service runs the
search itself; Veyra never runs a search tool locally. ``reply.search`` says what it did.

A reply's text can be watched as the model writes it:

    with streaming(lambda text: print(text, end="")):
        reply = provider.ask(instructions, "Hello")

Services that stream call ``emit`` with each new piece of text; the others say nothing until the
reply is complete. What is emitted is only for showing: the reply itself is what ``ask`` returns.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import threading
from pathlib import Path
import re
from typing import Mapping

from vault import Vault, VaultError

from .web_search import Search

NAMES = ("chatgpt", "claude", "gemini_plan", "openai", "anthropic", "gemini_api")
LABELS = {"chatgpt": "ChatGPT subscription", "claude": "Claude subscription", "gemini_plan": "Gemini subscription",
          "openai": "OpenAI API", "anthropic": "Anthropic API", "gemini_api": "Gemini API"}
SUBSCRIPTIONS = ("chatgpt", "claude", "gemini_plan")

_listener = threading.local()


@contextmanager
def streaming(callback):
    """Send the text the model writes, piece by piece, to ``callback`` in this thread."""
    previous = getattr(_listener, "callback", None)
    _listener.callback = callback
    try:
        yield
    finally:
        _listener.callback = previous


def emit(text):
    """A piece of reply text the model just wrote. Does nothing unless someone is listening."""
    callback = getattr(_listener, "callback", None)
    if callback is not None and text:
        callback(text)


ESCAPES = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}


def partial_text(fragment, key="text"):
    """The ``key`` string of a JSON object that is still being written, as far as it goes, or None
    before it starts. For services whose reply text arrives inside a JSON answer."""
    depth, expecting, last, index = 0, "key", None, 0
    while index < len(fragment):
        char = fragment[index]
        if char in "{[":
            depth += 1
            expecting = "key" if char == "{" else "value"
        elif char in "}]":
            depth -= 1
        elif char == ":" and depth == 1:
            expecting = "value"
        elif char == "," and depth == 1:
            expecting = "key"
        elif char == '"':
            value, end = _string(fragment, index + 1)
            if depth == 1 and expecting == "value" and last == key:
                return value
            if depth == 1 and expecting == "key":
                last = value
            if end is None:
                return None
            index = end
            continue
        index += 1
    return None


def _string(fragment, start):
    """A JSON string's text from ``start`` (just after its opening quote) and the index after its
    closing quote; None for the index when the string isn't finished yet."""
    out, index = [], start
    while index < len(fragment):
        char = fragment[index]
        if char == '"':
            return "".join(out), index + 1
        if char != "\\":
            out.append(char)
            index += 1
            continue
        code = fragment[index + 1:index + 2]
        if code == "u":
            digits = fragment[index + 2:index + 6]
            if len(digits) < 4:
                break
            try:
                out.append(chr(int(digits, 16)))
            except ValueError:
                break
            index += 6
        elif code in ESCAPES:
            out.append(ESCAPES[code])
            index += 2
        else:
            break
    return "".join(out), None


@dataclass(frozen=True)
class Context:
    env: Mapping[str, str]   # process environment: model overrides, PATH etc. for the official clients
    vault: Vault
    claude_dir: Path         # Claude Code's own config directory (state/secrets/claude)
    gemini_dir: Path | None = None   # the Antigravity CLI's private home (state/secrets/gemini)
    tools_dir: Path | None = None    # downloaded official clients (state/tools); None: never download


class ProviderError(RuntimeError):
    """A plain sentence safe to show in chat: never tokens, raw CLI output or response bodies.

    ``sign_in_required`` means the subscription has to be signed in again.
    """

    def __init__(self, message, *, sign_in_required=False):
        super().__init__(message)
        self.sign_in_required = sign_in_required


@dataclass
class Reply:
    text: str
    commands: list[str]      # shell commands proposed for the owner's approval; [] if none
    search: Search | None = None  # what the service's web search did; None when it didn't search


@dataclass
class CommandResult:
    command: str
    stdout: str
    stderr: str
    exit_code: int | None    # None when it was stopped
    stopped: bool = False    # the owner stopped the request while it ran


def parse_choice(text):
    """The service a word names ("openai", " Claude "), or None."""
    if not isinstance(text, str):
        return None
    choice = text.strip().lower()
    return choice if choice in NAMES else None


def create(name, context):
    """Build the named service. Raises ProviderError when it can't be used yet."""
    choice = parse_choice(name)
    if choice is None:
        raise ProviderError("Choose the ChatGPT, Claude or Gemini subscription, or the OpenAI, Anthropic "
                            "or Gemini API.")
    if choice == "chatgpt":
        from .chatgpt import ChatGPTAccount
        from .responses import ChatGPTPlan
        return ChatGPTPlan(ChatGPTAccount(context.vault), context.env.get("CHATGPT_MODEL") or None)
    if choice == "claude":
        from .claude_code import ClaudeSubscription
        return ClaudeSubscription(account("claude", context), context.env.get("CLAUDE_SUBSCRIPTION_MODEL") or None)
    if choice == "gemini_plan":
        from .antigravity import GeminiPlan
        return GeminiPlan(account("gemini_plan", context), context.env.get("GEMINI_SUBSCRIPTION_MODEL") or None)
    if choice == "openai":
        from .responses import OpenAIAPI
        return OpenAIAPI(context.vault, context.env)
    if choice == "gemini_api":
        from .gemini_api import GeminiAPI
        return GeminiAPI(context.vault, context.env)
    from .anthropic_api import AnthropicAPI
    return AnthropicAPI(context.vault, context.env)


def signed_in(name, context):
    """Subscriptions: a usable sign-in. APIs: a saved or exported key."""
    choice = parse_choice(name)
    try:
        if choice in SUBSCRIPTIONS:
            return account(choice, context).signed_in()
        return choice is not None and bool(context.vault.api_key(choice))
    except (ProviderError, VaultError):
        return False


def account(name, context):
    """The sign-in side of a subscription: ChatGPTAccount, ClaudeCode or Antigravity."""
    choice = parse_choice(name)
    if choice == "chatgpt":
        from .chatgpt import ChatGPTAccount
        return ChatGPTAccount(context.vault)
    if choice == "claude":
        from .claude_code import ClaudeCode
        return ClaudeCode(context.claude_dir, context.env, context.tools_dir)
    if choice == "gemini_plan":
        from .antigravity import Antigravity
        if context.gemini_dir is None:
            raise ProviderError("The Gemini subscription isn't set up on this computer.")
        return Antigravity(context.gemini_dir, context.env, context.tools_dir)
    raise ProviderError("Only the ChatGPT, Claude and Gemini subscriptions have an account to sign in to.")


# Shared by the providers ----------------------------------------------------------------

@dataclass
class Call:
    """One tool call from the model: its id and the commands it asks for."""
    id: str
    commands: list[str]


@dataclass
class Turn:
    """A successful reply, as a provider's ``_send`` returns it."""
    items: list              # history entries for the reply, replayed verbatim on later requests
    text: str
    calls: list[Call]
    keep: bool = True        # False: the request is dropped from the history (the model declined it)
    search: Search | None = None


class Conversation:
    """One conversation's history, kept in memory and changed only by successful replies.

    A reply that asks for commands waits outside the history until ``report`` sends their
    results. Asking something else first abandons those commands, so the history never holds a
    tool call without its result.

    Subclasses provide ``_user_turns(text)``, ``_result_turns(calls, results)`` and
    ``_send(instructions, history, web_search) -> Turn``.

    Changing ``web_search`` changes the tools the model is offered. Start a new conversation
    (``forget``) when it changes: a history with hosted search calls in it may not be accepted
    without the search tool.
    """

    name: str
    model: str

    def __init__(self):
        self._history = []
        self._waiting = None     # (reply items, calls) whose results haven't been reported

    images = False   # whether it reads images sent with a message

    def models(self):
        """The models this service can switch to, best first; empty when it can't say. May ask the
        service, so it can take a moment."""
        return []

    def ask(self, instructions, text, *, web_search=False, images=()):
        """``images`` are (media type, base64 data) pairs sent with ``text``; only services whose
        ``images`` is true take them."""
        if images and not self.images:
            raise ProviderError("This service can't read images. Send the message without them, or choose "
                                "ChatGPT, or the OpenAI, Anthropic or Gemini API.")
        self._waiting = None
        turns = self._user_turns(text, images) if images else self._user_turns(text)
        return self._exchange(instructions, turns, web_search)

    def report(self, instructions, results, *, web_search=False):
        """Send the results of the previous reply's commands, in the order they were proposed."""
        if self._waiting is None:
            raise ProviderError("There are no proposed commands waiting for results.")
        items, calls = self._waiting
        if len(results) != sum(len(call.commands) for call in calls):
            raise ProviderError("The command results don't match the commands the model proposed.")
        grouped, start = [], 0
        for call in calls:
            grouped.append([result_json(result) for result in results[start:start + len(call.commands)]])
            start += len(call.commands)
        return self._exchange(instructions, items + self._result_turns(calls, grouped), web_search)

    def forget(self):
        self._history, self._waiting = [], None

    def remember(self):
        """The conversation so far, as JSON-ready data, to give back to ``recall`` later."""
        return list(self._history)

    def recall(self, history):
        """Continue a conversation ``remember`` returned, or its first entries: a chat picked up
        again, or one rewound to before an edited message. Commands waiting for results are dropped."""
        self._history, self._waiting = list(history), None

    def _exchange(self, instructions, turns, web_search):
        turn = self._send(instructions, self._history + turns, web_search)
        search = turn.search if turn.search and turn.search.event() else None
        if not turn.keep:
            self._waiting = None
            return Reply(turn.text, [], search)
        self._history = self._history + turns
        if turn.calls:
            self._waiting = (turn.items, turn.calls)
        else:
            self._history += turn.items
            self._waiting = None
        return Reply(turn.text, [command for call in turn.calls for command in call.commands], search)


def result_json(result):
    """One command's result as the model sees it."""
    if result.stopped:
        outcome = {"type": "stopped"}
    else:
        outcome = {"type": "exit", "exit_code": result.exit_code}
    return {"command": result.command, "stdout": result.stdout, "stderr": result.stderr, "outcome": outcome}


def valid_commands(commands):
    """A non-empty list of non-blank command strings."""
    return (isinstance(commands, list) and bool(commands)
            and all(isinstance(command, str) and command.strip() for command in commands))


def safe_code(value):
    """An error code or request id that is safe to show, else "unknown"."""
    return value if isinstance(value, str) and re.fullmatch(r"[\w.-]{1,100}", value) else "unknown"


def api_error(service, code, status=None, request_id=None):
    """An API-key service's error, without the response body."""
    detail = ", ".join(part for part in (
        f"HTTP {status}" if status else None,
        safe_code(code) if code else None,
        f"request {safe_code(request_id)}" if request_id else None,
    ) if part)
    detail = f" ({detail})" if detail else ""
    if status == 401:
        return ProviderError(f"{service} didn't accept the API key{detail}. Save a new key and try again.")
    if status == 429:
        return ProviderError(f"{service} rate limit or quota was reached{detail}. Try again later.")
    return ProviderError(f"{service} request failed{detail}. Try again later.")
