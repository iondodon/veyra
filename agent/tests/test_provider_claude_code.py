import json
import os
from pathlib import Path
import shlex
import threading
import time
import unittest
from unittest.mock import patch

from test_provider_support import context, temp_dir, temp_vault

from cancellation import Cancellation, Cancelled, scope

import providers
from providers import CommandResult, ProviderError, claude_code
from providers.claude_code import ClaudeCode, REQUEST_FAILED, sign_in_callback

AUTHORIZE = "https://claude.com/cai/oauth/authorize?state=fixture&code_challenge=fixture&redirect_uri="
LOCAL_URL = AUTHORIZE + "http%3A%2F%2Flocalhost%3A45454%2Fcallback"
MANUAL_URL = AUTHORIZE + "https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
SIGNED_IN = '{"loggedIn":true,"authMethod":"claude.ai"}'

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
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=0, timed_out_after=None)


def gone(pid):
    """The process has exited (a zombie waiting for its new parent counts)."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, IndexError):
        return True
    return state in ("Z", "X")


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

    def test_binary_is_found_on_path_or_in_local_bin(self):
        binary = Path(self.env["VEYRA_CLAUDE_BIN"])
        self.assertEqual(self.client({"PATH": str(binary.parent), "HOME": "/nonexistent"}).binary, str(binary))
        local = self.root / ".local/bin/claude"
        local.parent.mkdir(parents=True)
        local.symlink_to(binary)
        self.assertEqual(self.client({"PATH": "/nonexistent", "HOME": str(self.root)}).binary, str(binary))
        with self.assertRaisesRegex(ProviderError, "Claude Code is needed"):
            self.client({"PATH": "/nonexistent", "HOME": "/nonexistent"})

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
                            ("--max-turns", "3"), ("--model", "sonnet")):
            self.assertEqual(command[command.index(flag) + 1], value)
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
                    reply(commands=["ls"] * 33), reply(commands=["x" * 20001]), "secret-cli-output"]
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
        for flag, value in (("--tools", "WebSearch"), ("--allowedTools", "WebSearch"), ("--max-turns", "10")):
            self.assertEqual(command[command.index(flag) + 1], value)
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

    def test_running_out_of_steps_is_explained(self):
        self.write("reply.1", reply(is_error=True, subtype="error_max_turns"))
        self.write("reply.1.code", "1")
        provider = providers.create("claude", self.context())
        with self.assertRaisesRegex(ProviderError, "all 10 of its steps"):
            provider.ask("Veyra", "Research this", web_search=True)
        self.assertEqual(provider._history, [])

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
                          side_effect=claude_code.subprocess.Popen.communicate) as communicate:
            worker = threading.Thread(target=ask)
            worker.start()
            child = self.fake / "reply.1.child"
            deadline = time.monotonic() + 5
            while not child.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            stopped_at = time.monotonic()
            job.cancel()
            worker.join(5)
        self.assertLess(time.monotonic() - stopped_at, 2)
        self.assertIsInstance(outcome[0], Cancelled)
        self.assertTrue(gone(int(child.read_text())))  # Claude Code's own children end too.
        self.assertEqual(provider._history, [])
        # The reply waited with no time limit; only the sign-in checks have one.
        timeouts = [call.kwargs.get("timeout") for call in communicate.call_args_list]
        self.assertIn(None, timeouts)
        self.assertEqual({timeout for timeout in timeouts if timeout is not None}, {15})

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
        links = []
        self.client().login(links.append, cancelled or threading.Event(), timeout=timeout)
        return links

    def leftovers(self):
        return list(self.claude_dir.glob(".veyra-sign-in-*"))

    def test_official_link_is_passed_on_without_raw_cli_output(self):
        links = self.login(
            "echo 'Private diagnostic that must not be shown'\n"
            "echo 'https://evil.example/oauth/authorize?token=private'\n"
            f"printf '\\033]8;;%s\\007Continue\\033]8;;\\007\\n' '{LOCAL_URL}'\n"
            "exit 0\n")
        self.assertEqual(links, [LOCAL_URL])
        login = next(call for call in self.calls() if b"login" in call["args"])
        self.assertEqual(self.args(login)[3:], ["auth", "login", "--claudeai"])
        self.assertEqual(self.leftovers(), [])

    def test_browser_handoff_link_is_used_instead_of_paste_code_link(self):
        # Like Claude Code: hand the loopback link to $BROWSER, then print a fallback link whose
        # code Veyra has no way to paste back.
        client = self.client()
        self.write("login.sh",
                   f"\"$BROWSER\" '{LOCAL_URL}'\n"
                   f"echo \"If the browser didn't open, visit: {MANUAL_URL}\"\n"
                   "echo 'https://evil.example/oauth/authorize?token=private'\n"
                   "exit 0\n")
        links = []
        client.login(links.append, threading.Event(), timeout=5)
        self.assertEqual(links, [LOCAL_URL])
        self.assertEqual(client.env["BROWSER"], "/bin/true")
        self.assertEqual(self.leftovers(), [])

    def test_paste_code_only_link_fails_clearly_instead_of_waiting(self):
        started = time.monotonic()
        with patch.object(claude_code, "MANUAL_LINK_GRACE_SECONDS", 0.2), \
                self.assertRaisesRegex(ProviderError, "Update Claude Code"):
            self.login(f"echo '{MANUAL_URL}'\nsleep 60\n", timeout=10)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.leftovers(), [])

    def test_unfinished_sign_in_is_reported(self):
        self.write("status", '{"loggedIn":false}')
        with self.assertRaisesRegex(ProviderError, "wasn't completed"):
            self.login(f"echo '{LOCAL_URL}'\nexit 0\n")
        with self.assertRaisesRegex(ProviderError, "wasn't completed"):
            self.login(f"echo '{LOCAL_URL}'\nexit 1\n")

    def test_login_timeout_cleans_up_child_and_reports_retry(self):
        self.write("login.sh", "echo $$ > \"$dir/login.pid\"\nsleep 60\n")
        with self.assertRaisesRegex(ProviderError, "timed out"):
            self.client().login(lambda _url: None, threading.Event(), timeout=0.5)
        self.assertTrue(gone(int((self.fake / "login.pid").read_text())))
        self.assertEqual(self.leftovers(), [])

    def test_cancel_stops_login_and_its_children_within_a_second(self):
        self.write("login.sh",
                   "sleep 60 &\n"
                   "echo $! > \"$dir/child.pid\"\n"
                   "echo $$ > \"$dir/login.pid\"\n"
                   f"echo '{LOCAL_URL}'\n"
                   "wait\n")
        cancelled, shown, errors = threading.Event(), threading.Event(), []

        def login():
            try:
                self.client().login(lambda _url: shown.set(), cancelled, timeout=30)
            except ProviderError as error:
                errors.append(str(error))

        thread = threading.Thread(target=login)
        thread.start()
        self.assertTrue(shown.wait(5))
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
        self.assertEqual(self.leftovers(), [])

    def test_logout_ends_a_running_login(self):
        self.write("login.sh", f"echo '{LOCAL_URL}'\nsleep 60\n")
        client, shown, errors = self.client(), threading.Event(), []

        def login():
            try:
                client.login(lambda _url: shown.set(), threading.Event(), timeout=30)
            except ProviderError as error:
                errors.append(str(error))

        thread = threading.Thread(target=login)
        thread.start()
        self.assertTrue(shown.wait(5))
        self.assertEqual(client.logout(), "Signed out of Claude.")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ["Claude sign-in cancelled."])

    def test_only_links_that_finish_through_the_local_callback_are_usable(self):
        self.assertEqual(sign_in_callback(LOCAL_URL), "local")
        self.assertEqual(sign_in_callback(AUTHORIZE + "http%3A%2F%2F127.0.0.1%3A45454%2Fcallback"), "local")
        self.assertEqual(sign_in_callback(LOCAL_URL.replace("claude.com/cai", "claude.ai")), "local")
        self.assertEqual(sign_in_callback(MANUAL_URL), "manual")
        self.assertEqual(sign_in_callback(AUTHORIZE + "https%3A%2F%2Flocalhost%3A45454%2Fcallback"), "manual")
        self.assertEqual(sign_in_callback(AUTHORIZE + "http%3A%2F%2Flocalhost%2Fcallback"), "manual")
        for url in (LOCAL_URL.replace("claude.com", "evil.example"),
                    LOCAL_URL.replace("https://", "http://"),
                    LOCAL_URL.replace("claude.com", "user@claude.com"),
                    LOCAL_URL.replace("claude.com", "claude.com:8443"),
                    LOCAL_URL.replace("/cai/oauth/authorize", "/oauth/other"),
                    "https://claude.com/cai/oauth/authorize?state=fixture",
                    LOCAL_URL + "&redirect_uri=http%3A%2F%2Flocalhost%3A1%2Fcallback"):
            self.assertIsNone(sign_in_callback(url), url)


if __name__ == "__main__":
    unittest.main()
