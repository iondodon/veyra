"""The Claude subscription, through the official Claude Code client.

Claude Code owns sign-in and token refresh, in its own config directory. Its customizations and
MCP servers are off, and so are its tools, except WebSearch when web search is on: that search runs
at Anthropic under the subscription. It proposes commands as structured data, and Veyra's approval
loop is the only thing that runs them. API billing is never used.

A reply has no time limit: it takes as long as Claude needs, and the owner can stop it from the
chat, which kills Claude Code and everything it started.
"""

import json
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from cancellation import current, kill_group

from . import Call, Conversation, ProviderError, Turn, web_search

DEFAULT_MODEL = "sonnet"
LOGIN_HELP = "Choose Continue with Claude to sign in with your Claude subscription."
REQUEST_FAILED = ("Claude couldn't complete that request. Check your subscription access and usage "
                  "limits, or try signing in again. API billing was not used.")
SIGN_IN_URL = r"https://[^\s\x00-\x20\x7f]+"
# Claude Code hands its browser the link first, then prints a paste-a-code fallback. If only the
# fallback appears, fail clearly instead of waiting out the timeout.
MANUAL_LINK_GRACE_SECONDS = 15
POLL_SECONDS = 0.25
MAX_COMMANDS = 32
MAX_COMMAND_LENGTH = 20000
# Each search and the final structured reply take a step of Claude Code's loop.
STEPS = {False: 3, True: 10}                     # by whether web search is on
OUT_OF_STEPS = ("Claude used all {steps} of its steps before finishing its reply, so Veyra stopped the "
                "request. Try a narrower question or a smaller step. API billing was not used.")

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


def sign_in_callback(url):
    """Classify an official Claude authorization link by where it returns the code.

    "local": Claude Code's loopback server receives the code, so sign-in finishes in the browser
    on the Veyra computer. "manual": the browser shows a code to paste into Claude Code, which a
    background sign-in can't accept. None: not an official authorization link.
    """
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or parsed.hostname not in ("claude.com", "claude.ai")
                or parsed.port is not None or parsed.username or parsed.password
                or parsed.path not in ("/cai/oauth/authorize", "/oauth/authorize")):
            return None
        redirects = parse_qs(parsed.query).get("redirect_uri", [])
        if len(redirects) != 1:
            return None
        redirect = urlsplit(redirects[0])
        if (redirect.scheme == "http" and redirect.hostname in ("localhost", "127.0.0.1")
                and redirect.port and redirect.path == "/callback"):
            return "local"
    except ValueError:
        return None
    return "manual"


def find_binary(env):
    binary = env.get("VEYRA_CLAUDE_BIN") or shutil.which("claude", path=env.get("PATH", ""))
    if not binary and env.get("HOME"):
        candidate = Path(env["HOME"]) / ".local/bin/claude"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            binary = str(candidate)
    if not binary:
        raise ProviderError("Claude Code is needed for Claude subscription access. "
                            "Install it using the instructions in Veyra's README, then try again.")
    return str(Path(binary).expanduser().resolve())


def stop(process):
    """End a process started in its own session, and the rest of its process group, within a second."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)  # Whatever ignored SIGTERM or was left behind.
    except (ProcessLookupError, PermissionError):
        pass
    process.wait()


class ClaudeCode:
    """Claude Code with a private config directory and a filtered environment."""

    def __init__(self, claude_dir, env):
        self.binary = find_binary(env)
        self.directory = Path(claude_dir).expanduser().resolve()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self.env = {name: env[name] for name in PASSED_ENVIRONMENT if name in env}
        self.env.update(CLAUDE_CONFIG_DIR=str(self.directory), CLAUDE_CODE_SAFE_MODE="1",
                        BROWSER="/bin/true", NO_COLOR="1", TERM="dumb", DISABLE_AUTOUPDATER="1")
        self._lock = threading.Lock()
        self._login = None                    # the running `auth login` process
        self._stop_login = threading.Event()  # set by logout()

    def command(self, *args):
        return [self.binary, "--safe-mode", "--setting-sources", "", *args]

    def run(self, args, *, timeout=15, stdin_text=None):
        """Run Claude Code to the end. ``timeout=None`` waits until it finishes or the owner stops
        the request (raises ``Cancelled``); a timeout raises ``subprocess.TimeoutExpired``."""
        process = subprocess.Popen(
            self.command(*args), env=self.env, cwd=self.directory,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, umask=0o077, start_new_session=True)
        with current().abortable(kill_group(process)):
            try:
                stdout, stderr = process.communicate(stdin_text, timeout=timeout)
            except BaseException:
                stop(process)
                process.communicate()
                raise
        return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)

    def signed_in(self):
        """Signed in with a Claude subscription. Raises ProviderError if Claude Code can't tell."""
        try:
            result = self.run(["auth", "status", "--json"])
            status = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            raise ProviderError("Couldn't check Claude sign-in. Install or update Claude Code and try again.") from None
        return (result.returncode == 0 and isinstance(status, dict)
                and status.get("loggedIn") is True and status.get("authMethod") == "claude.ai")

    def require_signed_in(self):
        if not self.signed_in():
            raise ProviderError(LOGIN_HELP, sign_in_required=True)

    def logout(self):
        self._cancel_login()
        try:
            result = self.run(["auth", "logout"])
        except (OSError, subprocess.TimeoutExpired):
            result = None
        if result is None or result.returncode != 0:
            raise ProviderError("Claude sign-out couldn't finish. Try again from Settings.")
        return "Signed out of Claude."

    def _cancel_login(self):
        with self._lock:
            self._stop_login.set()
            process = self._login
        if process is not None:
            stop(process)

    def login(self, on_url, cancelled, timeout=300):
        """Run `claude auth login` and pass on the link that finishes on this computer.

        Blocks until Claude Code is signed in; raises ProviderError otherwise. Setting
        ``cancelled`` ends the login and its processes within a second.
        """
        self._stop_login.clear()

        def check():
            if cancelled.is_set() or self._stop_login.is_set():
                raise ProviderError("Claude sign-in cancelled.")

        announced = set()
        manual_seen_at = None

        def offer(url):
            nonlocal manual_seen_at
            kind = sign_in_callback(url)
            if kind == "manual" and manual_seen_at is None:
                manual_seen_at = time.monotonic()
            if kind == "local" and url not in announced:
                announced.add(url)
                check()
                on_url(url)

        process = capture = None
        try:
            # Claude Code passes its loopback-callback link to $BROWSER. A private script records
            # it, so Veyra can show it instead of a browser opening wherever Veyra runs.
            capture = tempfile.TemporaryDirectory(dir=self.directory, prefix=".veyra-sign-in-",
                                                  ignore_cleanup_errors=True)
            handoff = Path(capture.name) / "urls"
            opener = Path(capture.name) / "open-sign-in"
            descriptor = os.open(opener, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o700)
            with os.fdopen(descriptor, "w", encoding="utf-8") as script:
                script.write("#!/bin/sh\nprintf '%s\\n' \"$@\" >> " + shlex.quote(str(handoff)) + "\n")
            with self._lock:
                check()
                process = subprocess.Popen(
                    self.command("auth", "login", "--claudeai"), env={**self.env, "BROWSER": str(opener)},
                    cwd=self.directory, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, umask=0o077, start_new_session=True)
                self._login = process
            deadline = time.monotonic() + timeout
            pending = ""
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while time.monotonic() < deadline:
                    check()
                    try:
                        with open(handoff, "rb") as handed:
                            received = handed.read(65536).decode("utf-8", "replace")
                    except FileNotFoundError:
                        received = ""
                    # Skip a last line the opener may still be writing.
                    for line in received[:received.rfind("\n") + 1].splitlines():
                        if re.fullmatch(SIGN_IN_URL, line.strip()):
                            offer(line.strip())
                    if (not announced and manual_seen_at is not None
                            and time.monotonic() - manual_seen_at >= MANUAL_LINK_GRACE_SECONDS):
                        raise ProviderError("Claude Code didn't provide a sign-in link that Veyra can "
                                            "complete. Update Claude Code and try again. " + LOGIN_HELP)
                    if not selector.select(timeout=min(POLL_SECONDS, max(0, deadline - time.monotonic()))):
                        continue
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        break
                    pending = (pending + chunk.decode("utf-8", "replace"))[-32768:]
                    # Claude Code prints OSC hyperlinks as well as plain links. Only complete
                    # authorization links are passed on, never its other output.
                    for match in re.finditer(SIGN_IN_URL + r"(?=[\s\x00-\x20\x7f])", pending):
                        offer(match[0])
            while process.poll() is None:
                check()
                if time.monotonic() >= deadline:
                    break
                try:
                    process.wait(timeout=POLL_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            check()
            if process.poll() is None:
                raise ProviderError("Claude sign-in timed out. " + LOGIN_HELP)
            if process.returncode != 0 or not self.signed_in():
                raise ProviderError("Claude sign-in wasn't completed. " + LOGIN_HELP)
        except (OSError, subprocess.SubprocessError):
            raise ProviderError("Claude sign-in couldn't finish. " + LOGIN_HELP) from None
        finally:
            if process is not None:
                stop(process)
                process.stdout.close()
                with self._lock:
                    if self._login is process:
                        self._login = None
            if capture is not None:
                capture.cleanup()


class ClaudeSubscription(Conversation):
    name = "claude"

    def __init__(self, client, model=None):
        super().__init__()
        self.client = client
        client.require_signed_in()
        # Claude Code resolves an alias such as "sonnet"; ``model`` shows what it resolved to.
        self.model = self._requested = model or DEFAULT_MODEL

    def _user_turns(self, text):
        return [{"role": "user", "content": text}]

    def _result_turns(self, calls, results):
        return [{"role": "user", "content": [
            {"type": "shell_call_output", "call_id": call.id, "output": outputs}
            for call, outputs in zip(calls, results)
        ]}]

    def _send(self, instructions, history, search):
        self.client.require_signed_in()
        steps = STEPS[bool(search)]
        args = ["--restricted", "--print", "--output-format", "stream-json", "--verbose",
                "--json-schema", json.dumps(REPLY_SCHEMA), "--tools", "WebSearch" if search else "",
                *(["--allowedTools", "WebSearch"] if search else []),
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}', "--permission-mode", "dontAsk",
                "--no-session-persistence", "--max-turns", str(steps), "--model", self._requested,
                "--system-prompt", instructions + SYSTEM_SUFFIX.format(tools=TOOLS_NOTE[bool(search)])]
        try:
            result = self.client.run(args, timeout=None,
                                     stdin_text=json.dumps({"conversation": history}, ensure_ascii=False))
        except OSError:
            raise ProviderError("Claude Code couldn't start. Install or update it, then try again.") from None
        try:
            events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            if not all(isinstance(event, dict) for event in events):
                raise ValueError()
            payload = next(event for event in reversed(events) if event.get("type") == "result")
            if payload.get("subtype") == "error_max_turns":
                raise ProviderError(OUT_OF_STEPS.format(steps=steps))
            if result.returncode != 0 or payload.get("is_error"):
                raise ValueError()
            reply = payload["structured_output"]
            text, commands = reply["text"], reply["commands"]
            if (not isinstance(text, str) or not isinstance(commands, list) or len(commands) > MAX_COMMANDS
                    or any(not isinstance(command, str) or not command.strip() or len(command) > MAX_COMMAND_LENGTH
                           for command in commands)):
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
