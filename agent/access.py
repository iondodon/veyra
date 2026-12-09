"""Who may use Veyra: one password, a signed cookie, and a soft lock.

This is Veyra's own sign-in, separate from the supervisor's recovery password. Every browser signs in
the same way, the computer running Veyra included, and then carries a signed session cookie for 30
days. There is no default password: the first person to open Veyra sets it and is signed in. That is
the owner's job right after starting Veyra, because until then anyone who can reach the address could
claim it.

Five wrong passwords in a row lock sign-in for five minutes; each later lock doubles, up to an hour.
Changing the password needs the current one and signs out every other browser. Everything lives in
``state/secrets/sign-in.json``, private to the owner (0600): deleting it forgets the password, so the
next visitor sets a new one.
"""

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import secrets
import threading
import time

COOKIE = "veyra_session"  # Browsers send cookies to every port of a host: recovery's is veyra_recovery.
SESSION_SECONDS = 30 * 24 * 3600
ITERATIONS = 600_000
SHORTEST, LONGEST = 8, 256
TRIES_BEFORE_LOCK = 5
FIRST_LOCK_SECONDS = 5 * 60
LONGEST_LOCK_SECONDS = 60 * 60
NO_PASSWORD = "Veyra has no password yet. Set one to start using it."


class AccessError(Exception):
    """A refused request: an HTTP status and a message for the person."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class Access:
    def __init__(self, path, *, clock=time.time, iterations=ITERATIONS, note=None):
        self.path = Path(path)
        self.clock = clock
        self.iterations = iterations
        self.note = note
        self.lock = threading.Lock()
        self.data = self._load()

    # What the pages ask -------------------------------------------------------------------

    def state(self) -> dict:
        locked_until = self.data.get("locked_until", 0)
        return {"password_set": self._record() is not None,
                "locked_until": locked_until if locked_until > self.clock() else None}

    def signed_in(self, cookie_header) -> bool:
        """Whether a request's Cookie header carries a valid, unexpired session."""
        key = self.data.get("key")
        token = _cookie_value(cookie_header or "", COOKIE)
        if not key or not token or self._record() is None:
            return False
        expires, _, signature = token.rpartition(".")
        stamp, _, nonce = expires.partition(".")
        if not (stamp.isdigit() and nonce and signature):
            return False
        expected = _sign(key, expires)
        return hmac.compare_digest(signature, expected) and int(stamp) > self.clock()

    # What the owner and other devices do --------------------------------------------------

    def sign_in(self, password) -> str:
        """Check the password; return a new session cookie value for the device."""
        with self.lock:
            if self._record() is None:
                raise AccessError(409, NO_PASSWORD)
            self._verify(password, "sign in")
            return self._session()

    def set_password(self, new, current=None) -> str:
        """Set the first password, or change it with the current one. Returns a session for the caller.

        Changing it signs out every other browser.
        """
        if not isinstance(new, str) or not SHORTEST <= len(new) <= LONGEST:
            raise AccessError(400, f"Choose a password of {SHORTEST}–{LONGEST} characters.")
        with self.lock:
            first = self._record() is None
            if not first:
                self._verify(current, "change the password")
                if self._matches(new):
                    raise AccessError(400, "Choose a different password.")
            salt = secrets.token_bytes(16)
            self.data.update(password={"salt": salt.hex(), "iterations": self.iterations,
                                       "hash": _hash(new, salt, self.iterations)},
                             key=secrets.token_hex(32), failures=0, locks=0, locked_until=0)
            self._save()
            self._note("Veyra's password was set; whoever set it is signed in." if first else
                       "Veyra's password was changed; every other browser was signed out.")
            return self._session()

    # Inside -------------------------------------------------------------------------------

    def _verify(self, password, purpose) -> None:
        now = self.clock()
        locked_until = self.data.get("locked_until", 0)
        if locked_until > now:
            raise AccessError(429, _locked_message(locked_until - now))
        if isinstance(password, str) and len(password) <= LONGEST and self._matches(password):
            if self.data.get("failures") or self.data.get("locks"):
                self.data.update(failures=0, locks=0, locked_until=0)
                self._save()
            return
        failures = self.data.get("failures", 0) + 1
        if failures < TRIES_BEFORE_LOCK:
            self.data["failures"] = failures
            self._save()
            left = TRIES_BEFORE_LOCK - failures
            minutes = self._next_lock_seconds() // 60
            raise AccessError(403, f"That password isn't right. After {left} more wrong "
                                   f"{'try' if left == 1 else 'tries'}, sign-in locks for {minutes} minutes.")
        seconds = self._next_lock_seconds()
        self.data.update(failures=0, locks=self.data.get("locks", 0) + 1, locked_until=now + seconds)
        self._save()
        self._note(f"Sign-in locked for {seconds // 60} minutes after {TRIES_BEFORE_LOCK} wrong passwords "
                   f"(trying to {purpose}).")
        raise AccessError(429, _locked_message(seconds))

    def _next_lock_seconds(self) -> int:
        return min(FIRST_LOCK_SECONDS * 2 ** self.data.get("locks", 0), LONGEST_LOCK_SECONDS)

    def _record(self):
        record = self.data.get("password")
        return record if isinstance(record, dict) else None

    def _matches(self, password) -> bool:
        record = self._record()
        digest = _hash(password, bytes.fromhex(record["salt"]), record["iterations"])
        return hmac.compare_digest(digest, record["hash"])

    def _session(self) -> str:
        expires = f"{int(self.clock()) + SESSION_SECONDS}.{secrets.token_hex(8)}"
        return f"{expires}.{_sign(self.data['key'], expires)}"

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, UnicodeDecodeError):
            # Damaged: Veyra has no password until the next visitor sets one.
            self._note(f"{self.path.name} couldn't be read; Veyra has no password until someone sets one. "
                       "Open Veyra and set it now.")
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = self.path.with_name(self.path.name + ".new")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as file:
            json.dump(self.data, file)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, self.path)

    def _note(self, message) -> None:
        if self.note is not None:
            self.note(message)


def _hash(password: str, salt: bytes, iterations: int) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations).hex()


def _sign(key: str, text: str) -> str:
    return hmac.new(bytes.fromhex(key), text.encode(), hashlib.sha256).hexdigest()


def _cookie_value(header: str, name: str):
    for part in header.split(";"):
        key, separator, value = part.strip().partition("=")
        if separator and key == name:
            return value
    return None


def _locked_message(seconds) -> str:
    minutes = max(1, math.ceil(seconds / 60))
    return (f"Too many wrong passwords. Sign-in is locked for {minutes} more "
            f"{'minute' if minutes == 1 else 'minutes'}.")
