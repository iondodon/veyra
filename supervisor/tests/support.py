"""Temporary repositories, ports and waiting, shared by the supervisor tests.

Git runs with no global or system configuration, so the owner's settings
(signing, hooks, default branch) cannot change what the tests see.
"""

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

SUPERVISOR = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(SUPERVISOR))

os.environ.update({
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Veyra Test",
    "GIT_AUTHOR_EMAIL": "test@veyra.test",
    "GIT_COMMITTER_NAME": "Veyra Test",
    "GIT_COMMITTER_EMAIL": "test@veyra.test",
})

LONG_RUNNING_START = "#!/bin/sh\nexec sleep 120\n"


def git(root, *args) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True,
                          capture_output=True).stdout.decode().strip()


def write(root, path, text, mode=None) -> Path:
    file = Path(root) / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    if mode is not None:
        file.chmod(mode)
    return file


def make_repository(test, start=LONG_RUNNING_START, *, with_supervisor=False,
                    ignore="/state/\n/workspace/\n__pycache__/\n") -> Path:
    """A committed repository with an executable agent/START, removed after `test`."""
    directory = tempfile.TemporaryDirectory()
    test.addCleanup(directory.cleanup)
    root = Path(directory.name)
    git(root, "init", "-qb", "main")
    write(root, ".gitignore", ignore)
    write(root, "agent/START", start, mode=0o755)
    if with_supervisor:
        shutil.copytree(SUPERVISOR, root / "supervisor",
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
    git(root, "add", ".")
    git(root, "commit", "-qm", "working")
    (root / "state" / "supervisor").mkdir(parents=True)
    return root


def commit_all(root, message) -> str:
    git(root, "add", "-A", ".")
    git(root, "commit", "-qm", message)
    return git(root, "rev-parse", "HEAD")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_until(predicate, timeout=5.0, interval=0.05):
    """Return the first truthy result of `predicate`, or None after `timeout`."""
    deadline = time.monotonic() + timeout
    while True:
        result = predicate()
        if result or time.monotonic() >= deadline:
            return result
        time.sleep(interval)


def process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class FakeAgent:
    """An agent stand-in on a Unix socket: answers every request with what it received."""

    def __init__(self, path, set_cookie=None, refuse_early=False):
        import http.server
        import json
        import socketserver
        import threading

        received = self.received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def answer(self):
                length = int(self.headers.get("Content-Length", "0"))
                if refuse_early and self.command == "POST":
                    received.append({"method": self.command, "path": self.path, "refused": True})
                    self.send_response(413)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self.close_connection = True
                    return
                data = self.rfile.read(length)
                request = {"method": self.command, "path": self.path, "headers": dict(self.headers.items()),
                           "length": len(data), "body": data.decode("latin-1") if length < 10000 else None}
                received.append(request)
                body = json.dumps(request).encode()
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Agent", "yes")
                if set_cookie:
                    self.send_header("Set-Cookie", set_cookie)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_POST = do_HEAD = answer

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self.server = Server(str(path), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
