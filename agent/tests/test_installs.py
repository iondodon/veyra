import hashlib
import io
import os
import tarfile
import threading
import unittest
from unittest.mock import patch

from test_provider_support import Network, temp_dir

from providers import ProviderError, http, installs
from providers.installs import ANTIGRAVITY, CLAUDE_BASE, CLAUDE_CODE, ANTIGRAVITY_MANIFESTS, Platform

LINUX = Platform("linux", "x64")
CLAUDE = b"#!/bin/sh\necho claude\n" + b"x" * 5000
AGY = b"#!/bin/sh\necho agy\n" + b"y" * 5000
AGY_URL = "https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.25-1/linux-x64/cli_linux_x64.tar.gz"


def sha(algorithm, data):
    return hashlib.new(algorithm, data).hexdigest()


def manifest(version, binary, data, platform="linux-x64"):
    return 200, {"version": version, "platforms": {
        platform: {"binary": binary, "checksum": sha("sha256", data), "size": len(data)}}}


def tarball(members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


ZSTD = installs._zstd()  # Python 3.14 and later unpack Claude Code's compressed download; older ones fetch it plain.


def zstd(data):
    from compression import zstd as module
    return module.compress(data)


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tools = temp_dir(self) / "tools"
        patcher = patch.object(installs, "detect_platform", return_value=LINUX)
        patcher.start()
        self.addCleanup(patcher.stop)

    def claude_routes(self, version="2.1.400", data=CLAUDE, packed=ZSTD):
        routes = {f"GET {CLAUDE_BASE}/stable": (200, version.encode()),
                  f"GET {CLAUDE_BASE}/{version}/manifest.json": manifest(version, "claude", data),
                  f"GET {CLAUDE_BASE}/{version}/linux-x64/claude": (200, data)}
        if packed:
            compressed = zstd(data)
            routes[f"GET {CLAUDE_BASE}/{version}/manifest.zst.json"] = manifest(version, "claude.zst", compressed)
            routes[f"GET {CLAUDE_BASE}/{version}/linux-x64/claude.zst"] = (200, compressed)
        return routes

    def agy_routes(self, archive=None, version="1.5.25", digest=None, url=AGY_URL):
        archive = archive if archive is not None else tarball({"antigravity": AGY})
        return {f"GET {ANTIGRAVITY_MANIFESTS}/linux_amd64.json":
                (200, {"version": version, "url": url, "sha512": digest or sha("sha512", archive)}),
                f"GET {url}": (200, archive)}

    @unittest.skipUnless(ZSTD, "needs Python 3.14's compression.zstd")
    def test_claude_code_downloads_compressed_and_checks_both_checksums(self):
        network = Network(routes=self.claude_routes()).install(self)
        # Another version of Veyra may keep its own copy in the same state folder: it's left alone.
        other = self.tools / "claude"
        (other / "2.1.337").mkdir(parents=True)
        (other / "current").symlink_to("2.1.337")
        path = installs.ensure(CLAUDE_CODE, self.tools)
        self.assertEqual(sorted(p.name for p in other.iterdir()), ["2.1.337", "current"])
        self.assertTrue((other / "current").is_symlink())
        self.assertEqual(path, self.tools / "claude-code/2.1.400/claude")
        self.assertEqual(path.read_bytes(), CLAUDE)
        self.assertTrue(os.access(path, os.X_OK))
        self.assertEqual(installs.current(CLAUDE_CODE, self.tools), path)
        fetched = [seen.url.rsplit("/", 1)[-1] for seen in network.seen]
        self.assertIn("claude.zst", fetched)
        self.assertNotIn("claude", fetched, "The large uncompressed binary isn't downloaded.")
        self.assertEqual(sorted(p.name for p in (self.tools / "claude-code").iterdir()), ["2.1.400", "current"])
        # Already installed: nothing more is fetched unless an update is asked for.
        before = len(network.seen)
        self.assertEqual(installs.ensure(CLAUDE_CODE, self.tools), path)
        self.assertEqual(len(network.seen), before)

    def test_a_download_reports_its_progress_for_the_owner(self):
        Network(routes=self.claude_routes(packed=False)).install(self)
        steps = []
        with patch.object(installs, "_zstd", return_value=False), patch.object(installs, "CHUNK", 2000):
            installs.ensure(CLAUDE_CODE, self.tools, progress=steps.append)
        self.assertEqual(steps[0], "Downloading Claude Code: 0 of 0 MB")
        self.assertEqual(len([step for step in steps if step.startswith("Downloading")]), 4, "Once per piece.")
        self.assertEqual(steps[-1], "Checking Claude Code…")
        with patch.object(installs, "_megabytes", side_effect=str):
            steps.clear()
            Network(routes=self.agy_routes()).install(self)
            installs.ensure(ANTIGRAVITY, self.tools, progress=steps.append)
        # The Antigravity manifest states no size; without one from the server, only the count shows.
        self.assertRegex(steps[-2], r"^Downloading the Antigravity CLI: \d+( of \d+)? MB$")
        self.assertEqual(steps[-1], "Checking the Antigravity CLI…")
        steps.clear()
        installs.ensure(ANTIGRAVITY, self.tools, update=True, progress=steps.append)
        self.assertEqual(steps, [], "Nothing to report when the copy is current.")

    def test_without_zstd_the_plain_binary_is_downloaded(self):
        Network(routes=self.claude_routes(packed=False)).install(self)
        with patch.object(installs, "_zstd", return_value=False):
            self.assertEqual(installs.ensure(CLAUDE_CODE, self.tools).read_bytes(), CLAUDE)

    def test_a_download_that_doesnt_match_the_manifest_is_discarded(self):
        routes = self.claude_routes(packed=False)
        routes[f"GET {CLAUDE_BASE}/2.1.400/linux-x64/claude"] = (200, CLAUDE[:-1] + b"z")
        Network(routes=routes).install(self)
        with patch.object(installs, "_zstd", return_value=False), \
                self.assertRaisesRegex(ProviderError, "didn't match the publisher's checksum"):
            installs.ensure(CLAUDE_CODE, self.tools)
        self.assertIsNone(installs.current(CLAUDE_CODE, self.tools))
        self.assertEqual(list((self.tools / "claude-code").iterdir()), [], "No partial download is left behind.")

        routes[f"GET {CLAUDE_BASE}/2.1.400/linux-x64/claude"] = (200, CLAUDE + b"extra")
        Network(routes=routes).install(self)
        with patch.object(installs, "_zstd", return_value=False), \
                self.assertRaisesRegex(ProviderError, "larger than the release manifest"):
            installs.ensure(CLAUDE_CODE, self.tools)

    @unittest.skipUnless(ZSTD, "needs Python 3.14's compression.zstd")
    def test_a_compressed_download_must_unpack_to_the_published_binary(self):
        routes = self.claude_routes()
        routes[f"GET {CLAUDE_BASE}/2.1.400/manifest.json"] = manifest("2.1.400", "claude", CLAUDE + b"other")
        Network(routes=routes).install(self)
        with self.assertRaisesRegex(ProviderError, "unpacked client"):
            installs.ensure(CLAUDE_CODE, self.tools)
        self.assertIsNone(installs.current(CLAUDE_CODE, self.tools))

    def test_the_version_pointer_and_manifest_are_checked(self):
        routes = self.claude_routes()
        routes[f"GET {CLAUDE_BASE}/stable"] = (200, b"<html>blocked</html>")
        Network(routes=routes).install(self)
        with self.assertRaisesRegex(ProviderError, "didn't name a version"):
            installs.ensure(CLAUDE_CODE, self.tools)
        for checked, binary in [("manifest.json", "claude")] + ([("manifest.zst.json", "claude.zst")] if ZSTD else []):
            routes = self.claude_routes()
            routes[f"GET {CLAUDE_BASE}/2.1.400/{checked}"] = manifest("2.1.399", binary, b"x")
            Network(routes=routes).install(self)
            with self.assertRaisesRegex(ProviderError, "no build for this computer"):
                installs.ensure(CLAUDE_CODE, self.tools)

    def test_updates_replace_the_old_version_and_failures_keep_the_working_copy(self):
        Network(routes=self.claude_routes("2.1.400")).install(self)
        installs.ensure(CLAUDE_CODE, self.tools)
        newer = CLAUDE + b"-newer"
        Network(routes=self.claude_routes("2.1.401", newer)).install(self)
        path = installs.ensure(CLAUDE_CODE, self.tools, update=True)
        self.assertEqual((path.parent.name, path.read_bytes()), ("2.1.401", newer))
        self.assertFalse((self.tools / "claude-code/2.1.400").exists())
        Network(routes={f"GET {CLAUDE_BASE}/stable": http.Unreachable()}).install(self)
        self.assertEqual(installs.ensure(CLAUDE_CODE, self.tools, update=True), path)

    def test_an_unreachable_server_without_a_copy_is_explained(self):
        Network(routes={f"GET {CLAUDE_BASE}/stable": http.Unreachable()}).install(self)
        with self.assertRaisesRegex(ProviderError, "couldn't download Claude Code.*internet connection"):
            installs.ensure(CLAUDE_CODE, self.tools)
        Network(routes={f"GET {CLAUDE_BASE}/stable": (503, b"")}).install(self)
        with self.assertRaisesRegex(ProviderError, "HTTP 503"):
            installs.ensure(CLAUDE_CODE, self.tools)

    def test_a_cancelled_sign_in_stops_the_download(self):
        cancelled = threading.Event()

        def slow(seen):
            cancelled.set()
            threading.Event().wait(0.5)  # The relay notices within a moment.
            return 200, CLAUDE

        routes = self.claude_routes(packed=False)
        routes[f"GET {CLAUDE_BASE}/2.1.400/linux-x64/claude"] = slow
        Network(routes=routes).install(self)
        with patch.object(installs, "_zstd", return_value=False), \
                self.assertRaisesRegex(ProviderError, "stopped downloading Claude Code"):
            installs.ensure(CLAUDE_CODE, self.tools, cancelled=cancelled)
        self.assertIsNone(installs.current(CLAUDE_CODE, self.tools))

    def test_antigravity_cli_comes_from_its_tarball_and_sha512(self):
        Network(routes=self.agy_routes()).install(self)
        path = installs.ensure(ANTIGRAVITY, self.tools)
        self.assertEqual(path, self.tools / "antigravity/1.5.25/agy")
        self.assertEqual(path.read_bytes(), AGY)
        self.assertTrue(os.access(path, os.X_OK))

    def test_antigravity_downloads_are_checked(self):
        Network(routes=self.agy_routes(digest="0" * 128)).install(self)
        with self.assertRaisesRegex(ProviderError, "didn't match the publisher's checksum"):
            installs.ensure(ANTIGRAVITY, self.tools)
        Network(routes=self.agy_routes(tarball({"something-else": AGY}))).install(self)
        with self.assertRaisesRegex(ProviderError, "couldn't be unpacked"):
            installs.ensure(ANTIGRAVITY, self.tools)
        for url in ("https://evil.example/antigravity-cli/agy.tar.gz", AGY_URL.replace(".tar.gz", ".exe"),
                    AGY_URL.replace("1.5.25-1/", "../../other/")):
            Network(routes=self.agy_routes(url=url)).install(self)
            with self.assertRaisesRegex(ProviderError, "no build for this computer"):
                installs.ensure(ANTIGRAVITY, self.tools)
        self.assertIsNone(installs.current(ANTIGRAVITY, self.tools))

    def test_platform_names_follow_each_publisher(self):
        seen = []
        Network(routes={f"GET {CLAUDE_BASE}/stable": (200, b"2.1.400"),
                        f"GET {ANTIGRAVITY_MANIFESTS}/darwin_arm64.json": lambda s: (seen.append(s.url), (404, b""))[1],
                        f"GET {CLAUDE_BASE}/2.1.400/manifest.json":
                        manifest("2.1.400", "claude", CLAUDE, "linux-arm64-musl")}).install(self)
        with patch.object(installs, "_zstd", return_value=False):
            release = installs.claude_release(Platform("linux", "arm64", True))
        self.assertEqual(release.url, f"{CLAUDE_BASE}/2.1.400/linux-arm64-musl/claude")
        with self.assertRaisesRegex(installs.InstallError, "HTTP 404"):
            installs.antigravity_release(Platform("darwin", "arm64"))
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
