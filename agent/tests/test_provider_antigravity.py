import json
import os
from pathlib import Path
import shlex
import threading
import time
import unittest

from test_provider_support import context, temp_dir, temp_vault

from cancellation import Cancellation, Cancelled, scope

import providers
from providers import CommandResult, Context, ProviderError, antigravity
from providers.antigravity import (Antigravity, NOT_VEYRAS_AGENT, OTHER_TOOL, REQUEST_FAILED, google_link,
                                   read_code)

STATE = "google-state-1234"
GOOGLE_URL = ("https://accounts.google.com/o/oauth2/auth?access_type=offline&client_id=fixture.apps"
              "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback&response_type=code"
              f"&scope=openid&state={STATE}")
CODE = "4/0AVGfixture-code_1234"
CONVERSATION = "0b5c3f1e-0000-4000-8000-00000000abcd"

# A stand-in for agy. It records each call (arguments, environment and input) and answers from
# files the test writes into its directory.
FAKE_AGY = """#!/bin/sh
dir=%(dir)s
n=$(cat "$dir/count" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$dir/count"
call="$dir/call.$n"
for arg in "$@"; do printf '%%s\\0' "$arg"; done > "$call.args"
env > "$call.env"
case "$1" in
  models)
    if [ -f "$dir/signed" ]; then echo "gemini-4-hydrogen-high  Gemini 4 Hydrogen (High)"; exit 0; fi
    echo "Error: Please sign in to view available models. Launch the CLI without arguments to sign in."; exit 1 ;;
  acp) . "$dir/login.sh" ;;
  conversations) echo "$4" >> "$dir/cleaned"; exit 0 ;;
  -p=)
    cat > "$call.stdin"
    p=$(cat "$dir/prints" 2>/dev/null || echo 0); p=$((p + 1)); echo "$p" > "$dir/prints"
    mkdir -p "$HOME/.gemini/antigravity-cli/brain/%(conversation)s"
    if [ -f "$dir/reply.$p.sleep" ]; then
      sleep "$(cat "$dir/reply.$p.sleep")" & echo "$!" > "$dir/reply.$p.child"; wait
    fi
    cat "$dir/reply.$p"; exit "$(cat "$dir/reply.$p.code" 2>/dev/null || echo 0)" ;;
esac
"""

LOGIN = f"""echo 'Private diagnostic that must not be shown'
echo 'https://evil.example/o/oauth2/auth?token=private'
echo 'Authentication required. Please visit the URL to log in:'
echo '  {GOOGLE_URL}'
printf 'Enter the authorization code: '
read -r code
printf '%s\\n' "$code" > "$dir/pasted"
cat > "$dir/after"
if [ "$code" = "{CODE}" ]; then touch "$dir/signed"; echo 'Signed in.'; exit 0; fi
echo 'Login failed'; exit 1
"""


# The real CLI's init event lists every tool it has, whatever the agent file grants.
ALL_TOOLS = ("ask_permission", "browser_click_element", "finish", "read_url_content", "run_command", "search_web",
             "view_file", "write_to_file")
REPLIED = [{"step_index": 0, "state": "DONE", "step_type": "user_input"},
           {"step_index": 1, "state": "DONE", "step_type": "agent_response"},
           {"step_index": 2, "state": "DONE", "step_type": "finish"}]


def stream(text="Hello", commands=None, *, steps=(), status="SUCCESS", structured=True, error=None,
           agent="veyra", mode="request-review", init=True):
    events = [{"event": "init", "conversation_id": CONVERSATION,
               "init": {"cwd": "/work", "tools": list(ALL_TOOLS), "permission_mode": mode,
                        "model": "gemini-4-hydrogen-high", "agent": agent}}] if init else []
    events += [{"event": "step_update", "step_update": {"conversation_id": CONVERSATION, **step}}
               for step in [*steps, *REPLIED]]
    result = {"conversation_id": CONVERSATION, "status": status, "response": text}
    if structured:
        result["structured_output"] = {"text": text, "commands": commands or []}
    if error:
        result["error"] = error
    events.append({"event": "result", "result": result})
    return "Some diagnostic line\n" + "".join(json.dumps(event) + "\n" for event in events)


def searched(query, state="DONE"):
    return {"step_index": 2, "state": state, "step_type": "tool", "tool_name": "search_web",
            "tool_info": {"name": "search_web", "parameters": {"query": query}}}


def ran(command, stdout=""):
    return CommandResult(command=command, stdout=stdout, stderr="", exit_code=0, timed_out_after=None)


def gone(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError, IndexError):  # It may exit while being read.
        return True
    return state in ("Z", "X")


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.root = temp_dir(self)
        self.fake = self.root / "fake"
        self.fake.mkdir()
        binary = self.root / "bin/agy"
        binary.parent.mkdir()
        binary.write_text(FAKE_AGY % {"dir": shlex.quote(str(self.fake)), "conversation": CONVERSATION})
        binary.chmod(0o755)
        self.env = {"HOME": "/home/owner", "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VEYRA_AGY_BIN": str(binary),
                    "GEMINI_API_KEY": "AIza-secret", "GOOGLE_API_KEY": "other-secret", "XDG_CONFIG_HOME": "/owner/config",
                    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "HTTPS_PROXY": "http://proxy.test:3128"}
        self.directory = self.root / "secrets/gemini"
        self.vault = temp_vault(self)
        (self.fake / "signed").touch()

    def write(self, name, content):
        (self.fake / name).write_text(content)

    def client(self):
        return Antigravity(self.directory, self.env)

    def provider(self):
        ready = Context(env=self.env, vault=self.vault, claude_dir=self.root / "claude", gemini_dir=self.directory)
        return providers.create("gemini_plan", ready)

    def calls(self):
        count = int((self.fake / "count").read_text()) if (self.fake / "count").exists() else 0
        result = []
        for n in range(1, count + 1):
            prefix = self.fake / f"call.{n}"
            stdin = Path(f"{prefix}.stdin")
            result.append({
                "args": [arg.decode() for arg in Path(f"{prefix}.args").read_bytes().split(b"\0")[:-1]],
                "env": dict(line.split("=", 1) for line in Path(f"{prefix}.env").read_text().splitlines() if "=" in line),
                "stdin": stdin.read_text() if stdin.exists() else None,
            })
        return result

    def requests(self):
        return [call for call in self.calls() if call["args"][:1] == ["-p="]]

    # The client --------------------------------------------------------------------------------

    def test_the_cli_runs_with_a_private_home_and_no_keys_or_keyring(self):
        client = self.client()
        self.assertTrue(client.signed_in())
        passed = self.calls()[-1]["env"]
        self.assertEqual(passed["HOME"], str(self.directory.resolve() / "home"))
        self.assertEqual(passed["DBUS_SESSION_BUS_ADDRESS"], antigravity.NO_KEYRING)
        self.assertEqual(passed["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
        self.assertEqual(passed["HTTPS_PROXY"], "http://proxy.test:3128")
        for hidden in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "XDG_CONFIG_HOME", "VEYRA_AGY_BIN"):
            self.assertNotIn(hidden, passed)
        for folder in (self.directory, self.directory / "home", self.directory / "work"):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)

    def test_sign_in_state_comes_from_the_cli(self):
        self.assertTrue(self.client().signed_in())
        (self.fake / "signed").unlink()
        self.assertFalse(self.client().signed_in())
        with self.assertRaises(ProviderError) as raised:
            self.provider()
        self.assertTrue(raised.exception.sign_in_required)
        self.assertFalse(providers.signed_in("gemini_plan", Context(env=self.env, vault=self.vault, claude_dir=self.root,
                                                                 gemini_dir=self.directory)))

    def test_logout_removes_the_private_login(self):
        client = self.client()
        client.signed_in()
        marker = self.directory / "home/.gemini/antigravity-cli/token"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("x")
        self.assertEqual(client.logout(), "Signed out of Gemini.")
        self.assertFalse((self.directory / "home").exists())

    # Signing in --------------------------------------------------------------------------------

    def start_login(self, script=LOGIN):
        self.write("login.sh", script)
        (self.fake / "signed").unlink(missing_ok=True)
        client = self.client()
        links, errors, shown = [], [], threading.Event()

        def run():
            try:
                client.login(lambda url: (links.append(url), shown.set()), threading.Event(), timeout=30)
            except ProviderError as error:
                errors.append(str(error))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(client._sign_in.cancel)
        self.assertTrue(shown.wait(5), "The sign-in link never arrived.")
        return client, links, errors, thread

    def test_google_link_is_shown_and_the_pasted_code_finishes_sign_in(self):
        client, links, errors, thread = self.start_login()
        self.assertEqual(links, [GOOGLE_URL])
        self.assertEqual(client.code_shown_by, "Google")
        client.enter_code(" " + CODE + "\n")
        thread.join(5)
        self.assertFalse(thread.is_alive(), "The CLI's input ends after the code.")
        self.assertEqual(errors, [])
        self.assertEqual((self.fake / "pasted").read_text().strip(), CODE)
        login = next(call for call in self.calls() if call["args"][:1] == ["acp"])
        self.assertEqual(login["args"], ["acp", "--login"])

    def test_the_code_page_address_works_and_its_state_must_match(self):
        client, _links, errors, thread = self.start_login()
        with self.assertRaisesRegex(ProviderError, "belongs to a different Gemini sign-in"):
            client.enter_code(f"https://antigravity.google/oauth-callback?code={CODE}&state=other-state-5678")
        for text in ("", "short", "has space in it", "x" * 5000, f"https://evil.example/oauth-callback?code={CODE}"):
            with self.assertRaisesRegex(ProviderError, "isn't a Gemini sign-in code"):
                client.enter_code(text)
        self.assertTrue(thread.is_alive())
        client.enter_code(f"https://antigravity.google/oauth-callback?code={CODE}&state={STATE}")
        thread.join(5)
        self.assertEqual(errors, [])
        self.assertEqual((self.fake / "pasted").read_text().strip(), CODE)

    def test_a_rejected_code_is_reported(self):
        client, _links, errors, thread = self.start_login()
        client.enter_code("4/0AVGexpired-code-1234")
        thread.join(5)
        self.assertEqual(len(errors), 1)
        self.assertIn("Gemini sign-in wasn't completed", errors[0])

    def test_a_saved_login_needs_no_sign_in(self):
        self.write("login.sh", "touch \"$dir/ran\"\n")
        steps = []
        self.client().login(lambda _url: None, threading.Event(), timeout=5, on_step=steps.append)
        self.assertFalse((self.fake / "ran").exists())
        self.assertEqual(steps, ["Starting Gemini sign-in…"])

    def test_only_googles_link_for_the_cli_is_shown(self):
        self.assertEqual(google_link(GOOGLE_URL), STATE)
        self.assertEqual(google_link(GOOGLE_URL.replace("/o/oauth2/auth", "/o/oauth2/v2/auth")), STATE)
        for url in (GOOGLE_URL.replace("accounts.google.com", "evil.example"),
                    GOOGLE_URL.replace("https://", "http://"),
                    GOOGLE_URL.replace("accounts.google.com", "user@accounts.google.com"),
                    GOOGLE_URL.replace("antigravity.google", "evil.example"),
                    GOOGLE_URL.replace("client_id=fixture.apps&", ""),
                    GOOGLE_URL + "&redirect_uri=https%3A%2F%2Fevil.example",
                    GOOGLE_URL + "#fragment"):
            self.assertIsNone(google_link(url), url)
        self.assertEqual(read_code(CODE), (CODE, None))
        self.assertIsNone(read_code("https://antigravity.google/oauth-callback?state=x"))

    # Requests ----------------------------------------------------------------------------------

    def test_a_request_runs_as_veyras_agent_with_only_its_reply_tool(self):
        self.write("reply.1", stream("Let me check.", ["uname -r"]))
        self.write("reply.2", stream("Linux 7.3."))
        provider = self.provider()
        self.assertEqual(provider.model, "gemini-4-hydrogen-high")
        reply = provider.ask("Be Veyra.", "Which kernel?", web_search=False)
        self.assertEqual((reply.text, reply.commands, reply.search), ("Let me check.", ["uname -r"], None))
        request = self.requests()[0]
        args = request["args"]
        self.assertEqual(args[:4], ["-p=", "--agent", "veyra", "--model"])
        self.assertIn("--disable-slash-commands", args)
        self.assertEqual(json.loads(args[args.index("--json-schema") + 1])["required"], ["text", "commands"])
        settings = json.loads(args[args.index("--settings") + 1])
        self.assertIn("command(*)", settings["permissions"]["deny"])
        self.assertIn("read_file(*)", settings["permissions"]["deny"])
        message = json.loads(request["stdin"])
        self.assertEqual(message["event"], "user")
        self.assertEqual(json.loads(message["message"]["content"]),
                         {"conversation": [{"role": "user", "content": "Which kernel?"}]})
        agent = (self.directory / "work/.agents/agents/veyra.md").read_text()
        self.assertIn("tools:\n  - finish\nmainAgent: true", agent)
        self.assertIn("Be Veyra.", agent)
        self.assertIn("web search is off", agent)

        reply = provider.report("Be Veyra.", [ran("uname -r", "7.3.6")], web_search=False)
        self.assertEqual(reply.text, "Linux 7.3.")
        turns = json.loads(json.loads(self.requests()[1]["stdin"])["message"]["content"])["conversation"]
        self.assertEqual(turns[1]["content"]["commands"], ["uname -r"])
        self.assertEqual(turns[2]["content"][0]["output"][0]["stdout"], "7.3.6")
        # Each run's saved conversation is deleted, with its working folder.
        self.assertEqual((self.fake / "cleaned").read_text().split(), [CONVERSATION, CONVERSATION])
        self.assertFalse((self.directory / f"home/.gemini/antigravity-cli/brain/{CONVERSATION}").exists())

    def test_web_search_adds_only_search_web_and_is_reported(self):
        self.write("reply.1", stream("Kernel 7.3.8, per kernel.org.",
                                     steps=[searched("latest kernel"), searched("kernel.org", "ERROR")]))
        reply = self.provider().ask("Be Veyra.", "Latest kernel?", web_search=True)
        self.assertEqual(reply.search.event(), {"searches": 1, "failures": 1, "sources": []})
        agent = (self.directory / "work/.agents/agents/veyra.md").read_text()
        self.assertIn("tools:\n  - finish\n  - search_web\n", agent)

    def test_any_other_tool_stops_the_request(self):
        provider = self.provider()
        run = {"step_index": 1, "state": "ACTIVE", "step_type": "tool", "tool_name": "run_command",
               "tool_info": {"name": "run_command", "parameters": {"CommandLine": "uname -r"}}}
        self.write("reply.1", stream("Hi", steps=[run]))
        with self.assertRaises(ProviderError) as raised:
            provider.ask("Be Veyra.", "Hello")
        self.assertEqual(str(raised.exception), OTHER_TOOL)
        self.write("reply.2", stream("Hi", steps=[searched("news")]))
        with self.assertRaisesRegex(ProviderError, "a tool that Veyra doesn't allow"):
            provider.ask("Be Veyra.", "Hello", web_search=False)
        self.assertEqual(provider._history, [])

    def test_the_run_must_be_veyras_agent_in_review_mode(self):
        provider = self.provider()
        for n, reply in enumerate((stream("Hi", agent="default"), stream("Hi", mode="always-proceed"),
                                   stream("Hi", init=False)), start=1):
            self.write(f"reply.{n}", reply)
            with self.assertRaises(ProviderError) as raised:
                provider.ask("Be Veyra.", "Hello")
            self.assertEqual(str(raised.exception), NOT_VEYRAS_AGENT)
        self.assertEqual(provider._history, [])
        self.write("reply.4", stream("Hi"))
        self.assertEqual(provider.ask("Be Veyra.", "Hello").text, "Hi", "The full tool list in init is fine.")

    def test_failures_are_plain_and_leave_the_history_alone(self):
        provider = self.provider()
        for n, reply in enumerate((stream("x", status="ERROR", structured=False, error="internal: private detail"),
                                   stream("x", structured=False), "not json at all\n"), start=1):
            self.write(f"reply.{n}", reply)
            with self.assertRaises(ProviderError) as raised:
                provider.ask("Be Veyra.", "Hello")
            self.assertEqual(str(raised.exception), REQUEST_FAILED)
        self.assertEqual(provider._history, [])
        self.write("reply.4", "Authentication required. Please visit the URL to log in:\n")
        with self.assertRaises(ProviderError) as raised:
            provider.ask("Be Veyra.", "Hello")
        self.assertTrue(raised.exception.sign_in_required)

    def test_a_reached_usage_limit_says_when_it_resets(self):
        provider = self.provider()
        # As the CLI reports it, without the steps a reply has.
        quota = stream("", status="ERROR", structured=False, error=(
            "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 2h1m13s."))
        self.write("reply.1", quota)
        with self.assertRaises(ProviderError) as raised:
            provider.ask("Be Veyra.", "Hello")
        self.assertEqual(str(raised.exception),
                         "Your Gemini plan's usage limit is reached; it resets in 2h1m13s. API billing was not used.")
        # A run can fail before its init event; that's its own failure, not an unchecked agent.
        self.write("reply.2", stream("", status="ERROR", structured=False, error="RESOURCE_EXHAUSTED (code 429)",
                                     init=False))
        with self.assertRaisesRegex(ProviderError, r"usage limit is reached\. API billing"):
            provider.ask("Be Veyra.", "Hello")

    def test_stop_ends_the_cli_and_its_children_at_once(self):
        provider = self.provider()
        self.write("reply.1", stream("Too late"))
        self.write("reply.1.sleep", "30")
        job, outcome = Cancellation(), []

        def ask():
            with scope(job):
                try:
                    outcome.append(provider.ask("Be Veyra.", "Think for a long time"))
                except Cancelled as stopped:
                    outcome.append(stopped)

        worker = threading.Thread(target=ask)
        worker.start()
        child = self.fake / "reply.1.child"
        deadline = time.monotonic() + 5
        while not (child.exists() and child.read_text().strip()) and time.monotonic() < deadline:
            time.sleep(0.02)
        stopped_at = time.monotonic()
        job.cancel()
        worker.join(5)
        self.assertLess(time.monotonic() - stopped_at, 2)
        self.assertIsInstance(outcome[0], Cancelled)
        self.assertTrue(gone(int(child.read_text())))
        self.assertEqual(provider._history, [])


if __name__ == "__main__":
    unittest.main()
