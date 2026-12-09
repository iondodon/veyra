import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from test_provider_support import temp_dir

from providers import desktop
from providers.antigravity import Antigravity
from providers.claude_code import ClaudeCode

# Tries to start the program named in argv[1]: prints "refused" if the sandbox stops it, else "ran".
PROBE = """import subprocess, sys
try:
    subprocess.run([sys.argv[1], "-h"], capture_output=True, timeout=10)
except PermissionError:
    print("refused")
else:
    print("ran")
"""


class Confined(unittest.TestCase):
    """How Veyra starts the official clients: on macOS in a sandbox, on Linux as they are."""

    def clients(self):
        root = temp_dir(self)
        env = {"PATH": os.environ.get("PATH", ""), "VEYRA_CLAUDE_BIN": "/opt/claude", "VEYRA_AGY_BIN": "/opt/agy"}
        return ClaudeCode(root / "claude", env), Antigravity(root / "gemini", env)

    def test_on_linux_the_clients_start_as_they_are(self):
        with patch.object(desktop, "MACOS", False):
            claude, agy = self.clients()
            self.assertEqual(claude.command("auth", "status")[0], "/opt/claude")
            self.assertEqual(agy.command("acp", "--login"), ["/opt/agy", "acp", "--login"])

    def test_on_macos_neither_client_can_open_a_browser_and_agy_cannot_reach_the_keychain(self):
        with patch.object(desktop, "MACOS", True):
            claude, agy = self.clients()
            claude_command, agy_command = claude.command("auth", "status"), agy.command("acp", "--login")
        self.assertEqual(claude_command[:2], [desktop.SANDBOX, "-p"])
        self.assertEqual(claude_command[3], "/opt/claude")
        self.assertIn(f'(deny process-exec (literal "{desktop.OPEN}"))', claude_command[2])
        self.assertNotIn(desktop.KEYCHAIN, claude_command[2])  # Claude Code keys its own entry to its folder.
        self.assertEqual(agy_command[:2], [desktop.SANDBOX, "-p"])
        self.assertEqual(agy_command[3:], ["/opt/agy", "acp", "--login"])
        for refused in (desktop.OPEN, desktop.KEYCHAIN):
            self.assertIn(f'(deny process-exec (literal "{refused}"))', agy_command[2])

    def test_browser_names_a_program_that_does_nothing_on_this_system(self):
        self.assertTrue(os.access(desktop.NO_BROWSER, os.X_OK))
        self.assertEqual(subprocess.run([desktop.NO_BROWSER, "https://example.test/"]).returncode, 0)

    @unittest.skipUnless(sys.platform == "darwin", "macOS's sandbox")
    def test_the_macos_sandbox_refuses_exactly_what_the_profile_names(self):
        def probe(program, keychain):
            command = desktop.confined([sys.executable, "-c", PROBE, program], keychain=keychain)
            return subprocess.run(command, capture_output=True, text=True, timeout=30).stdout.strip()

        self.assertEqual(probe(desktop.KEYCHAIN, keychain=False), "refused")
        self.assertEqual(probe(desktop.OPEN, keychain=False), "refused")
        self.assertEqual(probe(desktop.OPEN, keychain=True), "refused")
        self.assertEqual(probe(desktop.KEYCHAIN, keychain=True), "ran")
        self.assertEqual(probe("/bin/ls", keychain=False), "ran")


if __name__ == "__main__":
    unittest.main()
