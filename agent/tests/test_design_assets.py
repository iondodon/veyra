"""Bundled fonts and the running version, which the interface design depends on."""
import http.client
from pathlib import Path
import re
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from web_chat import WebChat, running_commit

AGENT = Path(__file__).resolve().parents[1]


class DesignAssetTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.chat = WebChat(Path(directory.name))
        self.port = self.chat.start(port=0)
        self.addCleanup(self.chat.close)

    def get(self, path):
        connection = http.client.HTTPConnection("localhost", self.port, timeout=5)
        connection.request("GET", path, headers={"Host": f"localhost:{self.port}"})
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response, body

    def test_stylesheet_uses_only_bundled_fonts_with_their_licenses(self):
        css = (AGENT / "chat.css").read_text()
        fonts = set(re.findall(r"url\(/fonts/([^)]+)\)", css))
        self.assertTrue(fonts)
        for name in fonts:
            with self.subTest(font=name):
                self.assertTrue((AGENT / "fonts" / name).is_file())
                response, body = self.get("/fonts/" + name)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Type"), "font/woff2")
                self.assertTrue(response.getheader("Cache-Control").startswith("private"))
                self.assertEqual(body[:4], b"wOF2")
        for license_name in ("OFL-Noto.txt", "OFL-JetBrainsMono.txt"):
            self.assertIn("SIL OPEN FONT LICENSE", (AGENT / "fonts" / license_name).read_text())

    def test_only_listed_fonts_are_served(self):
        for path in ("/fonts/missing.woff2", "/fonts/../web_chat.py", "/fonts/OFL-Noto.txt", "/fonts/"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)[0].status, 404)

    def test_running_version_is_reported_only_for_a_git_checkout(self):
        self.assertIsNone(self.chat.commit)
        self.assertIn("commit", self.chat.snapshot(0)["status"])
        self.assertRegex(running_commit(AGENT.parent) or "0000000", r"^[0-9a-f]{7,40}$")


if __name__ == "__main__":
    unittest.main()
