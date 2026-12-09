"""Veyra's password, sessions and soft lock, which every browser signs in through."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from access import COOKIE, SESSION_SECONDS, Access, AccessError


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class AccessTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "secrets" / "sign-in.json"
        self.clock = Clock()
        self.access = self.reopen()

    def reopen(self):
        return Access(self.path, clock=self.clock, iterations=1000)

    def cookie(self, session):
        return f"theme=dark; {COOKIE}={session}"

    def refused(self, status, call, *args, **kwargs):
        with self.assertRaises(AccessError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return str(caught.exception)

    def test_nobody_signs_in_before_a_password_is_set(self):
        self.assertEqual(self.access.state(), {"password_set": False, "locked_until": None})
        self.assertIn("no password yet", self.refused(409, self.access.sign_in, "veyra"))
        self.assertFalse(self.path.exists())

    def test_the_first_password_needs_nothing_and_signs_its_setter_in(self):
        session = self.access.set_password("correct horse", "ignored when there is none")
        self.assertTrue(self.access.signed_in(self.cookie(session)))
        self.assertTrue(self.access.state()["password_set"])
        self.refused(403, self.access.set_password, "second claim")
        self.access.sign_in("correct horse")

    def test_a_session_lasts_thirty_days(self):
        self.access.set_password("correct horse")
        session = self.access.sign_in("correct horse")
        self.assertTrue(self.access.signed_in(self.cookie(session)))
        self.clock.now += SESSION_SECONDS - 1
        self.assertTrue(self.access.signed_in(self.cookie(session)))
        self.clock.now += 1
        self.assertFalse(self.access.signed_in(self.cookie(session)))

    def test_sessions_cannot_be_forged_or_altered(self):
        self.access.set_password("correct horse")
        session = self.access.sign_in("correct horse")
        stamp, nonce, signature = session.split(".")
        later = f"{int(stamp) + 10**6}.{nonce}.{signature}"
        for header in (later, f"{stamp}.{nonce}.{'0' * 64}", f"{stamp}.{nonce}", "", None):
            with self.subTest(header=header):
                self.assertFalse(self.access.signed_in(self.cookie(header) if header else header))
        self.assertFalse(self.access.signed_in(f"other_{COOKIE}={session}"))

    def test_changing_the_password_signs_everyone_out(self):
        self.access.set_password("correct horse")
        old = self.access.sign_in("correct horse")
        self.refused(403, self.access.set_password, "brand new pass", "wrong")
        fresh = self.access.set_password("brand new pass", "correct horse")
        self.assertFalse(self.access.signed_in(self.cookie(old)))
        self.assertTrue(self.access.signed_in(self.cookie(fresh)))
        self.refused(403, self.access.sign_in, "correct horse")
        self.access.sign_in("brand new pass")

    def test_password_rules(self):
        for bad in ("short", "x" * 257, None, 12345678):
            with self.subTest(bad=bad):
                self.refused(400, self.access.set_password, bad)
        self.access.set_password("correct horse")
        self.assertIn("different", self.refused(400, self.access.set_password, "correct horse", "correct horse"))
        self.refused(403, self.access.sign_in, "x" * 1000)
        self.refused(403, self.access.sign_in, None)

    def test_the_lock_starts_after_five_wrong_tries_and_doubles_up_to_an_hour(self):
        self.access.set_password("correct horse")
        expected = [5, 10, 20, 40, 60, 60]
        for minutes in expected:
            for _ in range(4):
                self.refused(403, self.access.sign_in, "wrong")
            message = self.refused(429, self.access.sign_in, "wrong")
            self.assertIn(f"locked for {minutes} more minutes", message)
            self.assertEqual(self.access.state()["locked_until"], self.clock.now + minutes * 60)
            self.refused(429, self.access.sign_in, "correct horse")
            self.clock.now += minutes * 60
            self.assertIsNone(self.access.state()["locked_until"])

    def test_the_right_password_resets_the_count_and_the_doubling(self):
        self.access.set_password("correct horse")
        for _ in range(5):
            self.assertRaises(AccessError, self.access.sign_in, "wrong")
        self.clock.now += 300
        self.access.sign_in("correct horse")
        for _ in range(4):
            self.refused(403, self.access.sign_in, "wrong")
        self.assertIn("5 more minutes", self.refused(429, self.access.sign_in, "wrong"))

    def test_wrong_current_passwords_count_toward_the_lock(self):
        self.access.set_password("correct horse")
        for _ in range(4):
            self.refused(403, self.access.set_password, "new password!", "wrong")
        self.refused(429, self.access.sign_in, "wrong")
        self.refused(429, self.access.set_password, "new password!", "correct horse")
        self.assertFalse(hasattr(self.access, "unlock"), "A lock simply runs out.")

    def test_deleting_the_file_forgets_the_password(self):
        self.access.set_password("correct horse")
        self.path.unlink()
        forgotten = self.reopen()
        self.assertFalse(forgotten.state()["password_set"])
        forgotten.set_password("a fresh start")
        forgotten.sign_in("a fresh start")

    def test_the_secrets_folder_is_made_private(self):
        self.access.set_password("correct horse")
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_everything_survives_a_restart_in_a_private_file(self):
        self.access.set_password("correct horse")
        session = self.access.sign_in("correct horse")
        for _ in range(5):
            self.assertRaises(AccessError, self.access.sign_in, "wrong")
        again = self.reopen()
        self.assertTrue(again.signed_in(self.cookie(session)))
        self.refused(429, again.sign_in, "correct horse")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(COOKIE, "veyra_session", "Recovery's cookie is veyra_recovery; they must differ.")
        self.assertNotIn("correct horse", self.path.read_text())

    def test_a_damaged_file_means_no_password_until_one_is_set(self):
        self.path.parent.mkdir()
        self.path.write_text("{not json")
        damaged = self.reopen()
        self.assertFalse(damaged.state()["password_set"])
        self.refused(409, damaged.sign_in, "anything")
        damaged.set_password("correct horse")
        self.assertEqual(json.loads(self.path.read_text())["failures"], 0)


if __name__ == "__main__":
    unittest.main()
