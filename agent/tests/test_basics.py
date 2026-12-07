"""Intents, storage, release notes, commands and the host browser."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cancellation import Cancellation, Cancelled, scope
import commands
import host_browser
from intents import approval_answer, parse_intent
from release_notes import load_notes, validate_notes
from store import Store
from vault import Vault, VaultError


class Intents(unittest.TestCase):
    def test_service_choices(self):
        for text, expected in [
            ("Use my ChatGPT subscription.", ("use", "chatgpt")),
            ("use my claude subscription", ("use", "claude")),
            ("Use my Anthropic subscription", ("use", "claude")),
            ("Switch to the OpenAI API", ("use", "openai")),
            ("Please use the Anthropic API!", ("use", "anthropic")),
            ("use subscription mode", ("subscriptions", None)),
            ("Use the API", ("keys", None)),
            ("/provider claude", ("use", "claude")),
            ("Use my Gemini subscription.", ("use", "gemini_plan")),
            ("Use the Gemini API.", ("use", "gemini_api")),
            ("/provider gemini_api", ("use", "gemini_api")),
            ("/provider gemini", ("use", "gemini_plan")),
            ("/provider nonsense", ("unknown_service", None)),
        ]:
            self.assertEqual(parse_intent(text), expected, text)

    def test_sign_in_logout_status_and_keys(self):
        for text, expected in [
            ("Sign in with ChatGPT.", ("sign_in", "chatgpt")),
            ("Sign in with Claude.", ("sign_in", "claude")),
            ("/connect", ("sign_in", "chatgpt")),
            ("sign in", ("subscriptions", None)),
            ("Log out.", ("logout", None)),
            ("Disconnect current service", ("logout", None)),
            ("sign out of my Anthropic account", ("logout", "claude")),
            ("Log out from ChatGPT", ("logout", "chatgpt")),
            ("Sign in with Gemini.", ("sign_in", "gemini_plan")),
            ("sign out of my Google account", ("logout", "gemini_plan")),
            ("Log out of Gemini", ("logout", "gemini_plan")),
            ("save my GEMINI_API_KEY", ("keys", "gemini_api")),
            ("What model are you using?", ("status", None)),
            ("Add my Anthropic API key", ("keys", "anthropic")),
            ("configure OPENAI_API_KEY", ("keys", "openai")),
            ("/start", ("intro", None)),
        ]:
            self.assertEqual(parse_intent(text), expected, text)

    def test_ordinary_chat_is_left_for_the_model(self):
        for text in ("Use a list here", "sign in to the router for me", "approve the PR", "What's an API key?"):
            self.assertEqual(parse_intent(text), (None, None), text)

    def test_approval_answers(self):
        self.assertEqual(approval_answer("Approve these commands."), "approve")
        self.assertEqual(approval_answer("/deny"), "deny")
        self.assertEqual(approval_answer("deny!"), "deny")
        self.assertIsNone(approval_answer("approve it later"))


class Storage(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def test_store_keeps_events_and_settings_privately(self):
        store = Store(self.root / "veyra.db")
        first = store.append({"role": "user", "kind": "message", "text": "Hello"})
        store.append({"role": "assistant", "kind": "message", "text": "Hi"})
        self.assertEqual([e["text"] for e in store.events_after(first - 1)], ["Hello", "Hi"])
        self.assertEqual(store.last_event_id(), first + 1)
        self.assertIsNone(store.setting("provider"))
        store.set_setting("provider", "claude")
        self.assertEqual(Store(self.root / "veyra.db").setting("provider"), "claude")
        store.delete_setting("provider")
        self.assertIsNone(store.setting("provider"))
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "veyra.db").st_mode), 0o600)

    def test_vault_is_private_and_saved_keys_override_the_environment(self):
        vault = Vault(self.root / "secrets", env={"OPENAI_API_KEY": "sk-from-environment", "ANTHROPIC_API_KEY": "sk-ant-env"})
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "secrets").st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.root / "secrets/vault.db").st_mode), 0o600)
        self.assertEqual(vault.api_key("openai"), "sk-from-environment")
        vault.save_api_key("openai", "sk-saved-123456")
        self.assertEqual(vault.api_key("openai"), "sk-saved-123456")
        self.assertEqual(vault.api_key("anthropic"), "sk-ant-env")
        with self.assertRaises(VaultError):
            vault.save_api_key("openai", "has a space")
        with self.assertRaises(VaultError):
            vault.save_api_key("google", "sk-whatever-123")

    def test_redaction_hides_saved_environment_and_key_shaped_values(self):
        vault = Vault(self.root / "secrets", env={"ANTHROPIC_API_KEY": "plain-env-secret"})
        vault.save_api_key("openai", "custom-saved-secret")
        text = "a custom-saved-secret b plain-env-secret c sk-abcdefghijk d OPENAI_API_KEY=xyz"
        self.assertEqual(vault.redact(text), "a [API key hidden] b [API key hidden] c [API key hidden] d [API key hidden]")
        self.assertTrue(vault.contains_secret("my key: custom-saved-secret"))
        self.assertFalse(vault.contains_secret("nothing secret here"))
        google = "AIza" + "SyA1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q"
        self.assertEqual(vault.redact(f"key {google}. GEMINI_API_KEY=abc"), "key [API key hidden]. [API key hidden]")
        self.assertTrue(vault.contains_secret(google))
        self.assertFalse(vault.contains_secret("AIza is a prefix"))

    def test_concurrent_edits_keep_every_change(self):
        vault = Vault(self.root / "secrets", env={})
        def save(provider):
            for index in range(10):
                vault.save_api_key(provider, f"sk-{provider}-{index:08d}")
        threads = [threading.Thread(target=save, args=(p,)) for p in ("openai", "anthropic")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(vault.saved_api_keys(), {"openai": True, "anthropic": True, "gemini_api": False})

    def test_a_failed_edit_changes_nothing(self):
        vault = Vault(self.root / "secrets", env={})
        vault.save_api_key("openai", "sk-original-123")
        with self.assertRaises(RuntimeError):
            with vault.edit("api_keys", {}) as keys:
                keys["openai"] = "sk-changed-123"
                raise RuntimeError("interrupted")
        self.assertEqual(vault.api_key("openai"), "sk-original-123")

    def test_network_password_is_hashed_and_starts_as_the_default(self):
        vault = Vault(self.root / "secrets", env={})
        self.assertTrue(vault.password_is_default())
        self.assertTrue(vault.check_password("veyra"))
        vault.set_password("a-better-password")
        self.assertFalse(vault.password_is_default())
        self.assertFalse(vault.check_password("veyra"))
        self.assertTrue(Vault(self.root / "secrets", env={}).check_password("a-better-password"))
        self.assertNotIn(b"a-better-password", (self.root / "secrets/vault.db").read_bytes())


class ReleaseNotes(unittest.TestCase):
    def test_notes_and_relative_links(self):
        notes = validate_notes({"summary": " New page ", "instructions": "Open it.",
                                "links": [{"label": "Dashboard", "path": "/dashboard?x=1"}]})
        self.assertEqual(notes["summary"], "New page")
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(load_notes(Path(directory) / "release_notes.json"))
            path = Path(directory) / "release_notes.json"
            path.write_text(json.dumps({"summary": "S", "instructions": "I"}))
            self.assertEqual(load_notes(path)["links"], [])

    def test_bad_notes_and_external_links_are_refused(self):
        bad = [{"summary": "", "instructions": "I"}, {"summary": "S"}, []]
        bad += [{"summary": "S", "instructions": "I", "links": [{"label": "x", "path": path}]}
                for path in ("https://evil.example", "//evil.example", "/a b", "/%5Cevil", "relative")]
        for notes in bad:
            with self.assertRaises(ValueError, msg=notes):
                validate_notes(notes)

    def test_this_versions_notes_are_valid(self):
        self.assertIsNotNone(load_notes(Path(__file__).resolve().parents[1] / "release_notes.json"))


class Commands(unittest.TestCase):
    def test_non_utf8_output_and_exit_codes(self):
        result = commands.run_command("printf '\\377ok'; printf 'err\\376' >&2; exit 3", cwd="/")
        self.assertEqual((result.stdout, result.stderr, result.exit_code), ("\\xffok", "err\\xfe", 3))
        self.assertTrue(commands.describe(result).endswith("Exit code 3."))

    def test_timeouts_keep_partial_output(self):
        result = commands.run_command("echo started; sleep 5", cwd="/", timeout=1)
        self.assertIsNone(result.exit_code)
        self.assertEqual(result.timed_out_after, 1)
        self.assertEqual(commands.describe(result), "started\nTimed out after 1 seconds.")

    def test_timeouts_end_what_the_command_started(self):
        with tempfile.TemporaryDirectory() as directory:
            commands.run_command("(sleep 2; touch survived) & sleep 5", cwd=directory, timeout=1)
            time.sleep(2.5)
            self.assertFalse((Path(directory) / "survived").exists())

    def test_stop_kills_a_running_command_and_keeps_its_output(self):
        job = Cancellation()
        threading.Timer(0.5, job.cancel).start()
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as directory, scope(job):
            result = commands.run_command("echo started; (sleep 2; touch survived) & sleep 30", cwd=directory)
            time.sleep(2.5)
            self.assertFalse((Path(directory) / "survived").exists())
        self.assertLess(time.monotonic() - started, 5)
        self.assertTrue(result.stopped)
        self.assertIsNone(result.exit_code)
        self.assertEqual(commands.describe(result), "started\nStopped before it finished.")

    def test_a_stopped_request_runs_no_more_commands(self):
        job = Cancellation()
        job.cancel()
        with tempfile.TemporaryDirectory() as directory, scope(job):
            with self.assertRaises(Cancelled):
                commands.run_command("touch ran", cwd=directory)
            self.assertFalse((Path(directory) / "ran").exists())

    def test_long_output_is_truncated_for_display(self):
        result = commands.CommandResult("x", "a" * 70000, "", 0, None)
        self.assertIn("[Output truncated]", commands.describe(result))


class HostBrowser(unittest.TestCase):
    def run_with(self, environment, systemd=None, opened=0):
        calls = []

        def fake_run(arguments, **options):
            calls.append((arguments, options.get("env")))
            if arguments[0] == "systemctl":
                if systemd is None:
                    raise OSError("no systemctl")
                return subprocess.CompletedProcess(arguments, 0, systemd, "")
            return subprocess.CompletedProcess(arguments, opened, "", "")

        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(host_browser.sys, "platform", "linux"), \
                mock.patch.object(host_browser.subprocess, "run", fake_run):
            return host_browser.open_sign_in("https://example.test/sign-in"), calls

    def test_opens_on_the_desktop_without_secrets(self):
        opened, calls = self.run_with({"DISPLAY": ":0", "HOME": "/home/x", "OPENAI_API_KEY": "sk-secret",
                                       "CLAUDE_CODE_OAUTH_TOKEN": "token"})
        self.assertTrue(opened)
        env = calls[-1][1]
        self.assertEqual(env["DISPLAY"], ":0")
        self.assertNotIn("OPENAI_API_KEY", env)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)

    def test_a_background_service_borrows_only_the_desktop_session(self):
        opened, calls = self.run_with({"HOME": "/home/x"}, systemd="WAYLAND_DISPLAY=wayland-1\nSECRET=x\n")
        self.assertTrue(opened)
        self.assertEqual(calls[-1][1]["WAYLAND_DISPLAY"], "wayland-1")
        self.assertNotIn("SECRET", calls[-1][1])

    def test_no_desktop_or_a_failing_browser_returns_false(self):
        self.assertFalse(self.run_with({"HOME": "/home/x"}, systemd="")[0])
        self.assertFalse(self.run_with({"HOME": "/home/x"})[0])
        self.assertFalse(self.run_with({"DISPLAY": ":0"}, opened=1)[0])


if __name__ == "__main__":
    unittest.main()
