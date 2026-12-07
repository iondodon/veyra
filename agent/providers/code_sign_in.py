"""Sign-in that works from any device: the client shows a link, and its last page shows a code.

Claude Code and the Antigravity CLI sign in the same way. Their login command prints a link and
then reads, from its input, the code that the link's last page displays. ``CodeSignIn`` runs such
a command, passes on only the link the client says belongs to that page, and writes back the code
the owner pastes into Veyra. The client itself exchanges the code and keeps the login: Veyra
never sees a token. Only the process that printed the link can use its code (PKCE).
"""

import hmac
import os
import queue
import re
import selectors
import signal
import subprocess
import threading
import time

from . import ProviderError

LINK = re.compile(r"https://[^\s\x00-\x20\x7f]+(?=[\s\x00-\x20\x7f])")
POLL_SECONDS = 0.25
MAX_OUTPUT = 32768


def stop(process):
    """End a process started in its own session, and the rest of its process group, within a second."""
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)  # Whatever ignored SIGTERM or was left behind.
    except (ProcessLookupError, PermissionError):
        pass
    process.wait()


class CodeSignIn:
    """One client's sign-in, waiting for a pasted code. Safe to use from several threads.

    ``service`` names it in messages ("Claude"); ``help`` follows each failure;
    ``read_code(text)`` turns what the owner pasted into ``(line to write, state)``, with state
    None when the paste doesn't carry one, or returns None for anything that isn't a code.
    """

    def __init__(self, service, help, read_code, not_a_code):
        self.service, self.help = service, help
        self.read_code, self.not_a_code = read_code, not_a_code
        self._lock = threading.Lock()
        self._process = None
        self._stopped = threading.Event()   # set by cancel()
        self._awaiting = None               # (queue, state) while a link is shown

    def enter(self, text):
        """Pass a pasted code to the waiting sign-in. Raises ProviderError with what's wrong.

        A link that carries a state lets Veyra refuse a code from another sign-in at once; the
        client itself may not check.
        """
        read = self.read_code(text)
        if read is None:
            raise ProviderError(self.not_a_code)
        line, state = read
        with self._lock:
            awaiting = self._awaiting
        if awaiting is None:
            raise ProviderError(f"No {self.service} sign-in is waiting for a code. "
                                f"Choose Continue with {self.service} to start one.")
        codes, expected = awaiting
        if expected and state is not None and not hmac.compare_digest(state, expected):
            raise ProviderError(f"That code belongs to a different {self.service} sign-in. Open the newest "
                                f"Continue with {self.service} link and paste the code its page shows.")
        codes.put(line)

    def cancel(self):
        """End a running sign-in within a second."""
        with self._lock:
            self._stopped.set()
            process = self._process
        if process is not None:
            stop(process)

    def run(self, command, *, env, cwd, on_url, cancelled, timeout, link_state,
            prompt=None, no_link_seconds=None, no_link=None, close_input=False):
        """Run ``command`` until it exits and return its exit status, or None if it showed no link.

        ``link_state(url)`` says which printed link to show: the state its code will carry ("" if
        the link doesn't say), or None for any other link. ``on_url`` receives that link. When the
        client prints ``prompt`` but no usable link within ``no_link_seconds``, the sign-in stops
        with ``no_link``. ``close_input`` ends the client's input after the code. Setting
        ``cancelled`` (or ``cancel()``) ends the sign-in and its processes.
        """
        self._stopped.clear()
        codes = queue.Queue()

        def check():
            if cancelled.is_set() or self._stopped.is_set():
                raise ProviderError(f"{self.service} sign-in cancelled.")

        process = None
        try:
            with self._lock:
                check()
                process = subprocess.Popen(command, env=env, cwd=cwd, stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           umask=0o077, start_new_session=True)
                self._process = process
            deadline = time.monotonic() + timeout
            output, link, prompted_at, sent, reading = "", None, None, False, True
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while reading or process.poll() is None:
                    check()
                    now = time.monotonic()
                    if now >= deadline:
                        raise ProviderError(f"{self.service} sign-in timed out. " + self.help)
                    if link is None and prompted_at is not None and now - prompted_at >= no_link_seconds:
                        raise ProviderError(no_link + self.help)
                    if link is not None and not sent and not codes.empty():
                        process.stdin.write(codes.get().encode() + b"\n")
                        process.stdin.flush()
                        if close_input:
                            process.stdin.close()
                        sent = True
                        with self._lock:
                            self._awaiting = None
                    if not reading:
                        try:
                            process.wait(timeout=POLL_SECONDS)
                        except subprocess.TimeoutExpired:
                            pass
                        continue
                    if not selector.select(timeout=POLL_SECONDS):
                        continue
                    chunk = os.read(process.stdout.fileno(), 4096)
                    if not chunk:
                        reading = False
                        continue
                    output = (output + chunk.decode("utf-8", "replace"))[-MAX_OUTPUT:]
                    if prompt and prompted_at is None and prompt in output:
                        prompted_at = now
                    # Only that link leaves the client's output, never anything else it prints.
                    for match in LINK.finditer(output) if link is None else ():
                        state = link_state(match[0])
                        if state is not None:
                            link = match[0]
                            with self._lock:
                                self._awaiting = (codes, state)
                            check()
                            on_url(link)
                            break
            check()
            return process.returncode if link is not None else None
        except (OSError, ValueError, subprocess.SubprocessError):
            raise ProviderError(f"{self.service} sign-in couldn't finish. " + self.help) from None
        finally:
            with self._lock:
                self._awaiting = None
                if self._process is process:
                    self._process = None
            if process is not None:
                stop(process)
                for pipe in (process.stdin, process.stdout):
                    try:
                        pipe.close()
                    except OSError:
                        pass
