#!/usr/bin/env python3
"""Veyra's agent: the web app on port 3000 and the conversation behind it.

One worker thread handles chat messages in order. The web server only records messages,
queues them, reads the chat log and status, and can stop the message being handled.
"""

import base64
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import cancellation
from cancellation import Cancellation
from conversation import Conversation, NAMES
from intents import approval_answer
import providers
from release_notes import load_notes
from store import PAGE_SIZE, Store
from vault import API_KEY_NAMES, Vault, VaultError

AGENT = Path(__file__).resolve().parent
ROOT = AGENT.parent
PROMPT = AGENT / "initial_prompt.md"
MAX_MESSAGE = 20000


def running_commit(root):
    """The checked-out commit, or None outside a Git checkout."""
    try:
        found = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "rev-parse", "--short=12", "HEAD"],
                               capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    commit = found.stdout.strip()
    return commit if found.returncode == 0 and re.fullmatch(r"[0-9a-f]{7,40}", commit) else None


def load_instructions(commit):
    return PROMPT.read_text(encoding="utf-8").replace("{{COMMIT_ID}}", commit or "unknown")


class App:
    def __init__(self, root=ROOT, env=None, **conversation_options):
        root = Path(root)
        state = root / "state"
        env = os.environ if env is None else env
        self.store = Store(state / "veyra.db")
        self.vault = Vault(state / "secrets", env=env)
        self.commit = running_commit(root)
        self.notes = load_notes(root / "agent/release_notes.json")
        # Every start is a new session: open pages reload, and earlier chat stays saved but hidden.
        self.session_id = secrets.token_hex(12)
        self.session_start = self.store.last_event_id()
        self.ready = False
        self.busy = False
        self.job = None        # the Cancellation of the message being handled, while busy
        self.started = 0.0     # when that message was accepted (time.monotonic())
        self.lock = threading.Lock()
        self.inbox = queue.Queue()
        self.accepted = set()  # Fingerprints of Authorization headers that matched the password.
        context = providers.Context(env=env, vault=self.vault, claude_dir=state / "secrets/claude",
                                    gemini_dir=state / "secrets/gemini", tools_dir=state / "tools")
        self.conversation = Conversation(post=self.post, settings=self.store, context=context,
                                         instructions=load_instructions(self.commit), root=root,
                                         **conversation_options)

    def post(self, text, *, role="assistant", kind="message", **fields):
        """Add an entry to the chat log. API keys never reach it, in the text or any other field."""
        def hide(value):
            if isinstance(value, str):
                return self.vault.redact(value)
            if isinstance(value, list):
                return [hide(item) for item in value]
            if isinstance(value, dict):
                return {name: hide(item) for name, item in value.items()}
            return value
        self.store.append({"role": role, "kind": kind, "text": hide(str(text)),
                           **{name: hide(value) for name, value in fields.items()}})

    # The worker --------------------------------------------------------------------------

    def run(self):
        try:
            self.conversation.start()
        except Exception as error:  # Still open the chat, so the owner can see what happened.
            self.post(f"Veyra couldn't finish starting: {error}", role="system", kind="error")
        if self.notes:
            self.post(self.notes["instructions"], kind="update", title=self.notes["summary"],
                      links=self.notes["links"], commit=self.commit)
        self.ready = True
        while (item := self.inbox.get()) is not None:
            job, message = item
            try:
                with cancellation.scope(job):
                    self.conversation.handle(*message)
            except Exception as error:
                self.post(f"Veyra couldn't complete that request: {error}", role="system", kind="error")
            finally:
                with self.lock:
                    self.busy, self.job = False, None

    def stop(self):
        with self.lock:
            job = self.job
        if job:
            job.cancel()
        self.inbox.put(None)

    # What the web server asks ------------------------------------------------------------

    def status(self, local):
        service = dict(self.conversation.status)
        service["sign_in_step"] = self.conversation.sign_in_step()
        approval_id = service.pop("approval_id")
        if not local and not service["code_shown_by"]:
            service["sign_in_url"] = None  # That sign-in's callback only works on Veyra's computer.
        job = self.job
        working = int(time.monotonic() - self.started) if job else None
        return {"ready": self.ready, "busy": self.busy, "working_seconds": working,
                "stopping": bool(job and job.cancelled),
                "approval_id": approval_id, "service": service,
                "session_id": self.session_id, "ui_version": self.session_id, "commit": self.commit,
                "password_is_default": self.vault.password_is_default(), "local_client": local}

    def events(self, after, local):
        start = max(after, self.session_start)
        events = self.store.events_after(start)
        return {"events": events, "cursor": events[-1]["id"] if events else start,
                "has_more": len(events) == PAGE_SIZE, "status": self.status(local)}

    def submit(self, payload):
        if not isinstance(payload, dict):
            return 400, {"error": "Send a chat message."}
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE:
            return 400, {"error": "Enter a message of 1–20,000 characters."}
        text = text.strip()
        if self.vault.contains_secret(text):
            return 400, {"error": "Use the private API key form to save keys securely.", "open_api_keys": True}
        approval_id = payload.get("approval_id") if isinstance(payload.get("approval_id"), str) else None
        with self.lock:
            if not self.ready:
                return 503, {"error": "Veyra is starting. Please wait a moment."}
            if self.busy:
                return 409, {"error": "Veyra is still working on your last message."}
            if approval_answer(text) and (not approval_id or approval_id != self.conversation.status["approval_id"]):
                return 409, {"error": "That command request is no longer active."}
            self.busy, self.job, self.started = True, Cancellation(), time.monotonic()
            self.post(text, role="user")
            self.inbox.put((self.job, (text, approval_id)))
        return 202, {"ok": True}

    def cancel(self, payload):
        """Stop the message being handled: whatever it is waiting for ends at once."""
        with self.lock:
            job = self.job
        if job is None:
            return 409, {"error": "Veyra isn't working on a request."}
        job.cancel()
        return 202, {"ok": True}

    def sign_in_code(self, payload):
        """A code a sign-in page showed, pasted from any device. It finishes that sign-in and never
        enters the chat log."""
        code = payload.get("code") if isinstance(payload, dict) else None
        if not isinstance(code, str) or not code.strip() or len(code) > 4096:
            return 400, {"error": "Paste the code the sign-in page showed."}
        try:
            self.conversation.enter_sign_in_code(code)
        except providers.ProviderError as error:
            return 409, {"error": str(error)}
        return 200, {"ok": True}

    def set_web_search(self, payload):
        """Settings → Web search: saves the setting /search on and /search off change, without a chat
        message. Like /search, it waits while Veyra works or a command request waits for an answer."""
        if not isinstance(payload, dict) or type(payload.get("enabled")) is not bool:
            return 400, {"error": "Choose whether web search is on or off."}
        with self.lock:
            if not self.ready:
                return 503, {"error": "Veyra is starting. Please wait a moment."}
            if self.busy:  # The reply in progress holds the conversation until it finishes.
                return 409, {"error": "Veyra is working. Change web search when it finishes."}
            try:
                problem = self.conversation.switch_search(payload["enabled"])
            except (OSError, sqlite3.Error):
                return 500, {"error": "Couldn't save web search. Please try again."}
        if problem:
            return 409, {"error": problem}
        return 200, {"ok": True, "web_search": self.conversation.web_search()}

    def key_settings(self, local):
        saved = self.vault.saved_api_keys()
        return {"can_save_keys": local, "keys": [
            {"provider": name, "key_name": variable, "saved": saved[name]}
            for name, variable in API_KEY_NAMES.items()]}

    def save_key(self, payload):
        if not isinstance(payload, dict):
            return 400, {"error": "Choose a service and enter its API key."}
        with self.lock:
            if self.busy or self.conversation.status["approval_id"]:
                return 409, {"error": "Finish the current request before updating API keys."}
            try:
                self.vault.save_api_key(payload.get("provider"), payload.get("key"))
            except VaultError as error:
                return 400, {"error": str(error)}
        name = NAMES[payload["provider"]]
        self.post(f"Your {name} API key is saved on this computer and will be available after a reboot. "
                  f"You can now ask me to use the {name} API.")
        return 200, {"ok": True}

    def change_password(self, payload):
        if not isinstance(payload, dict):
            return 400, {"error": "Enter your current and new passwords."}
        current, new = payload.get("current_password"), payload.get("new_password")
        if not isinstance(current, str) or len(current) > 256:
            return 400, {"error": "Enter your current password."}
        if not isinstance(new, str) or not 8 <= len(new) <= 256:
            return 400, {"error": "Choose a new password of 8–256 characters."}
        with self.lock:
            if not self.vault.check_password(current):
                return 403, {"error": "The current password is incorrect."}
            if new == current:
                return 400, {"error": "Choose a different password."}
            self.vault.set_password(new)
            self.accepted.clear()
        return 200, {"ok": True}

    def authorized(self, header):
        """Check HTTP Basic credentials: user veyra and the network password."""
        scheme, _, encoded = (header or "").partition(" ")
        if scheme.lower() != "basic" or len(encoded) > 1000:
            return False
        fingerprint = hashlib.sha256(encoded.encode()).hexdigest()
        if fingerprint in self.accepted:
            return True
        try:
            user, _, password = base64.b64decode(encoded, validate=True).decode().partition(":")
        except ValueError:
            return False
        if user != "veyra" or not self.vault.check_password(password):
            return False
        with self.lock:
            if len(self.accepted) > 32:
                self.accepted.clear()
            self.accepted.add(fingerprint)
        return True


def self_test():
    """Check that this version can start, without opening ports or calling any service."""
    required = [ROOT / ".git", PROMPT, AGENT / "web/chat.html", AGENT / "web/updates.js", AGENT / "START"]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        return fail({"missing": missing})
    import server  # noqa: F401  The web server must import before this version goes live.
    try:
        load_notes(AGENT / "release_notes.json")
    except (ValueError, OSError) as error:
        return fail({"error": f"release notes: {error}"})
    commit = running_commit(ROOT)
    instructions = load_instructions(commit)
    if "{{COMMIT_ID}}" in instructions or (commit and commit not in instructions):
        return fail({"error": "commit identity rendering failed"})
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory) / "veyra.db")
        store.set_setting("provider", "anthropic")
        Vault(Path(directory) / "secrets", env={})
        if store.setting("provider") != "anthropic" or any(providers.parse_choice(n) != n for n in providers.NAMES):
            return fail({"error": "settings round trip failed"})
    print(json.dumps({"ok": True, "commit": commit}))
    return 0


def fail(details):
    print(json.dumps({"ok": False, **details}))
    return 1


def main(argv):
    if "--self-test" in argv:
        return self_test()
    from server import WebServer
    app = App()
    web = WebServer(app, port=int(os.environ.get("VEYRA_WEB_PORT", "3000")))
    print(f"Open Veyra at http://localhost:{web.port}", flush=True)
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
