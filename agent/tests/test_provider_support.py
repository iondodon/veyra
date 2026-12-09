"""Fakes shared by the provider tests: a scripted network and a private vault.

Nothing here reaches the network: ``Network`` replaces ``providers.http.send``.
"""

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch
from urllib.parse import parse_qs

AGENT = Path(__file__).resolve().parents[1]
if str(AGENT) not in sys.path:
    sys.path.insert(0, str(AGENT))

from providers import Context, http  # noqa: E402
from vault import Vault  # noqa: E402


def gone(pid):
    """The process has exited (a zombie waiting for its new parent counts). Asks ``ps``, which
    Linux and macOS both have."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return not state or state.startswith(("Z", "X"))


class FakeResponse(io.BytesIO):
    """What urllib's opener returns: a readable body with a status and headers."""

    def __init__(self, status=200, body=None, headers=None):
        if body is None:
            data = b""
        elif isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = json.dumps(body).encode()
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


class Seen:
    """A request the fake network received."""

    def __init__(self, request, timeout):
        self.method = request.get_method()
        self.url = request.full_url
        self.headers = {name.lower(): value for name, value in request.header_items()}
        self.body = request.data or b""
        self.timeout = timeout

    def json(self):
        return json.loads(self.body)

    def form(self):
        return {key: values[0] for key, values in parse_qs(self.body.decode()).items()}


class Network:
    """Answers requests by "METHOD url" route, else in order, and records them all.

    An answer is (status, body[, headers]), an exception to raise, or a function of the Seen
    request that returns one of those.
    """

    def __init__(self, *answers, routes=None):
        self.answers = list(answers)
        self.routes = dict(routes or {})
        self.seen = []
        self.slept = []
        self.lock = threading.Lock()

    def __call__(self, request, timeout):
        seen = Seen(request, timeout)
        with self.lock:
            self.seen.append(seen)
            key = f"{seen.method} {seen.url.split('?')[0]}"
            if key in self.routes:
                answer = self.routes[key]
            elif self.answers:
                answer = self.answers.pop(0)
            else:
                raise AssertionError(f"Unexpected request: {key}")
        if callable(answer) and not isinstance(answer, BaseException):
            answer = answer(seen)
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse(*answer)

    def install(self, test):
        """Answer the providers' requests for the rest of the test; retry waits are recorded, not slept."""
        for patcher in (patch.object(http, "send", self), patch.object(http, "sleep", self.slept.append)):
            patcher.start()
            test.addCleanup(patcher.stop)
        return self

    def requests(self, method, url):
        return [seen for seen in self.seen if seen.method == method and seen.url.split("?")[0] == url]


def sse(*events):
    """A server-sent event stream body."""
    return "".join(f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n"
                   for event in events).encode()


def temp_dir(test):
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    return Path(directory.name)


def temp_vault(test, env=None):
    return Vault(temp_dir(test) / "secrets", env=env or {})


def context(vault, env=None, claude_dir=None):
    return Context(env=env or {}, vault=vault, claude_dir=claude_dir or vault.directory / "claude")
