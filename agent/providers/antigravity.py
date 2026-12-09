"""The Gemini subscription, through Google's official Antigravity CLI (`agy`).

Google's terms allow its Gemini sign-in only in Google's own clients, so Veyra never touches the
tokens: it runs the official CLI, which signs in, refreshes and stores its login itself. Veyra
gives it a private home folder (``state/secrets/gemini/home``) with the system keyring out of reach
(on macOS, the Keychain: see desktop.py), so that login, and everything else the CLI saves, stays
apart from the owner's own `agy`.

Sign-in works from any device: Veyra shows Google's sign-in link, and the page it ends on shows a
code that the owner pastes back into Veyra.

Each request runs the CLI once, as a custom agent granted only ``finish`` (the structured reply)
and, when web search is on, ``search_web``, which runs at Google. Every other action is denied by
permission rules as well. Veyra stops the run if the CLI didn't load that agent in review mode, or
if the model starts any other tool. Commands come back as data for Veyra's own approval loop. Each run's saved conversation is
deleted afterwards. A reply has no time limit; Stop ends the CLI and everything it started.
"""

import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import parse_qs, urlsplit
import uuid

from cancellation import current, kill_group

from . import Call, Conversation, ProviderError, Turn, desktop, installs, web_search
from .code_sign_in import CodeSignIn, stop

DEFAULT_MODEL = "gemini-4-hydrogen-high"
LOGIN_HELP = "Choose Continue with Gemini to sign in with your Google account."
REQUEST_FAILED = ("Gemini couldn't complete that request. Check your plan's access and usage limits, or "
                  "try signing in again. API billing was not used.")
USAGE_LIMIT = "Your Gemini plan's usage limit is reached{resets}. API billing was not used."
NOT_VEYRAS_AGENT = ("The Antigravity CLI didn't run with Veyra's agent settings, so Veyra stopped the request. "
                    "Sign in again to update the CLI, then try again.")
OTHER_TOOL = "Gemini tried to use a tool that Veyra doesn't allow, so Veyra stopped the request. Try again."
QUOTA = re.compile(r"quota|usage limit|rate limit|resource.exhausted", re.IGNORECASE)
RESETS = re.compile(r"\bresets in ((?:\d+[hms]){1,3})\b", re.IGNORECASE)
SIGN_IN_SECONDS = 15 * 60
MAX_COMMANDS = 32
MAX_COMMAND_LENGTH = 20000
AGENT = "veyra"
REPLY_TOOL = "finish"         # how the CLI returns structured output
SEARCH_TOOL = "search_web"
NO_KEYRING = "unix:path=/dev/null/veyra-no-keyring"  # Linux: no session bus, so agy keeps its login in a file

# Never pass API keys, custom endpoints or the owner's own config folders to the CLI.
PASSED_ENVIRONMENT = (
    "PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TMPDIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
)
# Settings for each run only. Deny rules apply in every mode, whatever else is configured.
SETTINGS = {
    "agentMode": "",
    "toolPermission": "request-review",
    "modelProvider": "",
    "allowNonWorkspaceAccess": False,
    "permissions": {"allow": [], "ask": [], "deny": [
        "command(*)", "unsandboxed(*)", "read_file(*)", "write_file(*)",
        "read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)",
    ]},
}
REPLY_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "commands": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["text", "commands"],
}
INSTRUCTIONS_SUFFIX = (
    "\n\nReturn the response as structured data: text is your reply; commands is a list of proposed "
    "shell commands, or an empty list. {tools} Veyra executes commands only after the user approves, "
    "then supplies their results in the next turn. Never claim commands were executed before "
    "receiving their results. The JSON conversation in the message contains earlier turns and the "
    "latest user turn."
)
TOOLS_NOTE = {
    False: "You have no tools besides returning your reply, and web search is off.",
    True: "Your only other tool is search_web, Google's web search, which needs no approval.",
}

# Sign-in -------------------------------------------------------------------------------------
# `agy acp --login` prints Google's sign-in link and reads the code that the page it ends on
# (antigravity.google/oauth-callback) shows.
GOOGLE_HOST = "accounts.google.com"
GOOGLE_PATHS = ("/o/oauth2/auth", "/o/oauth2/v2/auth")
CODE_PAGE = "https://antigravity.google/oauth-callback"
STATE_PART = re.compile(r"[A-Za-z0-9._~-]{8,512}")
CODE_PART = re.compile(r"[A-Za-z0-9._~+/=-]{10,2048}")
NOT_A_CODE = "That isn't a Gemini sign-in code. Copy the whole code the sign-in page showed and paste it again."
NO_LINK = "The Antigravity CLI didn't show a sign-in link that Veyra can use. Try again in a moment. "


def google_link(url):
    """The state of Google's sign-in link for the Antigravity CLI, or None for any other link."""
    try:
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.hostname != GOOGLE_HOST or parts.port or parts.username
                or parts.password or parts.fragment or parts.path not in GOOGLE_PATHS):
            return None
        query = parse_qs(parts.query)
        if query.get("redirect_uri") != [CODE_PAGE] or len(query.get("client_id", [])) != 1:
            return None
        states = query.get("state", [])
        if not states:
            return ""
        return states[0] if len(states) == 1 and STATE_PART.fullmatch(states[0]) else None
    except ValueError:
        return None


def read_code(text):
    """The code to write back, and the state it carries: from the code itself or the page's address."""
    if not isinstance(text, str) or len(text) > 4096 or re.search(r"[\s\x00-\x1f\x7f]", text.strip()):
        return None
    text = text.strip()
    state = None
    if text.startswith(CODE_PAGE + "?"):
        query = parse_qs(urlsplit(text).query)
        codes, states = query.get("code", []), query.get("state", [])
        if len(codes) != 1 or len(states) > 1:
            return None
        text, state = codes[0], (states[0] if states else None)
    return (text, state) if CODE_PART.fullmatch(text) else None


class Antigravity:
    """The Antigravity CLI with a private home folder and a filtered environment.

    The binary is ``VEYRA_AGY_BIN`` when set, else Veyra's own copy in ``tools_dir``, which
    sign-in downloads when it's missing and updates when there's a newer release.
    """

    code_shown_by = "Google"
    pastes = "code"

    def __init__(self, directory, env, tools_dir=None):
        self.override = env.get("VEYRA_AGY_BIN") or None
        self.tools_dir = tools_dir
        self.directory = Path(directory).expanduser().resolve()
        self.home = self.directory / "home"
        self.work = self.directory / "work"
        self.env = {name: env[name] for name in PASSED_ENVIRONMENT if name in env}
        self.env.update(HOME=str(self.home), DBUS_SESSION_BUS_ADDRESS=NO_KEYRING, NO_COLOR="1", TERM="dumb",
                        AGY_CLI_DISABLE_AUTO_UPDATE="true", BROWSER=desktop.NO_BROWSER)
        self._sign_in = CodeSignIn("Gemini", LOGIN_HELP, read_code, NOT_A_CODE)

    def prepare(self):
        for folder in (self.directory, self.home, self.work):
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            folder.chmod(0o700)

    @property
    def binary(self):
        if self.override:
            return str(Path(self.override).expanduser().resolve())
        installed = installs.current(installs.ANTIGRAVITY, self.tools_dir) if self.tools_dir else None
        if installed is None:
            raise ProviderError("The Antigravity CLI isn't installed yet. " + LOGIN_HELP, sign_in_required=True)
        return str(installed)

    def missing_client(self):
        """The client sign-in has to download first, or None."""
        if self.override or not self.tools_dir or installs.current(installs.ANTIGRAVITY, self.tools_dir):
            return None
        return installs.ANTIGRAVITY.label

    def command(self, *args):
        return desktop.confined([self.binary, *args], keychain=False)

    def run(self, args, *, timeout=30):
        """Run the CLI to the end with no input; a timeout raises ``subprocess.TimeoutExpired``."""
        self.prepare()
        process = subprocess.Popen(self.command(*args), env=self.env, cwd=self.work, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, umask=0o077,
                                   start_new_session=True)
        try:
            output, _ = process.communicate(timeout=timeout)
        except BaseException:
            stop(process)
            process.communicate()
            raise
        return subprocess.CompletedProcess(args, process.returncode, output, "")

    def signed_in(self):
        """Signed in to Google. Raises ProviderError if the CLI can't tell."""
        try:
            result = self.run(["models"])
        except (OSError, subprocess.TimeoutExpired):
            raise ProviderError("Couldn't check Gemini sign-in. Sign in again to reinstall the Antigravity CLI.") from None
        if result.returncode == 0:
            return True
        if "sign in" in result.stdout.lower():
            return False
        raise ProviderError("Couldn't check Gemini sign-in. Check the internet connection and try again.")

    def require_signed_in(self):
        if not self.signed_in():
            raise ProviderError(LOGIN_HELP, sign_in_required=True)

    def logout(self):
        """Forget the login: it lives only in Veyra's private home folder for the CLI."""
        self._sign_in.cancel()
        shutil.rmtree(self.home, ignore_errors=True)
        if self.home.exists():
            raise ProviderError("Gemini sign-out couldn't finish. Try again from Settings.")
        return "Signed out of Gemini."

    def enter_code(self, text):
        self._sign_in.enter(text)

    def login(self, on_url, cancelled, timeout=SIGN_IN_SECONDS, on_step=None):
        """Install or update the CLI, then run `agy acp --login`: show Google's link through
        ``on_url`` and finish with the code ``enter_code`` receives.

        Blocks until the CLI is signed in; raises ProviderError otherwise. Setting ``cancelled``
        ends the login and its processes within a second. ``on_step`` receives what it's doing
        before the link exists, as a short sentence for the owner.
        """
        step = on_step or (lambda _text: None)
        if not self.override and self.tools_dir:
            installs.ensure(installs.ANTIGRAVITY, self.tools_dir, update=True, cancelled=cancelled, progress=step)
        if cancelled.is_set():
            raise ProviderError("Gemini sign-in cancelled.")
        step("Starting Gemini sign-in…")
        if self.signed_in():
            return
        # After the code, `acp` would go on to serve its protocol on stdin: the input ends there.
        status = self._sign_in.run(self.command("acp", "--login"), env=self.env, cwd=self.work, on_url=on_url,
                                   cancelled=cancelled, timeout=timeout, link_state=google_link, close_input=True)
        if status is None:
            raise ProviderError(NO_LINK + LOGIN_HELP)
        if not self.signed_in():
            raise ProviderError("Gemini sign-in wasn't completed. Check that you pasted the newest code. "
                                + LOGIN_HELP)

    # One request ---------------------------------------------------------------------------

    def ask(self, instructions, prompt, model, search):
        """Run one turn as Veyra's agent. Returns the stream's events and its final result."""
        self.prepare()
        allowed = {REPLY_TOOL, SEARCH_TOOL} if search else {REPLY_TOOL}
        agent = self.work / ".agents/agents" / f"{AGENT}.md"
        agent.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        agent.write_text(agent_file(sorted(allowed), instructions + INSTRUCTIONS_SUFFIX.format(tools=TOOLS_NOTE[search])),
                         encoding="utf-8")
        args = self.command("-p=", "--agent", AGENT, "--model", model, "--disable-slash-commands",
                            "--input-format", "stream-json", "--output-format", "stream-json",
                            "--json-schema", json.dumps(REPLY_SCHEMA), "--settings", json.dumps(SETTINGS))
        message = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
        process = subprocess.Popen(args, env=self.env, cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, umask=0o077, start_new_session=True)
        events, conversation, checked = [], None, False
        try:
            with current().abortable(kill_group(process)):
                try:
                    process.stdin.write(message.encode("utf-8"))
                    process.stdin.close()
                    for line in process.stdout:
                        if b"authentication required" in line.lower():
                            raise ProviderError(LOGIN_HELP, sign_in_required=True)
                        event = parse_event(line)
                        if event is None:
                            continue
                        conversation = conversation or event_conversation(event)
                        problem = refused(event, allowed)
                        if problem:
                            raise ProviderError(problem)
                        checked = checked or event.get("event") == "init"
                        events.append(event)
                        if event.get("event") == "result":
                            result = event.get("result") if isinstance(event.get("result"), dict) else {}
                            if not checked and result.get("status") == "SUCCESS":
                                raise ProviderError(NOT_VEYRAS_AGENT)  # A reply from an unchecked agent.
                            break
                    process.stdout.close()
                    process.wait()
                except BaseException:
                    stop(process)
                    raise
        finally:
            stop(process)
            for pipe in (process.stdin, process.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass
            self.forget(conversation)
        result = events[-1].get("result") if events and events[-1].get("event") == "result" else None
        if not isinstance(result, dict):
            raise ProviderError(REQUEST_FAILED)
        return events, result

    def forget(self, conversation):
        """Delete the conversation the CLI saved for a run: Veyra keeps the history itself."""
        if not isinstance(conversation, str) or not re.fullmatch(r"[0-9a-f-]{36}", conversation):
            return
        try:
            self.run(["conversations", "clean", "--yes", conversation], timeout=30)
        except (OSError, subprocess.TimeoutExpired, ProviderError):
            pass
        cli = self.home / ".gemini/antigravity-cli"
        shutil.rmtree(cli / "brain" / conversation, ignore_errors=True)
        (cli / "presence" / f"{conversation}.lock").unlink(missing_ok=True)


def agent_file(tools, instructions):
    listed = "".join(f"  - {tool}\n" for tool in tools)
    return ("---\n"
            f"name: {AGENT}\n"
            "description: Veyra's model. Replies as structured data and proposes shell commands without running them.\n"
            f"tools:\n{listed}"
            "mainAgent: true\n"
            "subagent: false\n"
            "---\n" + instructions + "\n")


def parse_event(line):
    try:
        event = json.loads(line)
    except ValueError:
        return None  # Diagnostics share the stream; only events matter.
    return event if isinstance(event, dict) else None


def event_conversation(event):
    for key in ("init", "step_update", "result"):
        payload = event.get(key)
        if isinstance(payload, dict) and isinstance(payload.get("conversation_id"), str):
            return payload["conversation_id"]
    return event.get("conversation_id") if isinstance(event.get("conversation_id"), str) else None


def refused(event, allowed):
    """Why the run must stop, or None.

    The ``init`` event must name Veyra's agent and review mode. Its ``tools`` lists every tool the
    CLI has, not the agent's grants, so it isn't checked. Each tool step must use a tool in
    ``allowed``; ``finish`` arrives as a step of its own type, not as a tool step.
    """
    kind = event.get("event")
    if kind == "init":
        init = event.get("init") if isinstance(event.get("init"), dict) else {}
        if init.get("agent") != AGENT or init.get("permission_mode") != SETTINGS["toolPermission"]:
            return NOT_VEYRAS_AGENT
    step = event.get("step_update")
    if kind == "step_update" and isinstance(step, dict) and step.get("step_type") == "tool" \
            and step.get("tool_name") not in allowed:
        return OTHER_TOOL
    return None


def failure(error):
    """The owner's message for a run that ended in ``error``. Only a usage limit is explained: the
    CLI's other errors may hold details that don't belong in the chat."""
    if not isinstance(error, str) or not QUOTA.search(error):
        return REQUEST_FAILED
    resets = RESETS.search(error)
    return USAGE_LIMIT.format(resets=f"; it resets in {resets.group(1)}" if resets else "")


class GeminiPlan(Conversation):
    name = "gemini_plan"

    def __init__(self, client, model=None):
        super().__init__()
        self.client = client
        client.require_signed_in()
        self.model = model or DEFAULT_MODEL

    def _user_turns(self, text):
        return [{"role": "user", "content": text}]

    def _result_turns(self, calls, results):
        return [{"role": "user", "content": [
            {"type": "shell_call_output", "call_id": call.id, "output": outputs}
            for call, outputs in zip(calls, results)
        ]}]

    def _send(self, instructions, history, search):
        self.client.require_signed_in()
        try:
            events, result = self.client.ask(instructions, json.dumps({"conversation": history}, ensure_ascii=False),
                                             self.model, bool(search))
        except OSError:
            raise ProviderError("The Antigravity CLI couldn't start. Sign in again to reinstall it.",
                                sign_in_required=True) from None
        if result.get("status") != "SUCCESS":
            error = result.get("error") if isinstance(result.get("error"), str) else ""
            if "auth" in error.lower():
                raise ProviderError(LOGIN_HELP, sign_in_required=True)
            raise ProviderError(failure(error))
        reply = result.get("structured_output")
        text = reply.get("text") if isinstance(reply, dict) else None
        commands = reply.get("commands") if isinstance(reply, dict) else None
        if (not isinstance(text, str) or not isinstance(commands, list) or len(commands) > MAX_COMMANDS
                or any(not isinstance(command, str) or not command.strip() or len(command) > MAX_COMMAND_LENGTH
                       for command in commands)):
            raise ProviderError(REQUEST_FAILED)
        call_id = uuid.uuid4().hex if commands else None
        items = [{"role": "assistant", "content": {"text": text, "commands": commands, "call_id": call_id}}]
        return Turn(items, text, [Call(call_id, commands)] if commands else [],
                    search=web_search.antigravity(events))
