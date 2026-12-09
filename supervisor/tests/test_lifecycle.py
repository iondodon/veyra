"""Lock, candidate validation, agent processes and the main loop, in process."""

import os
from pathlib import Path
import re
import tempfile
import time
import unittest
from unittest.mock import patch

from support import LONG_RUNNING_START, SAY_READY, git, make_repository, process_exists, wait_until, write

from journal import Journal
import lifecycle
from lifecycle import AgentProcess, Lifecycle, SupervisorError, acquire_lock, validate_candidate
from recovery import Recovery
from repository import Repository


class LockTests(unittest.TestCase):
    def state_dir(self) -> Path:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / "state" / "supervisor"

    def test_lock_file_records_the_holder_pid(self):
        state = self.state_dir()
        self.addCleanup(os.close, acquire_lock(state))
        self.assertEqual((state / "lock").read_text().strip(), str(os.getpid()))

    def test_second_supervisor_is_refused_and_told_which_pid_to_stop(self):
        state = self.state_dir()
        self.addCleanup(os.close, acquire_lock(state))
        with self.assertRaisesRegex(SupervisorError, f"already running.*pid {os.getpid()}"):
            acquire_lock(state)

    def test_lock_is_released_when_closed(self):
        state = self.state_dir()
        os.close(acquire_lock(state))
        self.addCleanup(os.close, acquire_lock(state))

    def test_separate_repositories_run_side_by_side(self):
        self.addCleanup(os.close, acquire_lock(self.state_dir()))
        self.addCleanup(os.close, acquire_lock(self.state_dir()))


class CandidateValidationTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repository(self)
        self.repo = Repository(self.root)
        self.head = self.repo.head()

    def test_clean_checkout_is_accepted(self):
        self.assertEqual(validate_candidate(self.repo, self.head), self.root / "agent")

    def test_uncommitted_change_is_refused(self):
        write(self.root, "agent/START", "#!/bin/sh\necho draft\n")
        with self.assertRaisesRegex(SupervisorError, "uncommitted"):
            validate_candidate(self.repo, self.head)

    def test_untracked_file_is_refused(self):
        write(self.root, "agent/draft.py", "draft\n")
        with self.assertRaisesRegex(SupervisorError, "uncommitted"):
            validate_candidate(self.repo, self.head)

    def test_untracked_start_is_refused(self):
        git(self.root, "rm", "-q", "--cached", "agent/START")
        with self.assertRaisesRegex(SupervisorError, "not tracked"):
            validate_candidate(self.repo, self.head)

    def test_symlinked_agent_directory_is_refused(self):
        (self.root / "agent").rename(self.root / "elsewhere")
        (self.root / "agent").symlink_to(self.root / "elsewhere", target_is_directory=True)
        with self.assertRaisesRegex(SupervisorError, "real directory"):
            validate_candidate(self.repo, self.head)

    def test_non_executable_start_is_refused(self):
        (self.root / "agent/START").chmod(0o644)
        with self.assertRaisesRegex(SupervisorError, "not executable"):
            validate_candidate(self.repo, self.head)

    def test_head_moving_during_the_check_is_refused(self):
        with patch.object(self.repo, "head", return_value="0" * 40):
            with self.assertRaisesRegex(SupervisorError, "changed during its startup check"):
                validate_candidate(self.repo, self.head)


class AgentProcessTests(unittest.TestCase):
    def start(self, script):
        root = make_repository(self, script)
        lines = []
        agent = AgentProcess(root / "agent", lines.append)
        self.addCleanup(agent.stop, lambda _text: None)
        return root, agent, lines

    def test_start_runs_without_arguments_in_its_own_session(self):
        root, agent, lines = self.start(
            '#!/bin/sh\necho "args=$#"\necho "cwd=$(pwd -P)"\n'
            'read line || echo stdin=closed\necho "" ; echo "   "\necho complaint >&2\nexec sleep 120\n')
        self.assertTrue(wait_until(lambda: len(lines) >= 4))
        self.assertEqual(lines, ["args=0", f"cwd={(root / 'agent').resolve()}", "stdin=closed", "complaint"])
        self.assertEqual(os.getsid(agent.pid), agent.pid)
        self.assertEqual(os.getpgid(agent.pid), agent.pid)

    def test_stop_terminates_the_whole_process_group(self):
        _root, agent, lines = self.start("#!/bin/sh\nsleep 120 &\necho child=$!\nwait\n")
        self.assertTrue(wait_until(lambda: lines))
        child = int(lines[0].split("=")[1])
        notes = []
        agent.stop(notes.append)
        self.assertFalse(agent.running())
        self.assertTrue(wait_until(lambda: not process_exists(child)))
        self.assertEqual(notes, [f"Stopping pid {agent.pid}."])

    def test_stop_kills_an_agent_that_ignores_sigterm(self):
        _root, agent, lines = self.start("#!/bin/sh\ntrap '' TERM\necho ready\nwhile :; do sleep 0.1; done\n")
        self.assertTrue(wait_until(lambda: lines))
        notes = []
        with patch.object(lifecycle, "STOP_TIMEOUT_SECONDS", 0.3):
            agent.stop(notes.append)
        self.assertFalse(agent.running())
        self.assertIn("killing it", notes[-1])


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.marker = Path(tempfile.mkdtemp()) / "crashed-once"
        self.addCleanup(lambda: self.marker.unlink(missing_ok=True) or self.marker.parent.rmdir())
        patcher = patch.dict(os.environ, {"VEYRA_TEST_MARKER": str(self.marker)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def make(self, start="#!/bin/sh\necho started\n" + SAY_READY + "exec sleep 120\n"):
        self.root = make_repository(self, start)
        state = self.root / "state" / "supervisor"
        self.journal = Journal(state / "supervisor.log")
        self.recovery = Recovery(Repository(self.root), state, self.journal)
        self.lifecycle = Lifecycle(Repository(self.root), self.journal, self.recovery)
        self.addCleanup(self.lifecycle.stop_agent)
        return self.lifecycle

    def head(self):
        return git(self.root, "rev-parse", "HEAD")

    def test_starts_the_checked_out_version_and_marks_it_working(self):
        life = self.make()
        with patch.object(lifecycle, "WORKING_AFTER_SECONDS", 0.2):
            life.step()
            self.assertTrue(life.agent.running())
            self.assertEqual(life.active_revision, self.head())
            self.assertIsNone(self.recovery.last_working)
            time.sleep(0.3)
            life.step()
        self.assertEqual(self.recovery.last_working, self.head())
        self.assertIn(self.head(), (self.root / "state/supervisor/last_working.json").read_text())
        self.assertIn("says it is ready", "\n".join(self.journal.recent(10)))

    def test_a_version_that_never_says_it_is_ready_is_never_recorded_as_working(self):
        life = self.make(LONG_RUNNING_START)
        with patch.object(lifecycle, "WORKING_AFTER_SECONDS", 0.1), patch.object(lifecycle, "QUIET_AFTER_SECONDS", 0.2):
            life.step()
            time.sleep(0.3)
            life.step()
            life.step()
        self.assertTrue(life.agent.running())
        self.assertFalse(life.status()["ready"])
        self.assertIsNone(self.recovery.last_working)
        notes = "\n".join(self.journal.recent(10))
        self.assertEqual(notes.count("without sending READY=1 to NOTIFY_SOCKET"), 1)

    def test_ready_may_come_with_other_notify_assignments(self):
        say = SAY_READY.replace('b"READY=1"', 'b"STATUS=Starting\\nMAINPID=1\\nREADY=1\\n"')
        life = self.make("#!/bin/sh\n" + say + "exec sleep 120\n")
        life.step()
        self.assertTrue(wait_until(lambda: life.status()["ready"]))

    def test_other_notify_messages_are_not_ready(self):
        say = SAY_READY.replace('b"READY=1"', 'b"STATUS=READY=1\\nREADY=0"')
        life = self.make("#!/bin/sh\n" + say + "echo said\nexec sleep 120\n")
        life.step()
        self.assertTrue(wait_until(lambda: "said" in life.status()["diagnostics"]))
        time.sleep(0.4)
        self.assertFalse(life.status()["ready"])

    def test_each_run_gets_a_private_notify_socket_until_it_stops(self):
        life = self.make('#!/bin/sh\necho "socket=$NOTIFY_SOCKET"\n' + SAY_READY + SAY_READY + "exec sleep 120\n")
        life.step()
        self.assertTrue(wait_until(lambda: life.status()["ready"]))
        found = re.search(r"socket=(\S+)", "\n".join(life.status()["diagnostics"]))
        socket_path = Path(found.group(1))
        self.assertEqual(socket_path.parent.stat().st_mode & 0o777, 0o700)
        self.assertTrue(socket_path.is_socket(), "Still open after ready, for later notify messages.")
        self.assertNotIn("Error", "\n".join(life.status()["diagnostics"]), "Saying ready twice is harmless.")
        life.stop_agent()
        self.assertTrue(wait_until(lambda: not socket_path.parent.exists()))

    def test_the_notify_socket_goes_when_the_agent_exits_on_its_own(self):
        life = self.make('#!/bin/sh\necho "socket=$NOTIFY_SOCKET"\nsleep 0.3\n')
        life.step()
        self.assertTrue(wait_until(lambda: "socket=" in "\n".join(life.status()["diagnostics"])))
        found = re.search(r"socket=(\S+)", "\n".join(life.status()["diagnostics"]))
        self.assertTrue(wait_until(lambda: not Path(found.group(1)).parent.exists()))

    def test_new_head_stops_the_old_agent_and_starts_the_new_one(self):
        life = self.make()
        life.step()
        old = life.agent.pid
        write(self.root, "agent/START", "#!/bin/sh\necho second\nexec sleep 120\n")
        git(self.root, "commit", "-qam", "second")
        life.step()
        self.assertNotEqual(life.agent.pid, old)
        self.assertFalse(process_exists(old))
        self.assertEqual(life.active_revision, self.head())
        self.assertTrue(wait_until(lambda: "second" in self.journal.recent(40)))

    def test_rejected_candidate_is_retried_only_after_it_changes(self):
        life = self.make()
        write(self.root, "agent/draft.py", "one\n")
        life.step()
        self.assertIsNone(life.agent)
        self.assertIn("uncommitted", self.journal.error)
        logged = len(self.journal.recent(120))
        for _ in range(3):
            life.step()
        self.assertEqual(len(self.journal.recent(120)), logged)
        write(self.root, "agent/draft.py", "same status, new content\n")
        life.step()
        self.assertEqual(len(self.journal.recent(120)), logged)
        write(self.root, "agent/second.py", "two\n")
        life.step()
        self.assertEqual(len(self.journal.recent(120)), logged + 1)
        git(self.root, "clean", "-qf", "agent")
        life.step()
        self.assertTrue(life.agent.running())
        self.assertIsNone(self.journal.error)

    def test_crash_restarts_the_same_clean_version_after_a_second(self):
        life = self.make('#!/bin/sh\nif [ ! -e "$VEYRA_TEST_MARKER" ]; then : > "$VEYRA_TEST_MARKER"; exit 3; fi\n'
                         'exec sleep 120\n')
        life.step()
        self.assertTrue(wait_until(lambda: not life.agent.running()))
        life.step()
        self.assertIsNone(life.agent)
        self.assertIn("exited with code 3; restarting", self.journal.error)
        life.step()
        self.assertIsNone(life.agent)
        time.sleep(lifecycle.RESTART_DELAY_SECONDS)
        life.step()
        self.assertTrue(life.agent.running())
        self.assertEqual(life.active_revision, self.head())
        self.assertIn("exited with code 3", self.journal.error)

    def test_crash_after_the_tree_changed_reports_and_waits(self):
        life = self.make("#!/bin/sh\nexit 3\n")
        life.step()
        self.assertTrue(wait_until(lambda: not life.agent.running()))
        write(self.root, "agent/draft.py", "draft\n")
        life.step()
        self.assertIsNone(life.agent)
        self.assertTrue(any("no longer checked out" in line for line in self.journal.recent(40)))
        self.assertIn("uncommitted", self.journal.error)
        time.sleep(lifecycle.RESTART_DELAY_SECONDS)
        life.step()
        self.assertIsNone(life.agent)

    def test_retry_request_restarts_the_agent_on_the_lifecycle_thread(self):
        life = self.make()
        life.step()
        old = life.agent.pid
        self.recovery.request({"action": "retry"})
        self.assertTrue(life.status()["busy"])
        life.step()
        self.assertNotEqual(life.agent.pid, old)
        self.assertFalse(life.status()["busy"])

    def test_status_describes_the_running_version(self):
        life = self.make()
        life.step()
        self.assertTrue(wait_until(lambda: "started" in life.status()["diagnostics"]))
        status = life.status()
        self.assertEqual(set(status), {"running", "ready", "busy", "error", "revision", "active_revision",
                                       "last_working", "changes", "diagnostics"})
        self.assertTrue(status["running"])
        self.assertTrue(wait_until(lambda: life.status()["ready"]))
        self.assertFalse(status["busy"])
        self.assertEqual(status["revision"], self.head())
        self.assertEqual(status["active_revision"], self.head())
        self.assertEqual(status["changes"], [])


if __name__ == "__main__":
    unittest.main()
