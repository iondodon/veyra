"""The supervisor as the owner runs it: an entry script, an opaque agent, real signals."""

import http.client
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from support import SAY_READY, commit_all, free_port, git, make_repository, process_exists, wait_until, write

from lifecycle import acquire_lock

OPAQUE_START = ('#!/bin/sh\n[ "$#" = 0 ] || exit 99\necho "$$" > "$VEYRA_TEST_PID_FILE"\n'
                'echo opaque-process\necho "env=${VEYRA_WEB_PORT-unset},${VEYRA_RECOVERY_PORT-unset}"\n'
                + SAY_READY + 'exec sleep 120\n')


class SupervisorProcessTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repository(self, OPAQUE_START, with_supervisor=True)
        self.port = free_port()  # Recovery's.
        self.web_port = free_port()  # Only to see that the agent's own settings pass through untouched.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.pid_file = Path(scratch.name) / "agent.pid"
        self.cookie = None

    def launch(self, port=None):
        process = subprocess.Popen(
            [sys.executable, str(self.root / "supervisor/supervisor")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "VEYRA_RECOVERY_PORT": str(port or self.port), "VEYRA_WEB_PORT": str(self.web_port),
                 "VEYRA_TEST_PID_FILE": str(self.pid_file)})
        self.addCleanup(self.terminate, process)
        return process

    @staticmethod
    def terminate(process):
        if process.poll() is None:
            process.kill()
        process.communicate()

    def api(self, path="/api/recovery", payload=None):
        if self.cookie is None:
            self.cookie = self.claim()
        return json.loads(self.http(path, payload, {"Cookie": self.cookie})[2])

    def claim(self):
        """Set the fresh repository's first password, as its first visitor; return that session."""
        status, headers, _ = self.http("/api/password", {"new_password": "supervisor test"})
        if status != 200:
            raise OSError(f"couldn't set the first password ({status})")
        return headers["Set-Cookie"].split(";")[0]

    def http(self, path, payload=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request("POST" if payload else "GET", path,
                               body=json.dumps(payload) if payload else None,
                               headers={"Origin": f"http://127.0.0.1:{self.port}",
                                        "Content-Type": "application/json", **(headers or {})})
            response = connection.getresponse()
            return response.status, response.headers, response.read()
        finally:
            connection.close()

    def wait_for(self, predicate, timeout=20):
        def check():
            try:
                state = self.api()
            except OSError:
                return None
            return state if predicate(state) else None
        state = wait_until(check, timeout)
        if state is None:
            self.fail(f"the supervisor never reached the expected state; last status: {self.safe_status()}\n"
                      f"its log ends:\n{self.log_end()}")
        return state

    def log_end(self, lines=30):
        try:
            return "\n".join((self.root / "state/supervisor/supervisor.log").read_text().splitlines()[-lines:])
        except OSError as exc:
            return str(exc)

    def safe_status(self):
        try:
            return self.api()
        except OSError as exc:
            return exc

    def agent_pid(self):
        return int(self.pid_file.read_text())

    def test_black_box_lifecycle_and_recovery(self):
        supervisor = self.launch()
        first = git(self.root, "rev-parse", "HEAD")

        state = self.wait_for(lambda s: s["ready"] and s["last_working"] == first)
        self.assertIn("opaque-process", state["diagnostics"])
        self.assertIn(f"env={self.web_port},unset", state["diagnostics"])
        self.assertTrue(state["running"])
        self.assertNotIn("agent_port", state)
        self.assertFalse((self.root / "state/run").exists(), "No socket: the agent's traffic isn't the supervisor's.")
        log = self.root / "state/supervisor/supervisor.log"
        self.assertEqual(log.stat().st_mode & 0o777, 0o600)
        self.assertIn("opaque-process", log.read_text())
        self.assertEqual((self.root / "state/supervisor/lock").read_text().strip(), str(supervisor.pid))

        second = self.launch(free_port())
        _out, err = second.communicate(timeout=10)
        self.assertEqual(second.returncode, 1)
        self.assertIn(f"pid {supervisor.pid}", err.decode())

        write(self.root, "agent/START", "#!/bin/sh\necho broken >&2\nexit 7\n")
        broken = commit_all(self.root, "broken")
        self.wait_for(lambda s: "exited with code 7" in (s["error"] or "") and "broken" in s["diagnostics"])

        preview = self.api("/api/recovery/preview", {"action": "restore"})
        self.assertEqual(preview["target"], first)
        self.assertEqual(self.api("/api/recovery/action",
                                  {"action": "restore", "token": preview["token"], "confirmed": True}), {"ok": True})
        state = self.wait_for(lambda s: s["ready"] and s["revision"] not in (first, broken))
        self.assertEqual(git(self.root, "rev-parse", "HEAD^"), broken)
        self.assertEqual((self.root / "agent/START").read_text(), OPAQUE_START)
        self.assertIsNone(state["error"])

        write(self.root, "agent/START", "uncommitted draft\n")
        self.api("/api/recovery/action", {"action": "retry"})
        self.wait_for(lambda s: not s["running"] and not s["busy"] and "uncommitted" in (s["error"] or ""))

        supervisor.send_signal(signal.SIGTERM)
        out, err = supervisor.communicate(timeout=10)
        self.assertEqual(supervisor.returncode, 0)
        self.assertEqual(err, b"")
        self.assertIn(f"Recovery is at http://localhost:{self.port}".encode(), out)
        self.assertNotIn(str(self.web_port).encode(), out)

    def test_the_recovery_port_must_be_a_port_number(self):
        for env in ({"VEYRA_RECOVERY_PORT": "nope"}, {"VEYRA_RECOVERY_PORT": "70000"}):
            with self.subTest(env=env):
                process = subprocess.run([sys.executable, str(self.root / "supervisor/supervisor")],
                                         capture_output=True, timeout=10, env={**os.environ, **env})
                self.assertEqual(process.returncode, 1)
                self.assertIn(b"Veyra couldn't start", process.stderr)

    def test_sigint_stops_the_agent_and_releases_the_lock(self):
        supervisor = self.launch()
        self.wait_for(lambda s: s["ready"])
        self.assertTrue(wait_until(lambda: self.pid_file.exists() and self.pid_file.read_text().strip()))
        agent = self.agent_pid()
        self.assertTrue(process_exists(agent))

        supervisor.send_signal(signal.SIGINT)
        _out, err = supervisor.communicate(timeout=10)
        self.assertEqual(supervisor.returncode, 0)
        self.assertEqual(err, b"")
        self.assertTrue(wait_until(lambda: not process_exists(agent)))
        os.close(acquire_lock(self.root / "state/supervisor"))



class PythonVersionTests(unittest.TestCase):
    def test_an_older_python_than_3_10_is_refused_before_anything_starts(self):
        supervisor = Path(__file__).resolve().parents[1] / "supervisor"
        with patch.object(sys, "version_info", (3, 9, 6, "final", 0)), self.assertRaises(SystemExit) as stopped:
            runpy.run_path(str(supervisor))
        self.assertIn("Veyra needs Python 3.10 or newer", str(stopped.exception.code))


if __name__ == "__main__":
    unittest.main()
