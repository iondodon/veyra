#!/usr/bin/env python3
"""Veyra's agent: its own web app and sign-in, and the conversation behind them.

It serves on VEYRA_WEB_PORT (8397 unless set). Once it serves, it says READY=1 on NOTIFY_SOCKET,
the way any service tells systemd, and SIGTERM stops it. One worker thread handles chat messages in
order, whichever chat they belong to. The web server only records messages, queues them, reads the
chats and status, and can stop the message being handled.

Pages wait for news instead of asking again and again: every change (an entry, a piece of the reply
being written, a status change) moves ``version`` on, and ``events(..., wait=True)`` returns as soon
as it differs from the one the page last saw.
"""

import json
import os
from pathlib import Path
import queue
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import cancellation
from cancellation import Cancellation
from conversation import Conversation, NAMES
from intents import approval_answer, parse_intent
from pictures import Pictures, encoded
import providers
from providers import ProviderError, streaming
from release_notes import load_notes
from store import PAGE_SIZE, Store
from vault import API_KEY_NAMES, Vault, VaultError

AGENT = Path(__file__).resolve().parent
ROOT = AGENT.parent
PROMPT = AGENT / "initial_prompt.md"
DEFAULT_WEB_PORT = 8397
WAIT_SECONDS = 20        # the longest a page's request waits for news
ACTIVE_CHAT = "active_chat"   # setting: the chat used last, where Veyra's own news goes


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


TITLE_LENGTH = 80


def shorten(text, length):
    """``text`` on one line, cut at a word to at most ``length`` characters."""
    line = " ".join(text.split())
    if len(line) <= length:
        return line
    cut = line[:length - 1].rsplit(" ", 1)[0] if " " in line[:length - 1] else line[:length - 1]
    return cut.rstrip(" ,.;:") + "…"


def title_for(text):
    """A chat's title from its first question; empty for messages that only steer Veyra (choosing a
    service, signing in, answering a command request), so the next real question names the chat."""
    if text.startswith("/") or parse_intent(text)[0] is not None:
        return ""
    return shorten(text, TITLE_LENGTH)


class App:
    def __init__(self, root=ROOT, env=None, **conversation_options):
        root = Path(root)
        state = root / "state"
        env = os.environ if env is None else env
        self.store = Store(state / "veyra.db")
        self.pictures = Pictures(state / "chat-images")
        self.vault = Vault(state / "secrets", env=env)
        self.commit = running_commit(root)
        self.notes = load_notes(root / "agent/release_notes.json")
        # Every start is a new session: open pages reload into it. Chats carry on.
        self.session_id = secrets.token_hex(12)
        chat = self.store.setting(ACTIVE_CHAT)
        self.active_chat = chat if isinstance(chat, int) and self.store.chat(chat) else None
        self.version = 0       # moves on with every change a page should see
        self.news = threading.Condition()
        self.draft = None      # the reply being written: {"chat", "text"}
        self.working_chat = None  # the chat of the message being handled
        self.ready = False
        self.busy = False
        self.job = None        # the Cancellation of the message being handled, while busy
        self.started = 0.0     # when that message was accepted (time.monotonic())
        self.lock = threading.Lock()
        self.inbox = queue.Queue()
        context = providers.Context(env=env, vault=self.vault, claude_dir=state / "secrets/claude",
                                    gemini_dir=state / "secrets/gemini", tools_dir=state / "tools")
        self.conversation = Conversation(post=self.post, settings=self.store, context=context,
                                         instructions=load_instructions(self.commit), root=root,
                                         notify=self.touch, **conversation_options)

    def touch(self):
        """Something a page shows changed: wake the pages waiting for news."""
        with self.news:
            self.version += 1
            self.news.notify_all()

    def use_chat(self, chat):
        """Make ``chat`` the active one: Veyra's own news goes there."""
        if chat != self.active_chat:
            self.active_chat = chat
            self.store.set_setting(ACTIVE_CHAT, chat)

    def post(self, text, *, role="assistant", kind="message", chat=None, **fields):
        """Add an entry to a chat (the active one unless named; a new one if there is none) and
        return its id. API keys never reach it, in the text or any other field. An entry from
        Veyra ends the reply being written."""
        def hide(value):
            if isinstance(value, str):
                return self.vault.redact(value)
            if isinstance(value, list):
                return [hide(item) for item in value]
            if isinstance(value, dict):
                return {name: hide(item) for name, item in value.items()}
            return value
        if chat is None:
            if self.active_chat is None:
                self.use_chat(self.store.create_chat())
            chat = self.active_chat
        entry = self.store.append(chat, {"role": role, "kind": kind, "text": hide(str(text)),
                                         **{name: hide(value) for name, value in fields.items()},
                                         "at": round(time.time(), 3)})
        if role != "user" and self.draft and self.draft["chat"] == chat:
            self.draft = None
        self.touch()
        return entry

    def write(self, text):
        """A piece of the reply the model is writing, shown until the reply is posted."""
        chat = self.working_chat
        if chat is None:
            return
        if self.draft is None or self.draft["chat"] != chat:
            self.draft = {"chat": chat, "text": ""}
        self.draft["text"] += self.vault.redact(text)
        self.touch()

    # The worker --------------------------------------------------------------------------

    def run(self):
        try:
            self.conversation.start(self.active_chat)
        except Exception as error:  # Still open the chat, so the owner can see what happened.
            self.post(f"Veyra couldn't finish starting: {error}", role="system", kind="error")
        if self.notes and self.active_chat is not None:
            # The new version shows up in the chat used last, usually the one that asked for it.
            self.post(self.notes["instructions"], kind="update", title=self.notes["summary"],
                      links=self.notes["links"], commit=self.commit)
        self.ready = True
        self.touch()
        while (item := self.inbox.get()) is not None:
            job, message = item
            try:
                with cancellation.scope(job), streaming(self.write):
                    self.conversation.handle(*message)
            except Exception as error:
                self.post(f"Veyra couldn't complete that request: {error}", role="system", kind="error",
                          chat=self.working_chat)
            finally:
                with self.lock:
                    self.busy, self.job, self.working_chat, self.draft = False, None, None, None
                self.touch()

    def stop(self):
        with self.lock:
            job = self.job
        if job:
            job.cancel()
        self.inbox.put(None)
        self.touch()

    # What the web server asks ------------------------------------------------------------

    def status(self):
        service = dict(self.conversation.status)
        service["sign_in_step"] = self.conversation.sign_in_step()
        approval_id = service.pop("approval_id")
        approval_chat = service.pop("approval_chat")
        job = self.job
        working = int(time.monotonic() - self.started) if job else None
        draft = self.draft
        return {"ready": self.ready, "busy": self.busy, "working_seconds": working,
                "working_chat": self.working_chat, "stopping": bool(job and job.cancelled),
                "approval_id": approval_id, "approval_chat": approval_chat, "service": service,
                "draft": dict(draft) if draft else None, "active_chat": self.active_chat,
                "version": self.version,
                "session_id": self.session_id, "ui_version": self.session_id, "commit": self.commit}

    def events(self, after, chat=None, wait=False, seen=None):
        """A chat's entries after ``after`` (the active chat unless named; none for chat 0), with the status.
        ``wait`` first waits up to WAIT_SECONDS for news after ``seen``, the version the page has."""
        if wait and seen is not None:
            with self.news:
                self.news.wait_for(lambda: self.version != seen, timeout=WAIT_SECONDS)
        chat = self.active_chat if chat is None else chat
        if chat == 0:  # A new chat that has no entries yet: only the status.
            return 200, {"events": [], "cursor": after, "has_more": False, "chat": None, "editable": [],
                         "status": self.status()}
        found = self.store.chat(chat) if chat is not None else None
        if chat is not None and found is None:
            return 404, {"error": "That chat no longer exists."}
        status = self.status()
        events = self.store.events_after(chat, after) if found else []
        return 200, {"events": events, "cursor": events[-1]["id"] if events else after,
                     "has_more": len(events) == PAGE_SIZE, "chat": found,
                     "editable": self.editable(chat) if found else [], "status": status}

    def editable(self, chat):
        """The ids of a chat's questions that can be edited, or asked again for a new reply."""
        memory = self.store.memory(chat)
        marks = memory.get("marks") if isinstance(memory, dict) else None
        return sorted(int(entry) for entry in marks) if isinstance(marks, dict) else []

    def chats(self):
        return 200, {"chats": [{**chat, "title": chat["title"] or "New chat"} for chat in self.store.chats()],
                     "active_chat": self.active_chat, "working_chat": self.working_chat}

    def chat_id(self, payload, name="chat"):
        """The chat a request names: (id, None), or (None, (status, answer)) when it can't be used."""
        chat = payload.get(name) if isinstance(payload, dict) else None
        if type(chat) is not int or self.store.chat(chat) is None:
            return None, (404, {"error": "That chat no longer exists."})
        return chat, None

    def rename_chat(self, payload):
        chat, problem = self.chat_id(payload)
        if problem:
            return problem
        title = payload.get("title")
        if not isinstance(title, str) or not " ".join(title.split()):
            return 400, {"error": "Enter a name for the chat."}
        self.store.rename_chat(chat, shorten(title, 200))
        self.touch()
        return 200, {"ok": True}

    def delete_chat(self, payload):
        chat, problem = self.chat_id(payload)
        if problem:
            return problem
        with self.lock:
            if self.busy and self.working_chat == chat:
                return 409, {"error": "Veyra is working in this chat. Stop it first, then delete the chat."}
            if self.conversation.status["approval_chat"] == chat:
                return 409, {"error": "A command request waits in this chat. Answer it first, then delete the chat."}
            pictures = self.store.pictures(chat)
            self.store.delete_chat(chat)
            for picture in pictures:
                if not self.store.names_picture(picture):
                    self.pictures.remove(picture)
            if self.active_chat == chat:
                self.active_chat = None
                self.store.delete_setting(ACTIVE_CHAT)
        self.touch()
        return 200, {"ok": True}

    def title(self, chat):
        found = self.store.chat(chat)
        return f"“{found['title']}”" if found and found["title"] else "another chat"

    def submit(self, payload):
        if not isinstance(payload, dict):
            return 400, {"error": "Send a chat message."}
        text = payload.get("text", "")
        try:
            images = self.pictures.read(payload["images"]) if payload.get("images") is not None else []
        except ValueError as error:
            return 400, {"error": str(error)}
        if not isinstance(text, str) or not (text.strip() or images):
            return 400, {"error": "Enter a message."}
        text = text.strip()
        if self.vault.contains_secret(text):
            return 400, {"error": "Use the private API key form to save keys securely.", "open_api_keys": True}
        approval_id = payload.get("approval_id") if isinstance(payload.get("approval_id"), str) else None
        # No "chat": the active chat. "chat": null starts a new one.
        new = "chat" in payload and payload["chat"] is None
        chat = None
        if "chat" in payload and not new:
            chat, problem = self.chat_id(payload)
            if problem:
                return problem
        replace = payload.get("replace")
        if replace is not None and (type(replace) is not int or chat is None):
            return 400, {"error": "Choose the message to replace."}
        with self.lock:
            if not self.ready:
                return 503, {"error": "Veyra is starting. Please wait a moment."}
            if not new and chat is None:
                chat = self.active_chat
            status = self.conversation.status
            if self.busy:
                if self.working_chat == chat:
                    return 409, {"error": "Veyra is still working on your last message."}
                return 409, {"error": f"Veyra is working in {self.title(self.working_chat)}. "
                                      "Wait for it to finish, or stop it."}
            if approval_answer(text) and (not approval_id or approval_id != status["approval_id"]
                                          or status["approval_chat"] not in (None, chat)):
                return 409, {"error": "That command request is no longer active."}
            if status["approval_id"] and status["approval_chat"] not in (None, chat) and not new:
                return 409, {"error": f"A command request waits in {self.title(status['approval_chat'])}. "
                                      "Answer it first."}
            if status["approval_id"] and status["approval_chat"] is not None and new:
                return 409, {"error": f"A command request waits in {self.title(status['approval_chat'])}. "
                                      "Answer it first."}
            if replace is not None:
                question = self.store.event(chat, replace)
                if not question or question.get("role") != "user" or replace not in self.editable(chat):
                    return 409, {"error": "That message can't be changed any more."}
                if not images:  # An edit or a new reply keeps the question's images.
                    images = [found for image in question.get("images") or []
                              if isinstance(image, dict) and (found := self.pictures.load(image.get("id")))]
            if images and not (self.conversation.status.get("images") or not self.conversation.status["connected"]):
                return 409, {"error": "This service can't read images. Send the message without them, or "
                                      "choose ChatGPT, or the OpenAI, Anthropic or Gemini API."}
            kept = [{"id": self.pictures.save(kind, raw), "type": kind} for kind, raw in images]
            if new or chat is None:
                chat = self.store.create_chat(title_for(text))
            elif not (self.store.chat(chat) or {}).get("title") and title_for(text):
                self.store.rename_chat(chat, title_for(text))
            self.use_chat(chat)
            if replace is not None:
                self.store.hide_from(chat, replace)
                self.post("", role="system", kind="rewind", chat=chat, start=replace)
            self.busy, self.job, self.started = True, Cancellation(), time.monotonic()
            self.working_chat, self.draft = chat, None
            entry = self.post(text, role="user", chat=chat, **({"images": kept} if kept else {}))
            self.inbox.put((self.job, (text, approval_id, chat, entry, replace,
                                       [encoded(kind, raw) for kind, raw in images])))
        return 202, {"ok": True, "chat": chat}

    def cancel(self, payload):
        """Stop the message being handled: whatever it is waiting for ends at once."""
        with self.lock:
            job = self.job
        if job is None:
            return 409, {"error": "Veyra isn't working on a request."}
        job.cancel()
        self.touch()
        return 202, {"ok": True}

    def sign_in_code(self, payload):
        """A code a sign-in page showed, or the address of ChatGPT's last sign-in page, pasted from
        any device. It finishes that sign-in and never enters the chat log."""
        code = payload.get("code") if isinstance(payload, dict) else None
        if not isinstance(code, str) or not code.strip() or len(code) > 4096:
            return 400, {"error": "Paste the code or address the sign-in asked for."}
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

    def set_auto_approve(self, payload):
        """Settings → Auto-approve: run each new command request without asking, until Veyra restarts.
        It changes at once, even while Veyra works: the next command request follows it."""
        if not isinstance(payload, dict) or type(payload.get("enabled")) is not bool:
            return 400, {"error": "Choose whether auto-approve is on or off."}
        if not self.ready:
            return 503, {"error": "Veyra is starting. Please wait a moment."}
        self.conversation.set_auto_approve(payload["enabled"])
        return 200, {"ok": True, "auto_approve": self.conversation.auto_approving}

    def picture(self, picture_id):
        """An image sent with a message, for the page: (status, bytes or answer, media type)."""
        found = self.pictures.load(picture_id)
        if found is None:
            return 404, {"error": "That image no longer exists."}, None
        kind, raw = found
        return 200, raw, kind

    def models(self):
        """The models the service in use offers, for the composer's picker."""
        try:
            return 200, self.conversation.models()
        except ProviderError as error:
            return 502, {"error": str(error)}

    def set_model(self, payload):
        """The composer's model picker: every chat uses the model from now on."""
        model = payload.get("model") if isinstance(payload, dict) else None
        if not isinstance(model, str) or not model.strip():
            return 400, {"error": "Choose a model."}
        with self.lock:
            if not self.ready:
                return 503, {"error": "Veyra is starting. Please wait a moment."}
            if self.busy:
                return 409, {"error": "Veyra is working. Change the model when it finishes."}
            try:
                problem = self.conversation.switch_model(model.strip())
            except ProviderError as error:
                return 400, {"error": str(error)}
            except (OSError, sqlite3.Error):
                return 500, {"error": "Couldn't save the model. Please try again."}
        if problem:
            return 409, {"error": problem}
        self.touch()
        return 200, {"ok": True, "model": self.conversation.status["model"]}

    def key_settings(self):
        saved = self.vault.saved_api_keys()
        return {"keys": [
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
        self.post(f"Your {name} API key is saved on the computer running Veyra and will be available after a reboot. "
                  f"You can now ask me to use the {name} API.")
        return 200, {"ok": True}


def self_test():
    """Check that this version can start, without opening ports or calling any service."""
    required = [ROOT / ".git", PROMPT, AGENT / "web/chat.html", AGENT / "web/sign-in.html", AGENT / "web/updates.js",
                AGENT / "START"]
    missing = [str(path) for path in required if not path.exists()]
    if missing:
        return fail({"missing": missing})
    import access, server  # noqa: F401, E401  Sign-in and the web server must import before this version goes live.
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


def web_port():
    value = os.environ.get("VEYRA_WEB_PORT", str(DEFAULT_WEB_PORT))
    if not value.isdigit() or not 0 < int(value) < 65536:
        raise SystemExit(f"VEYRA_WEB_PORT must be a port number, not {value!r}")
    return int(value)


def say_ready(address):
    """Send READY=1 to the notify socket, if there is one (systemd's notify protocol)."""
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]  # An abstract socket.
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.connect(address)
            notify.send(b"READY=1")
    except OSError as error:
        print(f"Couldn't say Veyra is ready on NOTIFY_SOCKET: {error}", file=sys.stderr, flush=True)


def main(argv):
    if "--self-test" in argv:
        return self_test()
    from access import Access
    from server import WebServer
    # Only this process says it is ready; nothing Veyra runs inherits the socket's name.
    ready = os.environ.pop("NOTIFY_SOCKET", "")
    port = web_port()
    app = App()
    access = Access(ROOT / "state/secrets/sign-in.json", note=lambda message: print(message, flush=True))
    try:
        web = WebServer(app, access, port)
    except OSError as error:
        print(f"Veyra couldn't listen on port {port}: {error}", file=sys.stderr, flush=True)
        return 1
    # SIGTERM stops this version: leave through `finally`, closing the port.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"Open Veyra at http://localhost:{web.port}", flush=True)
    say_ready(ready)
    try:
        app.run()
    finally:
        web.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
