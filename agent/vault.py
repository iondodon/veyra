"""Secrets that must never reach the chat, the model, the terminal or Git.

Everything lives in one SQLite file, ``state/secrets/vault.db``, readable only by the owner.
Each write is a transaction, so the running agent and any helper process never see half a
change, and ``edit`` holds SQLite's write lock while a caller refreshes a token.
"""

from contextlib import closing, contextmanager
import copy
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3

API_KEY_NAMES = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY", "gemini_api": "GEMINI_API_KEY"}
DEFAULT_PASSWORD = "veyra"
HIDDEN = "[API key hidden]"
PASSWORD_ITERATIONS = 200_000
KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}|\bAIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])")
ASSIGNMENT_PATTERN = re.compile(r"\b(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY)\s*[:=]\s*\S+", re.I)


class VaultError(RuntimeError):
    """A secret could not be read or saved. The message never contains the secret."""


class Vault:
    def __init__(self, directory, env=None):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        self.path = self.directory / "vault.db"
        self.env = os.environ if env is None else env
        # Create the file private before SQLite opens it.
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self.path.chmod(0o600)
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS secrets (name TEXT PRIMARY KEY, value TEXT NOT NULL)")
            if db.execute("SELECT 1 FROM secrets WHERE name = 'network_password'").fetchone() is None:
                db.execute("INSERT INTO secrets VALUES ('network_password', ?)",
                           (json.dumps(password_record(DEFAULT_PASSWORD, default=True)),))

    # Storage -----------------------------------------------------------------------------

    @contextmanager
    def transaction(self):
        """An exclusive write transaction, shared with every other process using this vault."""
        try:
            connection = sqlite3.connect(self.path, timeout=60, isolation_level=None)
        except sqlite3.Error:
            raise VaultError("Veyra couldn't open its private settings in state/secrets.") from None
        with closing(connection):
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.Error:
                raise VaultError("Veyra's private settings are busy or damaged. Try again.") from None
            try:
                yield connection
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

    def get(self, name, default=None):
        try:
            with closing(sqlite3.connect(self.path, timeout=60)) as connection:
                row = connection.execute("SELECT value FROM secrets WHERE name = ?", (name,)).fetchone()
        except sqlite3.Error:
            raise VaultError("Veyra couldn't read its private settings in state/secrets.") from None
        return decode(row, default)

    def put(self, name, value):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO secrets VALUES (?, ?)", (name, json.dumps(value)))

    def delete(self, name):
        with self.transaction() as db:
            db.execute("DELETE FROM secrets WHERE name = ?", (name,))

    @contextmanager
    def edit(self, name, default=None):
        """Yield a secret's value for changing in place; it is saved when the block succeeds.

        Other processes wait while the block runs, so a refresh token is never used twice.
        """
        with self.transaction() as db:
            value = decode(db.execute("SELECT value FROM secrets WHERE name = ?", (name,)).fetchone(), default)
            yield value
            db.execute("INSERT OR REPLACE INTO secrets VALUES (?, ?)", (name, json.dumps(value)))

    # API keys ----------------------------------------------------------------------------

    def api_key(self, provider):
        """The saved key for an API service, else the one in the environment, else None."""
        saved = self.get("api_keys", {})
        return saved.get(provider) or self.env.get(API_KEY_NAMES[provider]) or None

    def saved_api_keys(self):
        return {provider: bool(self.api_key(provider)) for provider in API_KEY_NAMES}

    def save_api_key(self, provider, key):
        if provider not in API_KEY_NAMES:
            raise VaultError("Choose OpenAI, Anthropic or Gemini.")
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{8,4096}", key):
            raise VaultError("Enter an API key without spaces or line breaks.")
        with self.edit("api_keys", {}) as keys:
            keys[provider] = key

    def known_keys(self):
        try:
            saved = list(self.get("api_keys", {}).values())
        except VaultError:
            saved = []
        from_env = [self.env.get(name) for name in API_KEY_NAMES.values()]
        return sorted({key for key in saved + from_env if key}, key=len, reverse=True)

    def contains_secret(self, text):
        return bool(KEY_PATTERN.search(text) or ASSIGNMENT_PATTERN.search(text)
                    or any(key in text for key in self.known_keys()))

    def redact(self, text):
        for key in self.known_keys():
            text = text.replace(key, HIDDEN)
        return ASSIGNMENT_PATTERN.sub(HIDDEN, KEY_PATTERN.sub(HIDDEN, text))

    # Network password --------------------------------------------------------------------

    def check_password(self, password):
        record = self.get("network_password")
        if not isinstance(password, str) or not isinstance(record, dict):
            return False
        digest = hash_password(password, bytes.fromhex(record["salt"]), record["iterations"])
        return hmac.compare_digest(digest, record["hash"])

    def password_is_default(self):
        record = self.get("network_password")
        return isinstance(record, dict) and record.get("default") is True

    def set_password(self, password):
        self.put("network_password", password_record(password, default=False))


def decode(row, default):
    if row is None:
        return copy.deepcopy(default)
    try:
        return json.loads(row[0])
    except ValueError:
        raise VaultError("A private setting in state/secrets is damaged.") from None


def hash_password(password, salt, iterations):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations).hex()


def password_record(password, *, default):
    salt = secrets.token_bytes(16)
    return {"salt": salt.hex(), "iterations": PASSWORD_ITERATIONS, "default": default,
            "hash": hash_password(password, salt, PASSWORD_ITERATIONS)}
