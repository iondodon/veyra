"""What the supervisor and the agent report, for the recovery page and supervisor.log."""

from collections import deque
import os
from pathlib import Path
import threading
import time

KEPT_LINES = 120


class Journal:
    """Recent diagnostics in memory, every line appended to a private log file."""

    def __init__(self, path):
        self.path = Path(path)
        self.error = None
        self._lines = deque(maxlen=KEPT_LINES)
        self._lock = threading.Lock()

    def note(self, text: str) -> None:
        self._record(str(text))

    def fail(self, text: str) -> None:
        """Record an error; it stays on the recovery page until cleared."""
        text = str(text)
        self._record(text)
        self.error = text

    def clear_error(self) -> None:
        self.error = None

    def recent(self, count: int) -> list[str]:
        with self._lock:
            return list(self._lines)[-count:]

    def _record(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with self._lock:
            self._lines.append(text)
            try:
                descriptor = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            except OSError:
                return  # The page still shows the line; a full disk must not stop the agent.
            try:
                os.fchmod(descriptor, 0o600)
                os.write(descriptor, f"{stamp} {text}\n".encode("utf-8", "backslashreplace"))
            except OSError:
                pass
            finally:
                os.close(descriptor)
