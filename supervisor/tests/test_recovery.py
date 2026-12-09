"""Previews, confirmation and the discard and restore actions, against real Git."""

import json
import os
import sys
import unittest
from unittest.mock import patch

from support import git, make_repository, write

from journal import Journal
from recovery import Recovery, RecoveryError
from repository import Repository


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repository(self, "working version\n",
                                    ignore="/state/\n/workspace/\nagent/cache/\n")
        write(self.root, "agent/existing.py", "original\n")
        write(self.root, "supervisor/owner.txt", "supervisor\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "working files")
        self.state = self.root / "state" / "supervisor"
        self.recovery = self.new_recovery()
        self.working = self.head()
        self.recovery.mark_working(self.working)

    def new_recovery(self):
        return Recovery(Repository(self.root), self.state, Journal(self.state / "supervisor.log"))

    def head(self):
        return git(self.root, "rev-parse", "HEAD")

    def confirm(self, action):
        preview = self.recovery.preview(action)
        self.recovery.request({"action": action, "token": preview["token"], "confirmed": True})
        return self.recovery.take_request()

    def assert_refused(self, preview, pattern, action="discard"):
        with self.assertRaisesRegex(RecoveryError, pattern):
            self.recovery.request({"action": action, "token": preview["token"], "confirmed": True})

    # Discard

    def test_discard_keeps_state_workspace_ignored_files_and_unrelated_staging(self):
        write(self.root, "agent/START", "draft\n")
        (self.root / "agent/existing.py").unlink()
        write(self.root, "agent/staged.py", "staged\n")
        git(self.root, "add", "agent/staged.py")
        write(self.root, "agent/nested/new file.py", "new\n")
        write(self.root, "agent/cache/private.txt", "ignored agent data\n")
        write(self.root, "state/secrets/fixture.json", "private fixture\n")
        write(self.root, "workspace/draft.txt", "work\n")
        write(self.root, "supervisor/owner.txt", "unrelated staged work\n")
        git(self.root, "add", "supervisor/owner.txt")
        staged = git(self.root, "diff", "--cached", "--", "supervisor/")

        preview = self.recovery.preview("discard")
        self.assertEqual({change["path"] for change in preview["changes"]},
                         {"agent/START", "agent/existing.py", "agent/staged.py", "agent/nested/new file.py"})
        self.assertEqual((self.root / "agent/START").read_text(), "draft\n")
        self.recovery.execute(self.confirm("discard"))

        self.assertEqual(self.recovery.repo.agent_changes(), [])
        self.assertEqual((self.root / "agent/START").read_text(), "working version\n")
        self.assertTrue((self.root / "agent/existing.py").exists())
        self.assertFalse((self.root / "agent/staged.py").exists())
        self.assertFalse((self.root / "agent/nested/new file.py").exists())
        self.assertEqual((self.root / "agent/cache/private.txt").read_text(), "ignored agent data\n")
        self.assertEqual((self.root / "state/secrets/fixture.json").read_text(), "private fixture\n")
        self.assertEqual((self.root / "workspace/draft.txt").read_text(), "work\n")
        self.assertEqual(git(self.root, "diff", "--cached", "--", "supervisor/"), staged)
        self.assertEqual(self.head(), self.working)

    def test_renames_and_unusual_filenames_are_previewed_and_discarded(self):
        git(self.root, "mv", "agent/existing.py", "agent/renamed\nfile.py")
        names = ["agent/untracked\nfile.py", "agent/-rf", "agent/*.py", "agent/quote's \"name\".py"]
        if sys.platform != "darwin":  # macOS's file system allows only UTF-8 names.
            names.append(os.fsdecode(b"agent/latin-\xe9.py"))
        for name in names:
            write(self.root, name, "new\n")
        preview = self.recovery.preview("discard")
        self.assertEqual({change["path"] for change in preview["changes"]}, {"agent/renamed\nfile.py", *names})
        self.recovery.execute(self.confirm("discard"))
        self.assertEqual(self.recovery.repo.agent_changes(), [])
        self.assertEqual((self.root / "agent/existing.py").read_text(), "original\n")

    def test_changed_ignore_rules_cannot_widen_deletion_or_glob_paths(self):
        original = (self.root / ".gitignore").read_text()
        write(self.root, ".gitignore", original + "agent/x.py\n")
        write(self.root, "agent/[x].py", "approved draft\n")
        write(self.root, "agent/x.py", "protected data\n")
        job = self.confirm("discard")
        self.assertEqual(job["paths"], ["agent/[x].py"])
        repo = self.recovery.repo
        real_git = repo.git

        def git_that_changes_ignore_rules(*args, env=None):
            result = real_git(*args, env=env)
            if args[0] == "restore":
                write(self.root, ".gitignore", original)
            return result

        with patch.object(repo, "git", side_effect=git_that_changes_ignore_rules):
            with self.assertRaisesRegex(RecoveryError, "could not be discarded safely"):
                self.recovery.execute(job)
        self.assertFalse((self.root / "agent/[x].py").exists())
        self.assertEqual((self.root / "agent/x.py").read_text(), "protected data\n")

    # Stale previews

    def test_stale_preview_detects_tracked_and_untracked_content_edits(self):
        for name in ("agent/START", "agent/new.py"):
            with self.subTest(path=name):
                write(self.root, name, "draft one\n")
                preview = self.recovery.preview("discard")
                write(self.root, name, "draft two\n")
                self.assert_refused(preview, "changed since")
                self.assertEqual((self.root / name).read_text(), "draft two\n")

    def test_stale_preview_detects_staging_modes_and_link_targets(self):
        write(self.root, "agent/START", "draft\n")
        write(self.root, "agent/existing.py", "staged one\n")
        git(self.root, "add", "agent/existing.py")
        write(self.root, "agent/existing.py", "in the work tree\n")
        write(self.root, "agent/tool.sh", "echo\n")
        (self.root / "agent/link").symlink_to("existing.py")

        def restage_without_touching_the_work_tree():
            write(self.root, "agent/existing.py", "staged two\n")
            git(self.root, "add", "agent/existing.py")
            write(self.root, "agent/existing.py", "in the work tree\n")

        edits = [lambda: git(self.root, "add", "agent/START"),
                 restage_without_touching_the_work_tree,
                 lambda: (self.root / "agent/tool.sh").chmod(0o755),
                 lambda: ((self.root / "agent/link").unlink(), (self.root / "agent/link").symlink_to("START"))]
        for edit in edits:
            preview = self.recovery.preview("discard")
            edit()
            self.assert_refused(preview, "changed since")

    def test_execution_rechecks_after_confirmation(self):
        write(self.root, "agent/START", "draft one\n")
        job = self.confirm("discard")
        write(self.root, "agent/START", "draft two\n")
        with self.assertRaisesRegex(RecoveryError, "changed since"):
            self.recovery.execute(job)
        self.assertEqual((self.root / "agent/START").read_text(), "draft two\n")

    def test_head_change_invalidates_confirmation(self):
        write(self.root, "agent/START", "draft\n")
        preview = self.recovery.preview("discard")
        git(self.root, "commit", "--allow-empty", "-qm", "new head")
        self.assert_refused(preview, "changed since")

    def test_branch_change_at_the_same_commit_invalidates_confirmation(self):
        write(self.root, "agent/START", "draft\n")
        preview = self.recovery.preview("discard")
        git(self.root, "switch", "-qc", "experiment")
        self.assert_refused(preview, "changed since")

    # Tokens

    def test_confirmation_is_required_and_tokens_are_single_use(self):
        write(self.root, "agent/START", "draft\n")
        preview = self.recovery.preview("discard")
        with self.assertRaisesRegex(RecoveryError, "confirm"):
            self.recovery.request({"action": "discard", "token": preview["token"]})
        self.assert_refused(preview, "fresh preview")
        preview = self.recovery.preview("discard")
        payload = {"action": "discard", "token": preview["token"], "confirmed": True}
        self.recovery.request(payload)
        self.recovery.take_request()
        self.recovery.finish()
        with self.assertRaisesRegex(RecoveryError, "fresh preview"):
            self.recovery.request(payload)

    def test_preview_expires_and_is_bound_to_its_action(self):
        write(self.root, "agent/START", "draft\n")
        preview = self.recovery.preview("discard")
        self.recovery._previews[preview["token"]]["expires"] = 0
        self.assert_refused(preview, "fresh preview")
        preview = self.recovery.preview("discard")
        self.assert_refused(preview, "fresh preview", action="restore")

    def test_busy_recovery_refuses_new_previews_and_actions(self):
        write(self.root, "agent/START", "draft\n")
        self.recovery.request({"action": "retry"})
        self.assertTrue(self.recovery.busy)
        with self.assertRaisesRegex(RecoveryError, "in progress"):
            self.recovery.preview("discard")
        self.assertEqual(self.recovery.take_request(), {"action": "retry"})
        self.assertTrue(self.recovery.busy)
        with self.assertRaisesRegex(RecoveryError, "in progress"):
            self.recovery.request({"action": "retry"})
        self.recovery.finish()
        self.assertFalse(self.recovery.busy)
        self.assertIsNone(self.recovery.take_request())

    def test_unknown_actions_are_refused(self):
        for payload in (None, [], {}, {"action": "reset"}, {"action": ["retry"]}):
            with self.subTest(payload=payload), self.assertRaisesRegex(RecoveryError, "Choose"):
                self.recovery.request(payload)
        with self.assertRaisesRegex(RecoveryError, "Choose"):
            self.recovery.preview("retry")

    def test_discard_without_changes_is_refused(self):
        with self.assertRaisesRegex(RecoveryError, "no uncommitted"):
            self.recovery.preview("discard")

    def test_symlinked_agent_directory_is_refused(self):
        (self.root / "agent").rename(self.root / "elsewhere")
        (self.root / "agent").symlink_to("elsewhere", target_is_directory=True)
        with self.assertRaisesRegex(RecoveryError, "real directory"):
            self.recovery.preview("discard")

    # Restore

    def test_restore_creates_a_successor_and_keeps_unrelated_staged_files(self):
        write(self.root, "agent/START", "broken version\n")
        write(self.root, "agent/broken.py", "broken\n")
        git(self.root, "add", "agent/")
        git(self.root, "commit", "-qm", "broken")
        broken = self.head()
        write(self.root, "supervisor/owner.txt", "pending\n")
        git(self.root, "add", "supervisor/")
        staged = git(self.root, "diff", "--cached", "--", "supervisor/")

        preview = self.recovery.preview("restore")
        self.assertEqual((preview["revision"], preview["target"], preview["changes"]), (broken, self.working, []))
        self.recovery.execute(self.confirm("restore"))

        self.assertEqual(git(self.root, "branch", "--show-current"), "main")
        self.assertEqual(git(self.root, "rev-parse", "HEAD^"), broken)
        self.assertEqual(git(self.root, "rev-parse", "HEAD:agent"), git(self.root, "rev-parse", f"{self.working}:agent"))
        self.assertEqual(git(self.root, "diff", "--cached", "--", "supervisor/"), staged)
        self.assertEqual((self.root / "agent/START").read_text(), "working version\n")
        self.assertFalse((self.root / "agent/broken.py").exists())
        self.assertEqual(self.recovery.repo.agent_changes(), [])
        self.assertEqual(list(self.state.glob(".restore-*")), [])

    def test_restore_refuses_without_an_earlier_version(self):
        with self.assertRaisesRegex(RecoveryError, "no earlier"):
            self.recovery.preview("restore")

    def test_restore_refuses_a_dirty_tree(self):
        git(self.root, "commit", "--allow-empty", "-qm", "later")
        write(self.root, "agent/START", "draft\n")
        with self.assertRaisesRegex(RecoveryError, "Commit or discard"):
            self.recovery.preview("restore")

    def test_restore_refuses_a_missing_earlier_version(self):
        git(self.root, "commit", "--allow-empty", "-qm", "later")
        (self.state / "last_working.json").write_text(json.dumps({"revision": "1" * 40}))
        self.recovery = self.new_recovery()
        with self.assertRaisesRegex(RecoveryError, "no longer in this repository"):
            self.recovery.preview("restore")

    # Last working version

    def test_last_working_version_survives_a_restart(self):
        self.assertEqual(json.loads((self.state / "last_working.json").read_text()), {"revision": self.working})
        self.assertEqual(self.new_recovery().last_working, self.working)

    def test_unreadable_last_working_record_is_ignored(self):
        for text in ("not json", '{"revision": "--help"}', "[]"):
            (self.state / "last_working.json").write_text(text)
            self.assertIsNone(self.new_recovery().last_working)


if __name__ == "__main__":
    unittest.main()
