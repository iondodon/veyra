from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

START = Path(__file__).resolve().parents[1] / "START"
# A python3 that answers -V like Python 3.9 and fails START's version check, as 3.9 would.
OLD_PYTHON = '#!/bin/sh\n[ "$1" = -V ] && { echo "Python 3.9.6"; exit 0; }\nexit 1\n'


class Start(unittest.TestCase):
    """agent/START refuses Python older than 3.10 before it makes or uses the environment."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        (self.root / "agent").mkdir()
        shutil.copy(START, self.root / "agent/START")

    def fake(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(OLD_PYTHON)
        path.chmod(0o755)

    def start(self):
        return subprocess.run([str(self.root / "agent/START")], capture_output=True, text=True, timeout=30,
                              env={"PATH": f"{self.root / 'bin'}:/usr/bin:/bin"})

    def test_an_old_python3_is_refused_with_its_version(self):
        self.fake(self.root / "bin/python3")
        result = self.start()
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stderr, "[agent] Python 3.10 or newer is required, and python3 is Python 3.9.6.\n")
        self.assertFalse((self.root / ".venv").exists())

    def test_an_environment_made_by_an_old_python_is_refused(self):
        self.fake(self.root / ".venv/bin/python")
        result = self.start()
        self.assertEqual(result.returncode, 2)
        self.assertIn("older than Python 3.10. Delete .venv and start again.", result.stderr)


if __name__ == "__main__":
    unittest.main()
