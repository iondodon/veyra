"""Git access for the supervisor: the checked-out commit and changes under agent/."""

import os
from pathlib import Path
import subprocess

GIT_TIMEOUT_SECONDS = 20


class GitError(RuntimeError):
    pass


class Repository:
    def __init__(self, root):
        self.root = Path(root)

    def git(self, *args, env=None) -> bytes:
        """Run Git in the repository and return its raw stdout.

        Pathspecs are always literal, so a file named `[x].py` never matches
        `x.py`. Optional locks are off so that polling never holds the index
        lock while the agent commits.
        """
        command = ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(self.root), *args]
        try:
            result = subprocess.run(command, capture_output=True, timeout=GIT_TIMEOUT_SECONDS,
                                    env=None if env is None else {**os.environ, **env})
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} did not finish within {GIT_TIMEOUT_SECONDS} seconds") from None
        except OSError as exc:
            raise GitError(f"could not run Git: {exc}") from None
        if result.returncode:
            lines = result.stderr.decode("utf-8", "replace").strip().splitlines()
            raise GitError(lines[0] if lines else f"git {args[0]} failed with exit code {result.returncode}")
        return result.stdout

    def head(self) -> str:
        return self.git("rev-parse", "--verify", "HEAD").decode().strip()

    def symbolic_head(self) -> bytes:
        """The branch HEAD points to, or `HEAD` when detached."""
        return self.git("rev-parse", "--symbolic-full-name", "HEAD")

    def is_tracked(self, path: str) -> bool:
        try:
            self.git("ls-files", "--error-unmatch", "--", path)
        except GitError:
            return False
        return True

    def has_file(self, revision: str, path: str) -> bool:
        try:
            self.git("cat-file", "-e", f"{revision}:{path}")
        except GitError:
            return False
        return True

    def agent_status(self) -> bytes:
        return self.git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "agent/")

    def agent_changes(self) -> list[dict]:
        """Uncommitted changes under agent/ as `{"path", "status"}` entries."""
        entries = self.agent_status().split(b"\0")
        changes = []
        index = 0
        while index < len(entries) and entries[index]:
            entry = entries[index]
            status = entry[:2].decode("ascii")
            changes.append({"path": os.fsdecode(entry[3:]), "status": status})
            # A rename or copy is followed by its original path.
            index += 2 if "R" in status or "C" in status else 1
        return changes

    def untracked_agent_files(self) -> list[str]:
        output = self.git("ls-files", "--others", "--exclude-standard", "-z", "--", "agent/")
        return [os.fsdecode(name) for name in output.split(b"\0") if name]
