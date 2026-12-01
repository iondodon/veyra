import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from claude_subscription import ClaudeSubscriptionAuth, ClaudeSubscriptionProvider, sign_in_callback
from providers import ProviderConfigError, create_provider


AUTHORIZE = "https://claude.com/cai/oauth/authorize?state=fixture&code_challenge=fixture&redirect_uri="
LOCAL_URL = AUTHORIZE + "http%3A%2F%2Flocalhost%3A45454%2Fcallback"
MANUAL_URL = AUTHORIZE + "https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"


class ClaudeSubscriptionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.env = {"HOME": str(self.root), "PATH": os.environ.get("PATH", ""),
                    "VEYRA_CLAUDE_BIN": sys.executable,
                    "VEYRA_CLAUDE_CONFIG_DIR": str(self.root / "auth/claude")}
        self.auth = ClaudeSubscriptionAuth(self.env)

    def provider(self):
        with patch.object(self.auth, "signed_in", return_value=True):
            return ClaudeSubscriptionProvider(auth=self.auth)

    def reply(self, text="Hello", commands=None, **fields):
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "is_error": False, "structured_output": {"text": text, "commands": commands or []},
            "modelUsage": {"claude-sonnet-fixture": {}}, **fields}), stderr="")

    def test_subscription_environment_excludes_api_and_token_overrides(self):
        env = {**self.env, "ANTHROPIC_API_KEY": "secret-api-key", "OPENAI_API_KEY": "other-key",
               "ANTHROPIC_AUTH_TOKEN": "secret-token", "CLAUDE_CODE_OAUTH_TOKEN": "override",
               "ANTHROPIC_BASE_URL": "https://wrong.example", "CLAUDE_CODE_USE_BEDROCK": "1",
               "CLAUDE_CONFIG_DIR": "/wrong/global/store", "CLAUDE_CODE_API_KEY_HELPER_TTL_MS": "100"}
        auth = ClaudeSubscriptionAuth(env)
        self.assertFalse(any(name.startswith(("ANTHROPIC_", "OPENAI_", "CLAUDE_CODE_USE_", "CLAUDE_CODE_OAUTH_")) for name in auth.env))
        self.assertEqual(auth.env["CLAUDE_CONFIG_DIR"], str(self.root / "auth/claude"))
        self.assertEqual(auth.directory.stat().st_mode & 0o777, 0o700)

    def test_only_claude_subscription_authentication_is_accepted(self):
        for method in ("api_key", "api_key_helper", "third_party", "oauth_token", "none", "claude.ai"):
            result = SimpleNamespace(returncode=0, stdout=json.dumps({"loggedIn": True, "authMethod": method}))
            with patch("claude_subscription.subprocess.run", return_value=result) as run:
                self.assertEqual(self.auth.signed_in(), method == "claude.ai")
            self.assertIn("--safe-mode", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["umask"], 0o077)

    def test_expired_or_invalid_status_is_not_a_subscription(self):
        with patch("claude_subscription.subprocess.run", return_value=SimpleNamespace(returncode=1,
                   stdout='{"loggedIn":false,"authMethod":"none"}')):
            self.assertFalse(self.auth.signed_in())
        with patch("claude_subscription.subprocess.run", return_value=SimpleNamespace(returncode=1,
                   stdout="secret credential diagnostics")):
            with self.assertRaisesRegex(ProviderConfigError, "Couldn't check Claude") as error:
                self.auth.signed_in()
            self.assertNotIn("secret", str(error.exception))

    def test_provider_selection_uses_subscription_without_an_api_key(self):
        with patch("claude_subscription.ClaudeSubscriptionAuth.signed_in", return_value=True):
            provider = create_provider("claude", self.env)
        self.assertEqual(provider.name, "claude")
        self.assertEqual(provider.model, "sonnet")

    def test_commands_and_results_round_trip_without_cli_execution_tools(self):
        provider = self.provider()
        with patch.object(self.auth, "signed_in", return_value=True), \
             patch("claude_subscription.subprocess.run", side_effect=[self.reply("I'll check.", ["pwd"]), self.reply("Done")]) as run:
            first = provider.create_response(instructions="Veyra instructions", input="Where are we?", tools=[{"type": "shell"}])
            self.assertEqual(first.output[0].action.commands, ["pwd"])
            output = [{"type": "shell_call_output", "call_id": first.output[0].call_id,
                       "output": [{"stdout": "/fixture", "stderr": "", "outcome": {"type": "exit", "exit_code": 0}}]}]
            second = provider.create_response(instructions="Veyra instructions", input=output,
                                              previous_response_id=first.id, tools=[{"type": "shell"}])
        self.assertEqual(second.output_text, "Done")
        self.assertEqual(second.output, [])
        self.assertEqual(provider.model, "claude-sonnet-fixture")
        command = run.call_args.args[0]
        self.assertIn("--safe-mode", command)
        self.assertIn("--restricted", command)
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", command)
        self.assertEqual(command[command.index("--mcp-config") + 1], '{"mcpServers":{}}')
        self.assertNotIn("--bare", command)
        self.assertNotIn("--dangerously-skip-permissions", command)
        history = json.loads(run.call_args.kwargs["input"])["conversation"]
        self.assertEqual(history[0]["content"], "Where are we?")
        self.assertEqual(history[1]["content"]["commands"], ["pwd"])
        self.assertEqual(history[2]["content"], output)

    def test_failed_or_malformed_replies_do_not_advance_history_or_expose_logs(self):
        provider = self.provider()
        failures = [self.reply(is_error=True), self.reply(commands=[None]),
                    self.reply(commands=[""]), self.reply(structured_output={"text": "Missing commands"}),
                    SimpleNamespace(returncode=1, stdout="secret-cli-output", stderr="secret-cli-stderr")]
        for reply in failures:
            with patch.object(self.auth, "signed_in", return_value=True), \
                 patch("claude_subscription.subprocess.run", return_value=reply):
                with self.assertRaises(ProviderConfigError) as error:
                    provider.create_response(instructions="Veyra", input="Hello", tools=[{"type": "shell"}])
            self.assertEqual(len(provider._threads), 0)
            self.assertNotIn("secret", str(error.exception))

    def test_cli_requests_recheck_subscription_and_never_fall_back_to_api(self):
        provider = self.provider()
        with patch.object(self.auth, "signed_in", return_value=False), \
             patch("claude_subscription.subprocess.run") as run:
            with self.assertRaisesRegex(ProviderConfigError, "Continue with Claude"):
                provider.create_response(instructions="Veyra", input="Hello")
        run.assert_not_called()

    def test_official_login_url_is_forwarded_without_raw_cli_output(self):
        # A real local subprocess exercises pipe parsing, OSC hyperlinks and
        # timeout cleanup. No network calls or real credentials are involved.
        script = self.root / "fixture-cli.py"
        url = LOCAL_URL
        script.write_text("import sys\n"
                          "if 'status' in sys.argv:\n"
                          " print('{\"loggedIn\":true,\"authMethod\":\"claude.ai\"}')\n"
                          "else:\n"
                          " print('Private diagnostic that must not be shown')\n"
                          " print('https://evil.example/oauth/authorize?token=private')\n"
                          f" print('\\x1b]8;;{url}\\x07Continue\\x1b]8;;\\x07')\n")
        self.auth.command = lambda *args: [sys.executable, str(script), *args]
        notices = []
        self.auth.login(notify=notices.append, timeout=3)
        self.assertEqual(notices, [url])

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

    def test_browser_handoff_link_is_opened_instead_of_paste_code_link(self):
        # Like Claude Code: hand the loopback link to $BROWSER, then print a
        # fallback link whose code Veyra has no way to paste back.
        script = self.root / "fixture-browser.py"
        script.write_text("import os, subprocess, sys\n"
                          "if 'status' in sys.argv:\n"
                          " print('{\"loggedIn\":true,\"authMethod\":\"claude.ai\"}')\n"
                          " sys.exit()\n"
                          f"subprocess.run([os.environ['BROWSER'], {LOCAL_URL!r}], check=True)\n"
                          f"print('If the browser didn\\'t open, visit: {MANUAL_URL}', flush=True)\n"
                          "print('https://evil.example/oauth/authorize?token=private', flush=True)\n")
        self.auth.command = lambda *args: [sys.executable, str(script), *args]
        notices = []
        self.auth.login(notify=notices.append, timeout=5)
        self.assertEqual(notices, [LOCAL_URL])
        self.assertEqual(self.auth.env["BROWSER"], "/bin/true")
        self.assertEqual(list(self.auth.directory.glob(".veyra-sign-in-*")), [])

    def test_paste_code_only_link_fails_clearly_instead_of_waiting(self):
        script = self.root / "fixture-manual.py"
        script.write_text("import time\n"
                          f"print({MANUAL_URL!r}, flush=True)\n"
                          "time.sleep(60)\n")
        self.auth.command = lambda *args: [sys.executable, str(script)]
        notices = []
        started = time.monotonic()
        with patch("claude_subscription.MANUAL_LINK_GRACE_SECONDS", .2), \
             self.assertRaisesRegex(ProviderConfigError, "Update Claude Code"):
            self.auth.login(notify=notices.append, timeout=10)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(notices, [])
        self.assertIsNone(self.auth._login_process)
        self.assertEqual(list(self.auth.directory.glob(".veyra-sign-in-*")), [])

    def test_login_timeout_cleans_up_child_and_reports_retry(self):
        script = self.root / "fixture-timeout.py"
        script.write_text("import time\ntime.sleep(60)\n")
        self.auth.command = lambda *args: [sys.executable, str(script)]
        with self.assertRaisesRegex(ProviderConfigError, "timed out"):
            self.auth.login(notify=lambda _: None, timeout=.1)

    def test_logout_uses_official_client_with_isolated_credentials(self):
        with patch("claude_subscription.subprocess.run", return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(self.auth.logout(), "Signed out of Claude.")
        self.assertEqual(run.call_args.args[0], self.auth.command("auth", "logout"))
        self.assertEqual(run.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], str(self.auth.directory))
        self.assertEqual(run.call_args.kwargs["umask"], 0o077)

    def test_failed_logout_keeps_cli_diagnostics_private(self):
        with patch("claude_subscription.subprocess.run", return_value=SimpleNamespace(
                returncode=1, stdout="private credential diagnostics", stderr="private token")):
            with self.assertRaisesRegex(ProviderConfigError, "Settings") as error:
                self.auth.logout()
        self.assertNotIn("private", str(error.exception))

    def test_cancel_login_stops_child_before_returning(self):
        script = self.root / "fixture-cancel.py"
        script.write_text("import time\n"
                          f"print({LOCAL_URL!r}, flush=True)\n"
                          "time.sleep(60)\n")
        self.auth.command = lambda *args: [sys.executable, str(script)]
        ready = threading.Event()
        errors = []
        def login():
            try:
                self.auth.login(notify=lambda _: ready.set(), timeout=5)
            except ProviderConfigError as exc:
                errors.append(str(exc))
        thread = threading.Thread(target=login)
        thread.start()
        try:
            self.assertTrue(ready.wait(timeout=2))
            process = self.auth._login_process
            self.auth.cancel_login()
            self.assertIsNotNone(process.poll())
        finally:
            self.auth.cancel_login()
            thread.join(timeout=2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, ["Claude sign-in cancelled."])
        self.assertIsNone(self.auth._login_process)


if __name__ == "__main__":
    unittest.main()
