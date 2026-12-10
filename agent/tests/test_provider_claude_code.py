import json
import os
from pathlib import Path
import shlex
import threading
import time
import unittest
from unittest.mock import patch

from test_provider_support import context, gone, temp_dir, temp_vault

from cancellation import Cancellation, Cancelled, scope

import providers
from providers import CommandResult, ProviderError, claude_code, desktop
from providers.claude_code import ClaudeCode, ClaudeSubscription, REQUEST_FAILED, code_link, pasted_code

STATE = "state-fixture-1234"
AUTHORIZE = f"https://claude.com/cai/oauth/authorize?code=true&code_challenge=fixture&state={STATE}&redirect_uri="
LOCAL_URL = AUTHORIZE + "http%3A%2F%2Flocalhost%3A45454%2Fcallback"
CODE_PAGE = "https://platform.claude.com/oauth/code/callback"
CODE_URL = AUTHORIZE + "https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
SHORT_URL = "https://claude.ai/oauth/authorize?1abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQ"  # packed, no state
GOOD_CODE = "good-code-1234#" + STATE
SIGNED_IN = '{"loggedIn":true,"authMethod":"claude.ai"}'

# Like `claude auth login --claudeai`: hand $BROWSER the link that only finishes on this computer,
# print the code-page link and a prompt, then read the code. Claude Code itself exchanges it.
CLAUDE_CODE_LOGIN = f"""echo 'Private diagnostic that must not be shown'
"$BROWSER" '{LOCAL_URL}'
echo 'https://evil.example/oauth/authorize?token=private'
echo "Browser didn't open? Use the url below to sign in (c to copy)"
echo ''
printf '\\033]8;;%s\\007{CODE_URL}\\033]8;;\\007\\n' '{CODE_URL}'
echo ''
printf 'Paste code here if prompted > '
read -r code
printf '%s\\n' "$code" > "$dir/pasted"
if [ "$code" = "good-code-1234#{STATE}" ]; then
  echo '{SIGNED_IN}' > "$dir/status"; echo 'Login successful.'; exit 0
fi
echo 'Login failed: Request failed with status code 400'; exit 1
"""

# A stand-in for the claude binary. It records each call (arguments, umask, environment and
# stdin) and answers from files the test writes into its directory.
FAKE_CLAUDE = """#!/bin/sh
dir=%(dir)s
n=$(cat "$dir/count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$dir/count"
call="$dir/call.$n"
for arg in "$@"; do printf '%%s\\0' "$arg"; done > "$call.args"
umask > "$call.umask"
env > "$call.env"
case " $* " in
  *" auth status "*) cat "$dir/status" 2>/dev/null; exit "$(cat "$dir/status.code" 2>/dev/null || echo 0)" ;;
  *" auth logout "*) echo "private credential diagnostics"; exit "$(cat "$dir/logout.code" 2>/dev/null || echo 0)" ;;
  *" auth login "*) . "$dir/login.sh" ;;
  *" --print "*)
    cat > "$call.stdin"
    p=$(cat "$dir/prints" 2>/dev/null || echo 0); p=$((p + 1)); echo "$p" > "$dir/prints"
    if [ -f "$dir/reply.$p.sleep" ]; then
      sleep "$(cat "$dir/reply.$p.sleep")" & echo "$!" > "$dir/reply.$p.child"; wait
    fi
    cat "$dir/reply.$p"; exit "$(cat "$dir/reply.$p.code" 2>/dev/null || echo 0)" ;;
esac
"""


def reply(text="Hello", commands=None, events=(), **fields):
    """Claude Code's stream-json output: its start, any events of the turn, then the result."""
    result = {"type": "result", "subtype": "success", "is_error": False,
              "structured_output": {"text": text, "commands": commands or []},
              "modelUsage": {"claude-sonnet-fixture": {}}, **fields}
    return "\n".join(json.dumps(event) for event in [{"type": "system", "subtype": "init"}, *events, result]) + "\n"


def searched(call_id, query, pages=None, *, links_text=None, error=False):
    """The events of one WebSearch call: the model's tool call and the tool's result.

    ``pages`` become structured ``tool_use_result`` data; ``links_text`` is the result text instead.
    """
    call = {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": call_id, "name": "WebSearch", "input": {"query": query}}]}}
    text = links_text if links_text is not None else f'Web search results for query: "{query}"'
    result = {"type": "user", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": text, **({"is_error": True} if error else {})}]}}
    if pages is not None:
        result["tool_use_result"] = {"query": query, "results": [{"tool_use_id": "srvtoolu_1", "content": pages}]}
    return [call, result]


def ran(command, stdout=""):
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=0)


class ClaudeCodeTests(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self)
        self.fake = self.root / "fake"
        self.fake.mkdir()
        binary = self.root / "bin/claude"
        binary.parent.mkdir()
        binary.write_text(FAKE_CLAUDE % {"dir": shlex.quote(str(self.fake))})
        binary.chmod(0o755)
        self.env = {"HOME": str(self.root), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "VEYRA_CLAUDE_BIN": str(binary)}
        self.claude_dir = self.root / "secrets/claude"
        self.vault = temp_vault(self)
        self.write("status", SIGNED_IN)

    def write(self, name, content):
        (self.fake / name).write_text(content)

    def client(self, env=None):
        return ClaudeCode(self.claude_dir, env or self.env)

    def context(self, **env):
        return context(self.vault, {**self.env, **env}, self.claude_dir)

    def calls(self):
        count = int((self.fake / "count").read_text()) if (self.fake / "count").exists() else 0
        return [self.call(n) for n in range(1, count + 1)]

    def call(self, n):
        prefix = self.fake / f"call.{n}"
        stdin = Path(f"{prefix}.stdin")
        return {
            "args": Path(f"{prefix}.args").read_bytes().split(b"\0")[:-1],
            "umask": Path(f"{prefix}.umask").read_text().strip(),
            "env": dict(line.split("=", 1) for line in Path(f"{prefix}.env").read_text().splitlines() if "=" in line),
            "stdin": json.loads(stdin.read_text()) if stdin.exists() else None,
        }

    def args(self, call):
        return [arg.decode() for arg in call["args"]]

    # The client ---------------------------------------------------------------------------

    def test_environment_excludes_api_keys_and_overrides(self):
        env = {**self.env, "ANTHROPIC_API_KEY": "secret-api-key", "OPENAI_API_KEY": "other-key",
               "ANTHROPIC_AUTH_TOKEN": "secret-token", "CLAUDE_CODE_OAUTH_TOKEN": "override",
               "ANTHROPIC_BASE_URL": "https://wrong.example", "CLAUDE_CODE_USE_BEDROCK": "1",
               "CLAUDE_CONFIG_DIR": "/wrong/global/store", "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "100",
               "HTTPS_PROXY": "http://proxy.test:3128"}
        client = self.client(env)
        self.assertTrue(client.signed_in())
        for passed in (client.env, self.calls()[-1]["env"]):
            self.assertFalse([name for name in passed if name.startswith(
                ("ANTHROPIC_", "OPENAI_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_", "CLAUDE_CODE_API_KEY"))])
            self.assertEqual(passed["CLAUDE_CONFIG_DIR"], str(self.claude_dir.resolve()))
            self.assertEqual((passed["CLAUDE_CODE_SAFE_MODE"], passed["NO_COLOR"], passed["TERM"],
                              passed["DISABLE_AUTOUPDATER"]), ("1", "1", "dumb", "1"))
            self.assertEqual(passed["HTTPS_PROXY"], "http://proxy.test:3128")
        self.assertEqual(self.claude_dir.stat().st_mode & 0o777, 0o700)

    def test_binary_is_the_override_or_veyras_own_copy(self):
        binary = Path(self.env["VEYRA_CLAUDE_BIN"])
        self.assertEqual(self.client().binary, str(binary.resolve()))
        tools = self.root / "tools"
        env = {"PATH": str(binary.parent), "HOME": str(self.root)}
        client = ClaudeCode(self.claude_dir, env, tools)
        with self.assertRaises(ProviderError) as raised:
            client.binary  # Claude Code on PATH is not used: Veyra runs its own copy.
        self.assertTrue(raised.exception.sign_in_required)
        self.assertEqual(client.missing_client(), "Claude Code")
        installed = tools / "claude-code/2.1.400/claude"
        installed.parent.mkdir(parents=True)
        installed.write_text(binary.read_text())
        installed.chmod(0o755)
        (tools / "claude-code/current").write_text("2.1.400\n")
        self.assertEqual(Path(client.binary).resolve(), installed.resolve())  # macOS: /var is /private/var.
        self.assertIsNone(client.missing_client())

    def test_sign_in_installs_or_updates_claude_code_first(self):
        tools = self.root / "tools"
        client = ClaudeCode(self.claude_dir, {"PATH": self.env["PATH"], "HOME": str(self.root)}, tools)
        cancelled, order = threading.Event(), []

        def ensure(client_kind, folder, *, update, cancelled, progress):
            order.append((client_kind.name, folder, update))
            progress("Downloading Claude Code: 48 of 112 MB")
            installed = folder / "claude-code/2.1.400/claude"
            installed.parent.mkdir(parents=True, exist_ok=True)
            installed.write_text(Path(self.env["VEYRA_CLAUDE_BIN"]).read_text())
            installed.chmod(0o755)
            (folder / "claude-code/current").write_text("2.1.400\n")
            return installed

        steps = []
        with patch.object(claude_code.installs, "ensure", side_effect=ensure):
            client.login(lambda _url: None, cancelled, timeout=5, on_step=steps.append)  # Signed in already.
        self.assertEqual(order, [("claude-code", tools, True)])
        self.assertEqual(steps, ["Downloading Claude Code: 48 of 112 MB", "Starting Claude sign-in…"])
        failing = ProviderError("Veyra couldn't download Claude Code, which this subscription needs.")
        with patch.object(claude_code.installs, "ensure", side_effect=failing), \
                self.assertRaisesRegex(ProviderError, "couldn't download Claude Code"):
            client.login(lambda _url: None, cancelled, timeout=5)

    def test_only_claude_subscription_authentication_is_accepted(self):
        client = self.client()
        for method in ("api_key", "api_key_helper", "third_party", "oauth_token", "none", "claude.ai"):
            self.write("status", json.dumps({"loggedIn": True, "authMethod": method}))
            self.assertEqual(client.signed_in(), method == "claude.ai")
        call = self.calls()[-1]
        self.assertEqual(self.args(call), ["--safe-mode", "--setting-sources", "", "auth", "status", "--json"])
        self.assertEqual(call["umask"], "0077")

    def test_expired_or_unreadable_status_is_not_a_subscription(self):
        client = self.client()
        self.write("status", '{"loggedIn":false,"authMethod":"none"}')
        self.write("status.code", "1")
        self.assertFalse(client.signed_in())
        self.assertFalse(providers.signed_in("claude", self.context()))
        self.write("status", "secret credential diagnostics")
        with self.assertRaisesRegex(ProviderError, "Couldn't check Claude") as raised:
            client.signed_in()
        self.assertNotIn("secret", str(raised.exception))
        self.assertFalse(providers.signed_in("claude", self.context()))

    def test_logout_uses_the_official_client_with_isolated_credentials(self):
        self.assertEqual(self.client().logout(), "Signed out of Claude.")
        call = self.calls()[-1]
        self.assertEqual(self.args(call), ["--safe-mode", "--setting-sources", "", "auth", "logout"])
        self.assertEqual(call["env"]["CLAUDE_CONFIG_DIR"], str(self.claude_dir.resolve()))
        self.assertEqual(call["umask"], "0077")

    def test_failed_logout_keeps_cli_diagnostics_private(self):
        self.write("logout.code", "1")
        with self.assertRaisesRegex(ProviderError, "Settings") as raised:
            self.client().logout()
        self.assertNotIn("private", str(raised.exception))

    # The provider -------------------------------------------------------------------------

    def test_subscription_is_used_without_an_api_key(self):
        provider = providers.create("claude", self.context(ANTHROPIC_API_KEY="sk-paid-key"))
        self.assertEqual((provider.name, provider.model), ("claude", "sonnet"))
        self.assertEqual(providers.create("claude", self.context(CLAUDE_SUBSCRIPTION_MODEL="opus")).model, "opus")
        self.assertTrue(providers.signed_in("claude", self.context()))

    def test_commands_and_results_round_trip_without_cli_tools(self):
        self.write("reply.1", reply("I'll check.", ["pwd"]))
        self.write("reply.2", reply("Done"))
        provider = providers.create("claude", self.context())
        first = provider.ask("Veyra instructions", "Where are we?")
        self.assertEqual((first.text, first.commands), ("I'll check.", ["pwd"]))
        second = provider.report("Veyra instructions", [ran("pwd", "/fixture")])
        self.assertEqual((second.text, second.commands), ("Done", []))
        self.assertEqual(provider.model, "claude-sonnet-fixture")
        prints = [call for call in self.calls() if call["stdin"] is not None]
        self.assertEqual(len(prints), 2)
        command = self.args(prints[-1])
        self.assertEqual(command[:3], ["--safe-mode", "--setting-sources", ""])
        for flag in ("--restricted", "--print", "--no-session-persistence", "--strict-mcp-config"):
            self.assertIn(flag, command)
        for flag, value in (("--tools", ""), ("--mcp-config", '{"mcpServers":{}}'),
                            ("--output-format", "stream-json"), ("--permission-mode", "dontAsk"),
                            ("--model", "sonnet")):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertNotIn("--max-turns", command)  # Veyra sets no step limit.
        self.assertEqual(json.loads(command[command.index("--json-schema") + 1])["required"], ["text", "commands"])
        system = command[command.index("--system-prompt") + 1]
        self.assertTrue(system.startswith("Veyra instructions\n\nReturn the response as structured data"))
        self.assertIn("You have no direct tools, and web search is off.", system)
        self.assertIsNone(first.search)
        for forbidden in ("--bare", "--dangerously-skip-permissions", "--allowedTools"):
            self.assertNotIn(forbidden, command)
        self.assertEqual(prints[-1]["umask"], "0077")
        history = prints[-1]["stdin"]["conversation"]
        self.assertEqual(history[0], {"role": "user", "content": "Where are we?"})
        self.assertEqual(history[1]["content"]["commands"], ["pwd"])
        call_id = history[1]["content"]["call_id"]
        self.assertEqual(history[2], {"role": "user", "content": [{
            "type": "shell_call_output", "call_id": call_id,
            "output": [{"command": "pwd", "stdout": "/fixture", "stderr": "",
                        "outcome": {"type": "exit", "exit_code": 0}}]}]})

    def test_failed_or_malformed_replies_do_not_advance_history_or_expose_logs(self):
        provider = providers.create("claude", self.context())
        failures = [reply(is_error=True), reply(commands=[None]), reply(commands=[""]),
                    json.dumps({"type": "result", "is_error": False, "structured_output": {"text": "Missing commands"}}),
                    "secret-cli-output"]
        for n, failure in enumerate(failures, start=1):
            self.write(f"reply.{n}", failure)
        self.write(f"reply.{len(failures)}.code", "1")
        for _failure in failures:
            with self.assertRaises(ProviderError) as raised:
                provider.ask("Veyra", "Hello")
            self.assertEqual(str(raised.exception), REQUEST_FAILED)
            self.assertEqual(provider._history, [])
            self.assertEqual(provider.model, "sonnet")

    def test_web_search_offers_only_websearch_and_reports_what_it_found(self):
        events = (searched("toolu_1", "python release", [
                      {"title": "Python  3.14\nrelease", "url": "https://www.python.org/downloads/"},
                      {"title": "Script", "url": "javascript:alert(1)"},
                      {"title": "Login", "url": "https://user:pass@evil.example/"}])
                  + searched("toolu_2", "news", links_text='Web search results for query: "news"\n\n'
                             'Links: [{"title":"News","url":"https://news.example/a"},'
                             '{"title":"Again","url":"https://www.python.org/downloads/"}]\n\nSummary text.'))
        # A search may bring a second model into the usage; the requested one is still recognised.
        self.write("reply.1", reply("Python 3.14 is current.", events=events,
                                    modelUsage={"claude-haiku-5-5": {}, "claude-sonnet-5-5": {}}))
        provider = providers.create("claude", self.context())
        answer = provider.ask("Veyra", "Latest Python?", web_search=True)
        self.assertEqual(answer.text, "Python 3.14 is current.")
        self.assertEqual((answer.search.searches, answer.search.failures), (2, 0))
        self.assertEqual(answer.search.sources, [
            {"title": "Python 3.14 release", "url": "https://www.python.org/downloads/"},
            {"title": "News", "url": "https://news.example/a"}])
        self.assertEqual(provider.model, "claude-sonnet-5-5")
        command = self.args(next(call for call in self.calls() if call["stdin"] is not None))
        for flag, value in (("--tools", "WebSearch"), ("--allowedTools", "WebSearch")):
            self.assertEqual(command[command.index(flag) + 1], value)
        self.assertNotIn("--max-turns", command)
        self.assertIn("Your only direct tool is WebSearch", command[command.index("--system-prompt") + 1])
        # The conversation keeps only the reply; the search events are not replayed.
        self.assertEqual(provider._history[-1]["content"], {"text": "Python 3.14 is current.", "commands": [],
                                                            "call_id": None})

    def test_failed_searches_count_and_other_tool_results_do_not(self):
        stray = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "toolu_unknown", "content": 'Links: [{"title":"X","url":"https://x.example"}]'}]}}
        self.write("reply.1", reply("I couldn't search.", events=searched("toolu_1", "q", error=True) + [stray]))
        self.write("reply.2", reply("No search needed."))
        provider = providers.create("claude", self.context())
        answer = provider.ask("Veyra", "Search something", web_search=True)
        self.assertEqual((answer.search.searches, answer.search.failures, answer.search.sources), (0, 1, []))
        self.assertIsNone(provider.ask("Veyra", "Hello", web_search=True).search)

    def test_any_number_of_commands_of_any_length(self):
        commands = ["echo " + "x" * 50000] + ["ls"] * 100
        self.write("reply.1", reply("Many.", commands=commands))
        answer = providers.create("claude", self.context()).ask("Veyra", "Do a lot")
        self.assertEqual(answer.commands, commands)

    def test_a_reply_has_no_time_limit_and_stop_ends_claude_code_at_once(self):
        self.write("reply.1", reply("Too late"))
        self.write("reply.1.sleep", "30")
        provider = providers.create("claude", self.context())
        job, outcome = Cancellation(), []

        def ask():
            with scope(job):
                try:
                    outcome.append(provider.ask("Veyra", "Think for a long time", web_search=True))
                except Cancelled as stopped:
                    outcome.append(stopped)
        with patch.object(claude_code.subprocess.Popen, "communicate", autospec=True,
                          side_effect=claude_code.subprocess.Popen.communicate) as communicate, \
                patch.object(claude_code, "follow", side_effect=claude_code.follow) as followed:
            worker = threading.Thread(target=ask)
            worker.start()
            child = self.fake / "reply.1.child"
            deadline = time.monotonic() + 5
            while not (child.exists() and child.read_text().strip()) and time.monotonic() < deadline:
                time.sleep(0.02)  # The file exists a moment before the shell writes the id into it.
            stopped_at = time.monotonic()
            job.cancel()
            worker.join(5)
        self.assertLess(time.monotonic() - stopped_at, 2)
        self.assertIsInstance(outcome[0], Cancelled)
        self.assertTrue(gone(int(child.read_text())))  # Claude Code's own children end too.
        self.assertEqual(provider._history, [])
        # The reply was followed line by line with no time limit; only the sign-in checks have one.
        self.assertEqual(followed.call_count, 1)
        timeouts = [call.kwargs.get("timeout") for call in communicate.call_args_list]
        self.assertEqual({timeout for timeout in timeouts if timeout is not None}, {15})

    def test_the_reply_text_is_shown_as_claude_writes_it(self):
        answer = json.dumps({"text": "Hello \"there\"\nfriend", "commands": []})
        pieces = [answer[:5], answer[5:14], answer[14:23], answer[23:]]

        def partial(index, piece):
            return {"type": "stream_event", "event": {"type": "content_block_delta", "index": index,
                                                      "delta": {"type": "input_json_delta", "partial_json": piece}}}
        events = [{"type": "stream_event", "event": {"type": "message_start", "message": {}}},
                  partial(0, '{"query": "not shown"}'),
                  *[partial(1, piece) for piece in pieces]]
        self.write("reply.1", reply('Hello "there"\nfriend', events=events))
        shown = []
        with providers.streaming(shown.append):
            answer = providers.create("claude", self.context()).ask("Veyra", "Hi")
        self.assertEqual(answer.text, 'Hello "there"\nfriend')
        self.assertEqual("".join(shown), 'Hello "there"\nfriend')
        self.assertGreater(len(shown), 1)
        command = self.args([call for call in self.calls() if call["stdin"] is not None][-1])
        self.assertIn("--include-partial-messages", command)

    def test_requests_recheck_the_subscription_and_never_fall_back_to_the_api(self):
        provider = providers.create("claude", self.context(ANTHROPIC_API_KEY="sk-paid-key"))
        self.write("status", '{"loggedIn":false}')
        with self.assertRaisesRegex(ProviderError, "Continue with Claude") as raised:
            provider.ask("Veyra", "Hello")
        self.assertTrue(raised.exception.sign_in_required)
        self.assertFalse([call for call in self.calls() if call["stdin"] is not None])
        with self.assertRaises(ProviderError) as raised:
            providers.create("claude", self.context())
        self.assertTrue(raised.exception.sign_in_required)

    # Signing in ----------------------------------------------------------------------------

    def login(self, script, timeout=5, cancelled=None):
        self.write("login.sh", script)
        self.write("status", '{"loggedIn":false}')
        links = []
        self.client().login(links.append, cancelled or threading.Event(), timeout=timeout)
        return links

    def start_login(self, script, client=None, cancelled=None, timeout=30):
        """Run a login in the background, like Veyra does. Returns the client, the links it
        showed, and a list that receives its error, if any."""
        self.write("login.sh", script)
        self.write("status", '{"loggedIn":false}')
        client = client or self.client()
        links, errors, shown = [], [], threading.Event()

        def run():
            try:
                client.login(lambda url: (links.append(url), shown.set()), cancelled or threading.Event(),
                             timeout=timeout)
            except ProviderError as error:
                errors.append(str(error))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(client._cancel_login)
        self.assertTrue(shown.wait(5), "The sign-in link never arrived.")
        return client, links, errors, thread

    def test_code_page_link_is_shown_and_the_pasted_code_finishes_sign_in(self):
        client, links, errors, thread = self.start_login(CLAUDE_CODE_LOGIN)
        self.assertEqual(links, [CODE_URL], "Only the code-page link leaves Claude Code's output.")
        self.assertEqual(client.code_shown_by, "Claude")
        client.enter_code("  " + GOOD_CODE + "\n")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual((self.fake / "pasted").read_text().strip(), GOOD_CODE)
        login = next(call for call in self.calls() if b"login" in call["args"])
        self.assertEqual(self.args(login)[3:], ["auth", "login", "--claudeai"])
        self.assertEqual((login["env"]["CLAUDE_CODE_FULL_SIGN_IN_LINK"], login["env"]["BROWSER"]), ("1", desktop.NO_BROWSER))
        with self.assertRaisesRegex(ProviderError, "No Claude sign-in is waiting"):
            client.enter_code(GOOD_CODE)

    def test_the_code_page_address_works_as_a_code(self):
        client, _links, errors, thread = self.start_login(CLAUDE_CODE_LOGIN)
        client.enter_code(f"{CODE_PAGE}?code={GOOD_CODE.partition('#')[0]}&state={STATE}")
        thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual((self.fake / "pasted").read_text().strip(), GOOD_CODE)

    def test_a_code_from_another_sign_in_is_refused_and_the_sign_in_keeps_waiting(self):
        client, _links, errors, thread = self.start_login(CLAUDE_CODE_LOGIN)
        with self.assertRaisesRegex(ProviderError, "belongs to a different Claude sign-in"):
            client.enter_code("good-code-1234#other-state-5678")
        for text in ("", "hello", "good-code-1234", "short#" + STATE, "good code#" + STATE, "x" * 5000,
                     "https://evil.example/oauth/code/callback?code=good-code-1234&state=" + STATE):
            with self.assertRaisesRegex(ProviderError, "isn't a Claude sign-in code"):
                client.enter_code(text)
        self.assertTrue(thread.is_alive())
        self.assertFalse((self.fake / "pasted").exists())
        client.enter_code(GOOD_CODE)
        thread.join(5)
        self.assertEqual(errors, [])

    def test_a_packed_link_without_its_state_still_takes_the_code(self):
        # Newer Claude Code may shorten the printed link so it carries no state to compare.
        script = CLAUDE_CODE_LOGIN.replace(CODE_URL, SHORT_URL)
        client, links, errors, thread = self.start_login(script.replace(f'"good-code-1234#{STATE}"', '"good-code-1234#anything-goes"'))
        self.assertEqual(links, [SHORT_URL])
        client.enter_code("good-code-1234#anything-goes")
        thread.join(5)
        self.assertEqual(errors, [])

    def test_a_code_claude_rejects_is_reported(self):
        client, _links, errors, thread = self.start_login(CLAUDE_CODE_LOGIN)
        client.enter_code("expired-code-1234#" + STATE)
        thread.join(5)
        self.assertEqual(len(errors), 1)
        self.assertIn("wasn't completed. Check that you pasted the newest code.", errors[0])
        self.assertNotIn("status code 400", errors[0], "Claude Code's own output stays private.")

    def test_a_prompt_without_a_usable_link_fails_fast_instead_of_waiting(self):
        started = time.monotonic()
        with patch.object(claude_code, "NO_LINK_SECONDS", 0.2), \
                self.assertRaisesRegex(ProviderError, "didn't show a sign-in link that Veyra can use"):
            self.login(f"echo 'Visit {LOCAL_URL}'\nprintf 'Paste code here if prompted > '\nsleep 60\n", timeout=10)
        self.assertLess(time.monotonic() - started, 3)

    def test_a_saved_login_that_works_needs_no_sign_in(self):
        self.write("login.sh", "echo 'must not run' > \"$dir/ran\"\n")
        links = []
        self.client().login(links.append, threading.Event(), timeout=5)
        self.assertEqual(links, [])
        self.assertFalse((self.fake / "ran").exists())

    def test_ending_without_a_link_is_a_failure(self):
        with self.assertRaisesRegex(ProviderError, "didn't show a sign-in link"):
            self.login("echo 'Already logged in.'\nexit 0\n")
        with self.assertRaisesRegex(ProviderError, "didn't show a sign-in link"):
            self.login("echo 'Private diagnostic'\nexit 0\n")
        with self.assertRaisesRegex(ProviderError, "didn't show a sign-in link"):
            self.login("exit 1\n")

    def test_login_timeout_cleans_up_child_and_reports_retry(self):
        self.write("login.sh", "echo $$ > \"$dir/login.pid\"\nsleep 60\n")
        self.write("status", '{"loggedIn":false}')
        with self.assertRaisesRegex(ProviderError, "timed out"):
            self.client().login(lambda _url: None, threading.Event(), timeout=0.5)
        self.assertTrue(gone(int((self.fake / "login.pid").read_text())))

    def test_cancel_stops_login_and_its_children_within_a_second(self):
        cancelled = threading.Event()
        client, _links, errors, thread = self.start_login(
            "sleep 60 &\n"
            "echo $! > \"$dir/child.pid\"\n"
            "echo $$ > \"$dir/login.pid\"\n"
            f"echo '{CODE_URL}'\n"
            "wait\n", cancelled=cancelled)
        started = time.monotonic()
        cancelled.set()
        thread.join(5)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(errors, ["Claude sign-in cancelled."])
        for name in ("login.pid", "child.pid"):
            pid = int((self.fake / name).read_text())
            deadline = time.monotonic() + 2
            while not gone(pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(gone(pid), name)
        with self.assertRaisesRegex(ProviderError, "No Claude sign-in is waiting"):
            client.enter_code(GOOD_CODE)

    def test_logout_ends_a_running_login(self):
        client, _links, errors, thread = self.start_login(f"echo '{CODE_URL}'\nsleep 60\n")
        self.assertEqual(client.logout(), "Signed out of Claude.")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ["Claude sign-in cancelled."])

    def test_only_links_to_claudes_code_page_are_shown(self):
        self.assertEqual(code_link(CODE_URL), STATE)
        self.assertEqual(code_link(CODE_URL.replace("claude.com/cai", "claude.ai")), STATE)
        self.assertEqual(code_link(CODE_URL.replace("platform.claude.com", "console.anthropic.com")), STATE)
        self.assertEqual(code_link(SHORT_URL), "")
        self.assertEqual(code_link(SHORT_URL + "&lang=en"), "")
        for url in (LOCAL_URL,
                    CODE_URL.replace("claude.com", "evil.example"),
                    CODE_URL.replace("https://", "http://"),
                    CODE_URL.replace("claude.com", "user@claude.com"),
                    CODE_URL.replace("claude.com", "claude.com:8443"),
                    CODE_URL.replace("/cai/oauth/authorize", "/oauth/other"),
                    CODE_URL.replace("state=" + STATE, "state=short"),
                    CODE_URL + "&state=" + STATE,
                    CODE_URL + "&redirect_uri=http%3A%2F%2Flocalhost%3A1%2Fcallback",
                    CODE_URL + "#fragment",
                    SHORT_URL.replace("claude.ai", "claude.com"),
                    SHORT_URL[:-2],
                    "https://claude.ai/oauth/authorize?" + "a" * 43 + "#x"):
            self.assertIsNone(code_link(url), url)

    def test_pasted_codes_are_read_from_the_code_or_its_page(self):
        self.assertEqual(pasted_code(" " + GOOD_CODE + "\n"), GOOD_CODE)
        self.assertEqual(pasted_code(f"{CODE_PAGE}?code=good-code-1234&state={STATE}"), GOOD_CODE)
        self.assertEqual(pasted_code("https://console.anthropic.com/oauth/code/callback?code=good-code-1234&state="
                                     + STATE), GOOD_CODE)
        for text in (None, 5, "", GOOD_CODE.replace("#", ""), "good\x00code#" + STATE, "good code-1234#" + STATE,
                     "good-code-1234#" + STATE + "\nsecond line", "a" * 3000 + "#" + STATE,
                     f"{CODE_PAGE}?code=good-code-1234", f"{CODE_PAGE}?code=a&code=b&state={STATE}",
                     f"https://evil.example/?code=good-code-1234&state={STATE}"):
            self.assertIsNone(pasted_code(text), text)


class ClaudeCodeChoices(unittest.TestCase):
    def test_it_offers_claude_codes_model_names_and_refuses_images(self):
        provider = ClaudeSubscription(type("Client", (), {"require_signed_in": lambda self: None})())
        self.assertEqual(provider.models(), ["opus", "sonnet", "haiku"])
        with self.assertRaisesRegex(ProviderError, "can't read images"):
            provider.ask("Rules", "What is it?", images=[("image/png", "iVBORw0K")])

if __name__ == "__main__":
    unittest.main()
