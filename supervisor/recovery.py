"""The owner's ways back to a working agent: retry, discard and restore.

Discard and restore are destructive, so each needs a preview first. A preview
returns a single-use token, valid for two minutes, bound to a fingerprint of
HEAD, the branch and every change under agent/. The action is refused if
anything in that fingerprint moved, both when it is confirmed and again when
the lifecycle thread runs it after stopping the agent.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time

from repository import GitError

ACTIONS = ("retry", "discard", "restore")
PREVIEW_SECONDS = 120
MAX_PREVIEWS = 32
CLEAN_BATCH = 100


class RecoveryError(RuntimeError):
    pass


class Recovery:
    def __init__(self, repo, state_dir, journal):
        self.repo = repo
        self.state_dir = Path(state_dir)
        self.journal = journal
        self.record = self.state_dir / "last_working.json"
        self.last_working = self._read_last_working()
        self._lock = threading.RLock()
        self._previews = {}
        self._pending = None
        self._running = False

    @property
    def busy(self) -> bool:
        """True from the moment an action is accepted until the lifecycle has handled it."""
        return self._pending is not None or self._running

    # Last working version

    def _read_last_working(self):
        try:
            revision = json.loads(self.record.read_text())["revision"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return revision if isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40,64}", revision) else None

    def mark_working(self, revision: str) -> None:
        with self._lock:
            if revision == self.last_working:
                return
            descriptor, temporary = tempfile.mkstemp(dir=self.state_dir, prefix=".last_working-")
            try:
                with os.fdopen(descriptor, "w") as output:
                    json.dump({"revision": revision}, output)
                os.replace(temporary, self.record)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            self.last_working = revision

    # Previews and confirmation

    def fingerprint(self) -> str:
        """Hash of everything a confirmed action depends on."""
        if (self.repo.root / "agent").is_symlink():
            raise RecoveryError("Recovery needs agent/ to be a real directory, not a link.")
        digest = hashlib.sha256(self.repo.head().encode())
        digest.update(self.repo.symbolic_head())
        digest.update(self.repo.agent_status())
        for staged in (False, True):
            digest.update(self.repo.git("diff", *(["--cached"] if staged else []), "--binary",
                                        "--no-color", "--no-ext-diff", "--no-textconv", "HEAD", "--", "agent/"))
        for name in self.repo.untracked_agent_files():
            self._digest_untracked(digest, name)
        return digest.hexdigest()

    def _digest_untracked(self, digest, name: str) -> None:
        path = self.repo.root / name
        digest.update(os.fsencode(name) + b"\0")
        try:
            mode = path.lstat().st_mode
            digest.update(str(mode).encode() + b"\0")
            if path.is_symlink():
                digest.update(os.fsencode(os.readlink(path)))
            elif path.is_file():
                with path.open("rb") as source:
                    for chunk in iter(lambda: source.read(65536), b""):
                        digest.update(chunk)
        except OSError:
            raise RecoveryError("An agent file changed while preparing recovery. Try again.") from None

    def preview(self, action) -> dict:
        with self._lock:
            if self.busy:
                raise RecoveryError("Recovery is already in progress. Please wait.")
            if action not in ("discard", "restore"):
                raise RecoveryError("Choose a recovery action.")
            fingerprint = self._checked(self.fingerprint)
            changes = self._checked(self.repo.agent_changes)
            if fingerprint != self._checked(self.fingerprint):
                raise RecoveryError("Agent files changed while preparing the preview. Try again.")
            revision = self._checked(self.repo.head)
            if action == "discard" and not changes:
                raise RecoveryError("There are no uncommitted agent changes to discard.")
            if action == "restore":
                self._check_restorable(changes, revision)
            token = secrets.token_urlsafe(24)
            self._remember(token, {"action": action, "fingerprint": fingerprint, "target": self.last_working,
                                   "paths": [change["path"] for change in changes],
                                   "expires": time.monotonic() + PREVIEW_SECONDS})
            return {"token": token, "action": action, "revision": revision,
                    "target": self.last_working, "changes": changes}

    def _check_restorable(self, changes, revision) -> None:
        if changes:
            raise RecoveryError("Commit or discard agent changes before restoring a working version.")
        if not self.last_working or self.last_working == revision:
            raise RecoveryError("There is no earlier working agent version to restore.")
        if not self.repo.has_file(self.last_working, "agent/START"):
            raise RecoveryError("The last working version is no longer in this repository.")

    def _remember(self, token: str, preview: dict) -> None:
        now = time.monotonic()
        self._previews = {key: value for key, value in self._previews.items() if value["expires"] > now}
        while len(self._previews) >= MAX_PREVIEWS:
            del self._previews[next(iter(self._previews))]
        self._previews[token] = preview

    def request(self, payload) -> None:
        """Accept an action from the page; the lifecycle thread runs it."""
        with self._lock:
            if not isinstance(payload, dict) or payload.get("action") not in ACTIONS:
                raise RecoveryError("Choose a recovery action.")
            if self.busy:
                raise RecoveryError("Recovery is already in progress. Please wait.")
            action = payload["action"]
            job = {"action": action}
            if action != "retry":
                token = payload.get("token")
                preview = self._previews.pop(token, None) if isinstance(token, str) else None
                if (payload.get("confirmed") is not True or preview is None or preview["action"] != action
                        or preview["expires"] <= time.monotonic()):
                    raise RecoveryError("Open a fresh preview and confirm the recovery action.")
                if preview["fingerprint"] != self._checked(self.fingerprint):
                    raise RecoveryError("Agent files changed since the preview. Review the changes again.")
                job.update(preview)
            self._pending = job
            self.journal.clear_error()

    def take_request(self):
        """Hand the accepted action to the lifecycle; recovery stays busy until `finish`."""
        with self._lock:
            job, self._pending = self._pending, None
            self._running = job is not None
            return job

    def finish(self) -> None:
        with self._lock:
            self._running = False

    # Actions, run on the lifecycle thread with the agent stopped

    def execute(self, job: dict) -> None:
        if job["action"] == "retry":
            return
        if job["fingerprint"] != self._checked(self.fingerprint):
            raise RecoveryError("Agent files changed since confirmation. Review the changes again.")
        if job["action"] == "discard":
            self._checked(self._discard, job["paths"])
        else:
            self._checked(self._restore, job["target"])

    def _discard(self, previewed: list[str]) -> None:
        self.repo.git("restore", "--source=HEAD", "--staged", "--worktree", "--", "agent/")
        # Delete only individually previewed files that are still untracked. A
        # changed ignore rule must never turn hidden data into a deletion.
        untracked = set(self.repo.untracked_agent_files())
        paths = [path for path in previewed if path in untracked]
        for start in range(0, len(paths), CLEAN_BATCH):
            self.repo.git("clean", "-f", "--", *paths[start:start + CLEAN_BATCH])
        if self.repo.agent_changes():
            raise RecoveryError("Some agent changes could not be discarded safely. Review the error details.")
        self.journal.note("Uncommitted agent changes discarded. Retrying startup.")

    def _restore(self, target: str) -> None:
        """Commit the last working agent/ on top of HEAD.

        A temporary index keeps unrelated staged files out of the commit, and
        the branch moves forward, so no history is lost.
        """
        head = self.repo.head()
        with tempfile.TemporaryDirectory(dir=self.state_dir, prefix=".restore-") as directory:
            index = {"GIT_INDEX_FILE": str(Path(directory) / "index")}
            self.repo.git("read-tree", head, env=index)
            self.repo.git("restore", f"--source={target}", "--staged", "--", "agent/", env=index)
            tree = self.repo.git("write-tree", env=index).decode().strip()
            commit = self.repo.git("commit-tree", tree, "-p", head, "-m",
                                   f"Restore working agent from {target[:12]}", env=index).decode().strip()
        self.repo.git("update-ref", "-m", "veyra recovery: restore working agent", "HEAD", commit, head)
        self.repo.git("restore", "--source=HEAD", "--staged", "--worktree", "--", "agent/")
        self.journal.note(f"Restored agent version {target[:12]} in a new commit. Retrying startup.")

    @staticmethod
    def _checked(function, *args):
        """Report Git failures in the recovery page's terms."""
        try:
            return function(*args)
        except GitError as exc:
            raise RecoveryError(f"Git couldn't complete recovery: {exc}") from None
