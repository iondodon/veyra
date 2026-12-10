"""The Claude subscription, through the official Claude Code client.

Claude Code owns sign-in and token refresh, in its own config directory. Sign-in works from any
device: Veyra shows the link whose last page displays a code, and passes the code the owner pastes
back to Claude Code. Its customizations and
MCP servers are off, and so are its tools, except WebSearch when web search is on: that search runs
at Anthropic under the subscription. It proposes commands as structured data, and Veyra's approval
loop is the only thing that runs them. API billing is never used.

A reply has no time limit: it takes as long as Claude needs, and the owner can stop it from the
chat, which kills Claude Code and everything it started.
"""

import json
from pathlib import Path
import re
import subprocess
import threading
from urllib.parse import parse_qs, urlsplit
import uuid

from cancellation import current, kill_group

from . import Call, Conversation, ProviderError, Turn, desktop, emit, installs, partial_text, web_search
from .code_sign_in import CodeSignIn, stop

DEFAULT_MODEL = "sonnet"
CHOICES = ["opus", "sonnet", "haiku"]   # Claude Code's own names; each stands for the newest of its kind
LOGIN_HELP = "Choose Continue with Claude to sign in with your Claude subscription."
REQUEST_FAILED = ("Claude couldn't complete that request. Check your subscription access and usage "
                  "limits, or try signing in again. API billing was not used.")
# Veyra sets no limits of its own on a reply: no --max-turns (Claude Code then has no step limit),
# and any number of commands of any length. Claude Code's own defaults and the plan's limits apply.

# Never pass API keys, OAuth token overrides, custom endpoints, cloud billing switches or
# settings helpers into the subscription client.
PASSED_ENVIRONMENT = (
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
)
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "commands": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["text", "commands"],
    "additionalProperties": False,
}
SYSTEM_SUFFIX = (
    "\n\nReturn the response as structured data: text is your reply; commands is a list "
    "of proposed shell commands, or an empty list. {tools} "
    "Veyra executes commands only after the user approves, then supplies their results "
    "in the next turn. Never claim commands were executed before receiving their results. "
    "The JSON conversation supplied on stdin contains earlier turns and the latest user turn."
)
TOOLS_NOTE = {
    False: "You have no direct tools, and web search is off.",
    True: "Your only direct tool is WebSearch, the web search tool, which needs no approval.",
}


# Sign-in -------------------------------------------------------------------------------
# `claude auth login` hands $BROWSER a link that only finishes on this computer, and prints one
# whose last page shows a code, "code#state", which it then reads from its input. Veyra shows the
# printed link, so the owner can sign in on any device, and writes the pasted code back.
CODE_PAGES = ("https://platform.claude.com/oauth/code/callback",
              "https://console.anthropic.com/oauth/code/callback")
CODE_PART = re.compile(r"[A-Za-z0-9._~+/=-]{8,2048}")
STATE_PART = re.compile(r"[A-Za-z0-9._~-]{8,512}")
# Claude Code may print that link packed, as https://claude.ai/oauth/authorize?<packed>, without
# its redirect and state (it packs no other link). The environment asks for the full link.
PACKED = re.compile(r"[A-Za-z0-9_-]{44,64}(?:&[^\s#]*)?")
CODE_PROMPT = "Paste code here"
NO_LINK_SECONDS = 5         # a prompt for the code without a usable link before it: stop
SIGN_IN_SECONDS = 15 * 60   # time to sign in on another device and paste the code
NO_LINK = ("Claude Code didn't show a sign-in link that Veyra can use. Try again in a moment; if it "
           "keeps happening, this Claude Code version needs a Veyra update. ")
NOT_A_CODE = "That isn't a Claude sign-in code. Copy the whole code Claude showed, including the #, and paste it again."


def code_link(url):
    """What a link ``claude auth login`` printed says about its code page.

    The state the code will carry; "" for a packed link, which leaves the state out; None for any
    other link, such as the one that only finishes on this computer.
    """
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname not in ("claude.com", "claude.ai") or parts.port
                or parts.username or parts.password or parts.fragment
                or parts.path not in ("/cai/oauth/authorize", "/oauth/authorize")):
            return None
        if parts.hostname == "claude.ai" and parts.path == "/oauth/authorize" and PACKED.fullmatch(parts.query):
            return ""
        query = parse_qs(parts.query)
        if query.get("redirect_uri", [None])[0] not in CODE_PAGES or len(query["redirect_uri"]) != 1:
            return None
        states = query.get("state", [])
        return states[0] if len(states) == 1 and STATE_PART.fullmatch(states[0]) else None
    except ValueError:
        return None


def pasted_code(text):
    """The "code#state" Claude's code page showed, from the code itself or the page's address."""
    if not isinstance(text, str) or len(text) > 4096 or re.search(r"[\s\x00-\x1f\x7f]", text.strip()):
        return None
    text = text.strip()
    if text.startswith(tuple(page + "?" for page in CODE_PAGES)):
        query = parse_qs(urlsplit(text).query)
        codes, states = query.get("code", []), query.get("state", [])
        if len(codes) != 1 or len(states) != 1:
            return None
        code, state = codes[0], states[0]
    else:
        code, hash_, state = text.partition("#")
        if not hash_:
            return None
    return f"{code}#{state}" if CODE_PART.fullmatch(code) and STATE_PART.fullmatch(state) else None


def read_code(text):
    """What to write back for a pasted Claude code, and the state it carries."""
    code = pasted_code(text)
    return None if code is None else (code, code.partition("#")[2])


class ClaudeCode:
    """Claude Code with a private config directory and a filtered environment.

    The binary is ``VEYRA_CLAUDE_BIN`` when set, else Veyra's own copy in ``tools_dir``, which
    sign-in downloads when it's missing and updates when there's a newer stable release.
    """

    code_shown_by = "Claude"  # sign-in works from any device and ends with a code that Claude shows
    pastes = "code"

    def __init__(self, claude_dir, env, tools_dir=None):
        self.override = env.get("VEYRA_CLAUDE_BIN") or None
        self.tools_dir = tools_dir
        self.directory = Path(claude_dir).expanduser().resolve()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self.env = {name: env[name] for name in PASSED_ENVIRONMENT if name in env}
        # BROWSER: the link that only finishes on this computer opens nowhere (see desktop.py).
        self.env.update(CLAUDE_CONFIG_DIR=str(self.directory), CLAUDE_CODE_SAFE_MODE="1",
                        BROWSER=desktop.NO_BROWSER, NO_COLOR="1", TERM="dumb", DISABLE_AUTOUPDATER="1",
                        DISABLE_UPDATES="1", CLAUDE_CODE_FULL_SIGN_IN_LINK="1")
        self._sign_in = CodeSignIn("Claude", LOGIN_HELP, read_code, NOT_A_CODE)

    @property
    def binary(self):
        if self.override:
            return str(Path(self.override).expanduser().resolve())
        installed = installs.current(installs.CLAUDE_CODE, self.tools_dir) if self.tools_dir else None
        if installed is None:
            raise ProviderError("Claude Code isn't installed yet. " + LOGIN_HELP, sign_in_required=True)
        return str(installed)

    def missing_client(self):
        """The client sign-in has to download first, or None."""
        if self.override or not self.tools_dir or installs.current(installs.CLAUDE_CODE, self.tools_dir):
            return None
        return installs.CLAUDE_CODE.label

    def command(self, *args):
        return desktop.confined([self.binary, "--safe-mode", "--setting-sources", "", *args], keychain=True)

    def run(self, args, *, timeout=15, stdin_text=None, on_line=None):
        """Run Claude Code to the end. ``timeout=None`` waits until it finishes or the owner stops
        the request (raises ``Cancelled``); a timeout raises ``subprocess.TimeoutExpired``.
        ``on_line`` sees each line of its output as it comes (then there is no timeout)."""
        process = subprocess.Popen(
            self.command(*args), env=self.env, cwd=self.directory,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, umask=0o077, start_new_session=True)
        with current().abortable(kill_group(process)):
            try:
                if on_line is None:
                    stdout, stderr = process.communicate(stdin_text, timeout=timeout)
                else:
                    stdout, stderr = follow(process, stdin_text, on_line)
            except BaseException:
                stop(process)
                try:
                    process.communicate()
                except (OSError, ValueError):
                    pass
                raise
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)

    def signed_in(self):
        """Signed in with a Claude subscription. Raises ProviderError if Claude Code can't tell."""
        try:
            result = self.run(["auth", "status", "--json"])
            status = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise ProviderError("Couldn't check Claude sign-in. Sign in again to reinstall Claude Code.") from None
        return (result.returncode == 0 and isinstance(status, dict)
                and status.get("loggedIn") is True and status.get("authMethod") == "claude.ai")

    def require_signed_in(self):
        if not self.signed_in():
            raise ProviderError(LOGIN_HELP, sign_in_required=True)

    def logout(self):
        self._sign_in.cancel()
        try:
            result = self.run(["auth", "logout"])
        except ProviderError:
            return "Signed out of Claude."  # Not installed, so there is no login to remove.
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is None or result.returncode != 0:
            raise ProviderError("Claude sign-out couldn't finish. Try again from Settings.")
        return "Signed out of Claude."

    def _cancel_login(self):
        self._sign_in.cancel()

    def enter_code(self, text):
        """Pass the code Claude's page showed (or the page's address) to the waiting sign-in."""
        self._sign_in.enter(text)

    def login(self, on_url, cancelled, timeout=SIGN_IN_SECONDS, on_step=None):
        """Install or update Claude Code, then run `claude auth login`: show its link through
        ``on_url`` and finish with the code ``enter_code`` receives.

        Blocks until Claude Code is signed in; raises ProviderError otherwise. Setting
        ``cancelled`` ends the login and its processes within a second. ``on_step`` receives what
        it's doing before the link exists, as a short sentence for the owner.
        """
        step = on_step or (lambda _text: None)
        if not self.override and self.tools_dir:
            installs.ensure(installs.CLAUDE_CODE, self.tools_dir, update=True, cancelled=cancelled, progress=step)
        if cancelled.is_set():
            raise ProviderError("Claude sign-in cancelled.")
        step("Starting Claude sign-in…")
        if self.signed_in():
            return  # A saved login that still works: nothing to ask.
        status = self._sign_in.run(
            self.command("auth", "login", "--claudeai"), env=self.env, cwd=self.directory, on_url=on_url,
            cancelled=cancelled, timeout=timeout, link_state=code_link,
            prompt=CODE_PROMPT, no_link_seconds=NO_LINK_SECONDS, no_link=NO_LINK)
        if status is None:
            raise ProviderError(NO_LINK + LOGIN_HELP)
        if status != 0 or not self.signed_in():
            raise ProviderError("Claude sign-in wasn't completed. Check that you pasted the newest code. "
                                + LOGIN_HELP)


class ClaudeSubscription(Conversation):
    name = "claude"

    def __init__(self, client, model=None):
        super().__init__()
        self.client = client
        client.require_signed_in()
        # Claude Code resolves an alias such as "sonnet"; ``model`` shows what it resolved to.
        self.model = self._requested = model or DEFAULT_MODEL

    def models(self):
        return list(CHOICES)

    def _user_turns(self, text):
        return [{"role": "user", "content": text}]

    def _result_turns(self, calls, results):
        return [{"role": "user", "content": [
            {"type": "shell_call_output", "call_id": call.id, "output": outputs}
            for call, outputs in zip(calls, results)
        ]}]

    def _send(self, instructions, history, search):
        self.client.require_signed_in()
        args = ["--restricted", "--print", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
                "--json-schema", json.dumps(REPLY_SCHEMA), "--tools", "WebSearch" if search else "",
                *(["--allowedTools", "WebSearch"] if search else []),
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--permission-mode", "dontAsk",
                "--no-session-persistence", "--model", self._requested,
                "--system-prompt", instructions + SYSTEM_SUFFIX.format(tools=TOOLS_NOTE[bool(search)])]
        try:
            result = self.client.run(args, timeout=None, on_line=Writing().line,
                                     stdin_text=json.dumps({"conversation": history}, ensure_ascii=False))
        except OSError:
            raise ProviderError("Claude Code couldn't start. Sign in again to reinstall it.",
                                sign_in_required=True) from None
        try:
            events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            if not all(isinstance(event, dict) for event in events):
                raise ValueError()
            payload = next(event for event in reversed(events) if event.get("type") == "result")
            if result.returncode != 0 or payload.get("is_error"):
                raise ValueError()
            reply = payload["structured_output"]
            text, commands = reply["text"], reply["commands"]
            if (not isinstance(text, str) or not isinstance(commands, list)
                    or any(not isinstance(command, str) or not command.strip() for command in commands)):
                raise ValueError()
        except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
            raise ProviderError(REQUEST_FAILED) from None
        # The model an alias resolved to. A search may add a second model to the usage, so prefer
        # the one named like the request.
        usage = payload.get("modelUsage")
        names = [name for name in usage if isinstance(name, str) and name] if isinstance(usage, dict) else []
        matching = [name for name in names if self._requested in name]
        if len(matching) == 1 or len(names) == 1:
            self.model = (matching or names)[0]
        call_id = uuid.uuid4().hex if commands else None
        items = [{"role": "assistant", "content": {"text": text, "commands": commands, "call_id": call_id}}]
        return Turn(items, text, [Call(call_id, commands)] if commands else [],
                    search=web_search.claude_code(events))


def follow(process, stdin_text, on_line):
    """Feed ``stdin_text``, pass each output line to ``on_line`` as it comes, and return the
    whole (stdout, stderr) once the process ends."""
    errors = []
    reader = threading.Thread(target=lambda: errors.append(process.stderr.read()), daemon=True)
    reader.start()
    if stdin_text is not None:
        def feed():
            try:
                process.stdin.write(stdin_text)
                process.stdin.close()
            except (OSError, ValueError):
                pass
        threading.Thread(target=feed, daemon=True).start()
    lines = []
    for line in process.stdout:
        lines.append(line)
        on_line(line)
    process.wait()
    reader.join()
    return "".join(lines), "".join(errors)


class Writing:
    """Shows the reply's text while Claude writes it. The reply arrives as a JSON answer (its
    structured output), streamed in pieces; the "text" in it is emitted as it grows."""

    def __init__(self):
        self.written = {}   # content block index -> the JSON written so far
        self.shown = ""

    def line(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            return
        event = event.get("event") if isinstance(event, dict) and event.get("type") == "stream_event" else None
        if not isinstance(event, dict):
            return
        kind, index = event.get("type"), event.get("index")
        if kind == "message_start":
            self.written = {}
        delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
        if kind != "content_block_delta" or not isinstance(index, int):
            return
        piece = delta.get("partial_json") if delta.get("type") == "input_json_delta" else (
            delta.get("text") if delta.get("type") == "text_delta" else None)
        if not isinstance(piece, str):
            return
        self.written[index] = self.written.get(index, "") + piece
        text = partial_text(self.written[index].lstrip())
        if text and text.startswith(self.shown) and len(text) > len(self.shown):
            emit(text[len(self.shown):])
            self.shown = text

