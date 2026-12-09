"""The password, sessions and soft lock that let other devices use Veyra."""

import json
from pathlib import Path
import tempfile
import unittest

import support  # noqa: F401  Puts the supervisor on the import path.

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
        self.path = Path(directory.name) / "access.json"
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
        self.assertIn("No password is set yet", self.refused(409, self.access.sign_in, "veyra"))
        self.refused(403, self.access.set_password, "from another device", local=False)
        self.assertFalse(self.path.exists())

    def test_a_session_lasts_thirty_days(self):
        self.access.set_password("correct horse", local=True)
        session = self.access.sign_in("correct horse")
        self.assertTrue(self.access.signed_in(self.cookie(session)))
        self.clock.now += SESSION_SECONDS - 1
        self.assertTrue(self.access.signed_in(self.cookie(session)))
        self.clock.now += 1
        self.assertFalse(self.access.signed_in(self.cookie(session)))

    def test_sessions_cannot_be_forged_or_altered(self):
        self.access.set_password("correct horse", local=True)
        session = self.access.sign_in("correct horse")
        stamp, nonce, signature = session.split(".")
        later = f"{int(stamp) + 10**6}.{nonce}.{signature}"
        for header in (later, f"{stamp}.{nonce}.{'0' * 64}", f"{stamp}.{nonce}", "", None):
            with self.subTest(header=header):
                self.assertFalse(self.access.signed_in(self.cookie(header) if header else header))
        self.assertFalse(self.access.signed_in(f"other_{COOKIE}={session}"))

    def test_changing_the_password_signs_everyone_out(self):
        self.access.set_password("correct horse", local=True)
        old = self.access.sign_in("correct horse")
        self.refused(403, self.access.set_password, "brand new pass", "wrong", local=False)
        fresh = self.access.set_password("brand new pass", "correct horse", local=False)
        self.assertFalse(self.access.signed_in(self.cookie(old)))
        self.assertTrue(self.access.signed_in(self.cookie(fresh)))
        self.refused(403, self.access.sign_in, "correct horse")
        self.access.sign_in("brand new pass")

    def test_password_rules(self):
        for bad in ("short", "x" * 257, None, 12345678):
            with self.subTest(bad=bad):
                self.refused(400, self.access.set_password, bad, local=True)
        self.access.set_password("correct horse", local=True)
        self.assertIn("different", self.refused(400, self.access.set_password, "correct horse", local=True))
        self.refused(403, self.access.sign_in, "x" * 1000)
        self.refused(403, self.access.sign_in, None)

    def test_the_lock_starts_after_five_wrong_tries_and_doubles_up_to_an_hour(self):
        self.access.set_password("correct horse", local=True)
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
        self.access.set_password("correct horse", local=True)
        for _ in range(5):
            self.assertRaises(AccessError, self.access.sign_in, "wrong")
        self.clock.now += 300
        self.access.sign_in("correct horse")
        for _ in range(4):
            self.refused(403, self.access.sign_in, "wrong")
        self.assertIn("5 more minutes", self.refused(429, self.access.sign_in, "wrong"))

    def test_checks_before_drastic_actions_count_toward_the_lock(self):
        self.access.set_password("correct horse", local=True)
        self.access.verify("correct horse", "discard code")
        for _ in range(4):
            self.refused(403, self.access.verify, "wrong", "discard code")
        self.refused(429, self.access.sign_in, "wrong")
        self.refused(429, self.access.set_password, "new password!", "correct horse", local=False)

    def test_this_computer_can_unlock_or_reset(self):
        self.access.set_password("correct horse", local=True)
        for _ in range(5):
            self.assertRaises(AccessError, self.access.sign_in, "wrong")
        self.access.unlock()
        self.access.sign_in("correct horse")
        for _ in range(5):
            self.assertRaises(AccessError, self.access.sign_in, "wrong")
        self.access.set_password("forgot the old one", local=True)
        self.access.sign_in("forgot the old one")

    def test_everything_survives_a_restart_in_a_private_file(self):
        self.access.set_password("correct horse", local=True)
        session = self.access.sign_in("correct horse")
        for _ in range(5):
            self.assertRaises(AccessError, self.access.sign_in, "wrong")
        again = self.reopen()
        self.assertTrue(again.signed_in(self.cookie(session)))
        self.refused(429, again.sign_in, "correct horse")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("correct horse", self.path.read_text())

    def test_a_damaged_file_means_no_password_until_one_is_set(self):
        self.path.write_text("{not json")
        damaged = self.reopen()
        self.assertFalse(damaged.state()["password_set"])
        self.refused(409, damaged.sign_in, "anything")
        damaged.set_password("correct horse", local=True)
        self.assertEqual(json.loads(self.path.read_text())["failures"], 0)


if __name__ == "__main__":
    unittest.main()
