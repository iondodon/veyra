"""Stopping a request the owner no longer wants to wait for.

The worker runs each chat message inside ``scope(job)``, where ``job`` is a ``Cancellation``.
Anything that can block for a long time registers how to end itself with the current scope:
a model request shuts down its network socket, Claude Code and shell commands are killed with
their process group. ``job.cancel()`` (from the web server's thread) runs those aborts at once,
and the interrupted call raises ``Cancelled``. A request that was interrupted leaves the model's
conversation as it was before.

Outside a scope (startup, background sign-ins, tests) nothing can be cancelled.
"""

from contextlib import contextmanager
import os
import signal
import socket
import threading


class Cancelled(Exception):
    """The owner stopped the request."""


class Cancellation:
    def __init__(self):
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._aborts = {}

    @property
    def cancelled(self):
        return self._stopped.is_set()

    def cancel(self):
        """Stop the request: end whatever it is waiting for. Safe to call from any thread, twice."""
        with self._lock:
            if self._stopped.is_set():
                return
            self._stopped.set()
            aborts = list(self._aborts.values())
        for abort in aborts:
            try:
                abort()
            except Exception:  # One failed abort must not keep the others from running.
                pass

    def check(self):
        if self.cancelled:
            raise Cancelled()

    def wait(self, seconds):
        """Sleep, unless the request is stopped first; then raise Cancelled."""
        self._stopped.wait(seconds)
        self.check()

    def watch(self, abort):
        """Call ``abort`` if the request is stopped, for the rest of the request.

        Only for aborts that are harmless after the work is done, such as shutting down a socket.
        """
        with self._lock:
            if not self._stopped.is_set():
                self._aborts[object()] = abort
                return
        abort()

    @contextmanager
    def abortable(self, abort):
        """Run the block with ``abort`` registered. Once stopped, any outcome becomes Cancelled."""
        key = object()
        with self._lock:
            if self._stopped.is_set():
                raise Cancelled()
            self._aborts[key] = abort
        try:
            yield
        except Exception:
            if self.cancelled:
                raise Cancelled() from None
            raise
        finally:
            with self._lock:
                self._aborts.pop(key, None)
        self.check()


class _Never(Cancellation):
    """What work outside a request sees: it can't be stopped, so nothing is registered."""

    def cancel(self):
        pass

    def watch(self, abort):
        pass

    @contextmanager
    def abortable(self, abort):
        yield


_NEVER = _Never()
_local = threading.local()


def current():
    """The request this thread is working on."""
    return getattr(_local, "job", _NEVER)


@contextmanager
def scope(job):
    previous = current()
    _local.job = job
    try:
        yield job
    finally:
        _local.job = previous


def kill_group(process):
    """Abort for a process started with ``start_new_session=True``: kill it and its children."""
    def abort():
        if process.returncode is None:  # Not reaped yet, so its process group is still its own.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    return abort


def shut_down(sock):
    """Abort for a connected socket: any read or write blocked on it ends at once."""
    def abort():
        try:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)  # The plain socket, beneath any TLS layer.
        except OSError:
            pass
    return abort
