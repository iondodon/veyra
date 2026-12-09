"""Run the agent from the checked-out commit and follow HEAD.

The agent is a black box: `agent/START` with no arguments, in its own process
group, with the supervisor's environment unchanged except for NOTIFY_SOCKET.
Whatever it serves and however it serves it is its own business. It says it is
ready the way any service tells systemd: it sends "READY=1" to the datagram
socket NOTIFY_SOCKET names (systemd's notify protocol). Each run gets its own
private socket, open until that run exits; other notify messages are ignored. A new HEAD is a new version. A version that has said it is
ready and keeps running for ten seconds becomes the last working version that
recovery can restore. SIGTERM stops it; after five seconds the whole process
group is killed.
"""

import fcntl
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time

from recovery import RecoveryError
from repository import GitError

NOTIFY_SOCKET = "NOTIFY_SOCKET"
NOTIFY_MESSAGE_BYTES = 4096
NOTIFY_POLL_SECONDS = 0.25
QUIET_AFTER_SECONDS = 60.0  # When a version that hasn't said it is ready gets a note in the log.
POLL_INTERVAL_SECONDS = 0.25
RESTART_DELAY_SECONDS = 1.0
STOP_TIMEOUT_SECONDS = 5.0
WORKING_AFTER_SECONDS = 10.0
DIAGNOSTICS_SHOWN = 40


class SupervisorError(RuntimeError):
    pass


def acquire_lock(state_dir) -> int:
    """Hold the repository's single-instance lock; return its descriptor.

    Keep the descriptor open while the supervisor runs. The kernel releases
    the lock when it is closed or the process exits.
    """
    state_dir = Path(state_dir)
    path = state_dir / "lock"
    try:
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise SupervisorError(f"could not open {path}: {exc}") from None
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = os.pread(descriptor, 32, 0).decode("utf-8", "replace").strip()
        os.close(descriptor)
        raise SupervisorError(
            "another supervisor is already running for this repository"
            + (f" (pid {holder})" if holder.isdigit() else "")
            + "; stop it before starting a new one") from None
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, f"{os.getpid()}\n".encode(), 0)
    return descriptor


def validate_candidate(repo, revision: str) -> Path:
    """Check that the checked-out agent/ is exactly `revision`; return agent/."""
    agent = repo.root / "agent"
    if agent.is_symlink():
        raise SupervisorError("agent/ must be a real directory, not a link")
    if not agent.is_dir():
        raise SupervisorError("agent/ does not exist")
    start = agent / "START"
    if not start.is_file():
        raise SupervisorError("agent/START does not exist")
    if not os.access(start, os.X_OK):
        raise SupervisorError("agent/START is not executable")
    if not repo.is_tracked("agent/START"):
        raise SupervisorError("agent/START is not tracked by Git")
    _require_clean(repo)
    if repo.head() != revision:
        raise SupervisorError("the checked-out commit changed during its startup check; checking the new one")
    _require_clean(repo)
    return agent


def _require_clean(repo) -> None:
    if repo.agent_changes():
        raise SupervisorError("agent/ has uncommitted changes; commit or discard them first")


class AgentProcess:
    """One run of agent/START and everything in its process group."""

    def __init__(self, agent_dir: Path, on_line, env=None):
        # A fresh socket in a private folder for each run, so only this run can say it is ready.
        self._notify_dir = tempfile.mkdtemp(prefix="veyra-notify-")
        self._notify_lock = threading.Lock()
        self._notify = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            path = os.path.join(self._notify_dir, "notify")
            self._notify.bind(path)
            self._notify.settimeout(NOTIFY_POLL_SECONDS)
            self.popen = subprocess.Popen(
                [str(agent_dir / "START")], cwd=agent_dir, start_new_session=True,
                env={**(os.environ if env is None else env), NOTIFY_SOCKET: path},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="backslashreplace")
        except BaseException:
            self._close_notify()
            raise
        self.pid = self.popen.pid
        self.said_ready = threading.Event()
        self._group_gone = False
        threading.Thread(target=self._relay, args=(on_line,), daemon=True).start()
        threading.Thread(target=self._listen, daemon=True).start()

    def _relay(self, on_line) -> None:
        with self.popen.stdout as output:
            for line in output:
                if line.strip():
                    on_line(line.rstrip())

    def _listen(self) -> None:
        """Watch for READY=1 for as long as the agent runs, so later notify messages never fail."""
        try:
            while True:
                try:
                    message = self._notify.recv(NOTIFY_MESSAGE_BYTES)
                except socket.timeout:
                    if not self.running():
                        return
                    continue
                # One message may carry several newline-separated assignments.
                if b"READY=1" in (line.strip() for line in message.split(b"\n")):
                    self.said_ready.set()
        except OSError:
            pass  # Closed by stop().
        finally:
            self._close_notify()

    def _close_notify(self) -> None:
        with self._notify_lock:
            self._notify.close()
            shutil.rmtree(self._notify_dir, ignore_errors=True)

    def running(self) -> bool:
        return self.popen.poll() is None

    def ready(self) -> bool:
        return self.said_ready.is_set() and self.running()

    @property
    def returncode(self):
        return self.popen.poll()

    def stop(self, note) -> None:
        """SIGTERM the group, wait up to five seconds, then SIGKILL it."""
        try:
            self._stop(note)
        finally:
            self._close_notify()

    def _stop(self, note) -> None:
        if not self._group_alive():
            return
        note(f"Stopping pid {self.pid}.")
        self._signal(signal.SIGTERM)
        deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
        while self._group_alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        if self._group_alive():
            note(f"Pid {self.pid} did not stop within {STOP_TIMEOUT_SECONDS:g} seconds; killing it.")
            self._signal(signal.SIGKILL)
            try:
                self.popen.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    def _group_alive(self) -> bool:
        # Reap the leader first: a zombie still counts as a group member.
        self.popen.poll()
        if not self._group_gone:
            try:
                os.killpg(self.pid, 0)
            except ProcessLookupError:
                # Never signal this group id again: the kernel may reuse it.
                self._group_gone = True
            except PermissionError:
                pass
        return not self._group_gone

    def _signal(self, signum) -> None:
        if not self._group_gone:
            try:
                os.killpg(self.pid, signum)
            except ProcessLookupError:
                self._group_gone = True


class Lifecycle:
    """The supervisor's main loop. Only this thread starts or stops the agent."""

    def __init__(self, repo, journal, recovery, agent_env=None):
        self.repo = repo
        self.agent_env = agent_env
        self.journal = journal
        self.recovery = recovery
        self.agent = None
        self.active_revision = None
        self.started_at = None
        self.proven = False
        self.announced = False
        self.quiet_noted = False
        self.restart_at = None
        self.rejected = None
        self.switching = False
        self._unreadable = None

    def run(self, shutdown) -> None:
        while not shutdown.requested:
            self.step()
            time.sleep(POLL_INTERVAL_SECONDS)

    def step(self) -> None:
        job = self.recovery.take_request()
        try:
            if job is not None:
                self._recover(job)
            self._follow_head()
        finally:
            if job is not None:
                self.recovery.finish()

    def stop_agent(self) -> None:
        """Stop the agent and forget any pending crash restart."""
        if self.agent is not None:
            self.agent.stop(self.journal.note)
        self.agent = None
        self.active_revision = None
        self.restart_at = None

    def status(self) -> dict:
        """The recovery page's view, read from the server's threads."""
        agent = self.agent
        error = None
        try:
            revision, changes = self.repo.head(), self.repo.agent_changes()
        except GitError as exc:
            revision, changes, error = None, [], f"Veyra couldn't read its current version: {exc}"
        return {"running": agent is not None and agent.running(),
                "ready": agent is not None and agent.ready(),
                "busy": self.switching or self.recovery.busy,
                "error": error or self.journal.error,
                "revision": revision,
                "active_revision": self.active_revision if agent is not None else None,
                "last_working": self.recovery.last_working,
                "changes": changes,
                "diagnostics": self.journal.recent(DIAGNOSTICS_SHOWN)}

    def _recover(self, job: dict) -> None:
        self.stop_agent()
        try:
            self.recovery.execute(job)
        except (RecoveryError, OSError) as exc:
            self.journal.fail(f"Recovery couldn't finish: {exc}")
            # Leave the agent stopped until the owner changes something.
            try:
                self.rejected = self._candidate(self.repo.head())
            except GitError:
                self.rejected = None
        else:
            self.rejected = None

    def _follow_head(self) -> None:
        try:
            revision = self.repo.head()
            if self.agent is not None and not self.agent.running():
                self._handle_exit(revision)
            if self.agent is None or revision != self.active_revision:
                self._activate(revision)
        except GitError as exc:
            message = f"Veyra couldn't read its current version: {exc}"
            if message != self._unreadable:
                self.journal.fail(message)
            self._unreadable = message
            return
        self._unreadable = None
        agent = self.agent
        if agent is None or not agent.running():
            return
        uptime = time.monotonic() - self.started_at
        if agent.said_ready.is_set() and not self.announced:
            self.announced = True
            self.journal.note(f"The agent at {self.active_revision[:12]} says it is ready.")
        if not self.announced and not self.quiet_noted and uptime >= QUIET_AFTER_SECONDS:
            self.quiet_noted = True
            self.journal.note(f"The agent at {self.active_revision[:12]} has run for {QUIET_AFTER_SECONDS:g} seconds "
                              f"without sending READY=1 to {NOTIFY_SOCKET}; it isn't recorded as working until it does.")
        if not self.proven and self.announced and uptime >= WORKING_AFTER_SECONDS:
            self.proven = True
            try:
                self.recovery.mark_working(self.active_revision)
            except OSError as exc:
                self.journal.fail(f"Couldn't record {self.active_revision[:12]} as the last working version: {exc}")

    def _handle_exit(self, revision: str) -> None:
        agent, self.agent = self.agent, None
        agent.stop(self.journal.note)  # Clear anything left in its process group.
        short = self.active_revision[:12]
        if revision == self.active_revision and not self.repo.agent_changes():
            self.journal.fail(f"The agent at {short} exited with code {agent.returncode}; "
                              f"restarting in {RESTART_DELAY_SECONDS:g} second.")
            self.restart_at = time.monotonic() + RESTART_DELAY_SECONDS
        else:
            self.journal.fail(f"The agent at {short} exited with code {agent.returncode}, but its committed "
                              "files are no longer checked out; select a working version and retry.")
            self.active_revision = None

    def _candidate(self, revision: str) -> tuple:
        changes = tuple((change["status"], change["path"]) for change in self.repo.agent_changes())
        return revision, changes

    def _activate(self, revision: str) -> None:
        """Start `revision`, replacing the running agent if it validates."""
        if self.restart_at is not None and time.monotonic() < self.restart_at:
            return
        candidate = self._candidate(revision)
        if candidate == self.rejected:
            return  # Retry only once the commit or the agent changes differ.
        restarting = self.agent is None and revision == self.active_revision
        self.switching = True
        try:
            try:
                agent_dir = validate_candidate(self.repo, revision)
            except SupervisorError as exc:
                self.journal.fail(f"Veyra couldn't start its next version: {exc}.")
                self.rejected = candidate
                return
            if self.agent is not None:
                self.journal.note(f"Activating commit {revision[:12]}.")
                self.stop_agent()
            self.restart_at = None
            self.journal.note(f"Starting the agent at {revision[:12]}.")
            try:
                self.agent = AgentProcess(agent_dir, self.journal.note, self.agent_env)
            except OSError as exc:
                self.journal.fail(f"Veyra couldn't launch its agent: {exc}")
                self.active_revision = None
                self.rejected = candidate
                return
            self.active_revision = revision
            self.started_at = time.monotonic()
            self.proven = False
            self.announced = False
            self.quiet_noted = False
            self.rejected = None
            if not restarting:
                self.journal.clear_error()
        finally:
            self.switching = False
