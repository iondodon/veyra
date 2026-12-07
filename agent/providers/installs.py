"""The official clients behind the subscriptions, downloaded the first time they're needed.

Claude Code (Claude subscription) and the Antigravity CLI (Gemini subscription) come from their
publishers' release servers. Each download is checked against the publisher's manifest before it
is kept: SHA-256 and the exact size for Claude Code, SHA-512 for the Antigravity CLI. A client
lives in ``state/tools/<client>/<version>/``, and ``state/tools/<client>/current`` names the
version in use. Nothing is installed system-wide and neither client updates itself; Veyra looks
for a newer release when the owner signs in, and keeps using the copy it has if that check fails.

    path = ensure(CLAUDE_CODE, tools_dir, update=True, cancelled=sign_in.cancelled)
"""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tarfile
import threading
from typing import Callable

from cancellation import Cancellation, Cancelled, scope

from . import ProviderError, http

VERSION = re.compile(r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}")
CHUNK = 1024 * 1024
MAX_DOWNLOAD = 1024 * 1024 * 1024        # no client release is near 1 GB
MAX_SMALL = 256 * 1024                   # version pointers and manifests
SPARE_BYTES = 64 * 1024 * 1024
CLAUDE_BASE = "https://downloads.claude.ai/claude-code-releases"
ANTIGRAVITY_MANIFESTS = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
ANTIGRAVITY_DOWNLOADS = "https://storage.googleapis.com/antigravity-public/antigravity-cli/"


class InstallError(Exception):
    """A plain sentence about why a client couldn't be installed."""


@dataclass(frozen=True)
class Platform:
    system: str     # "linux" or "darwin"
    arch: str       # "x64" or "arm64"
    musl: bool = False


@dataclass(frozen=True)
class Release:
    version: str
    url: str
    algorithm: str            # hashlib name of the download's digest
    digest: str               # lowercase hex
    size: int | None          # exact size of the download, when the publisher states it
    unpack: str               # "none", "zstd" or "tar"
    member: str | None = None             # the file to take from a tar archive
    unpacked: tuple | None = None         # (size, sha256) the unpacked binary must have


@dataclass(frozen=True)
class Client:
    name: str                 # folder under state/tools
    label: str                # how chat names it
    binary: str               # file name inside the version folder
    release: Callable[[Platform], Release]


def detect_platform():
    """This computer, in the terms the release servers use. Raises InstallError elsewhere."""
    uname = os.uname()
    system = {"Linux": "linux", "Darwin": "darwin"}.get(uname.sysname)
    arch = {"x86_64": "x64", "amd64": "x64", "arm64": "arm64", "aarch64": "arm64"}.get(uname.machine.lower())
    if system is None or arch is None:
        raise InstallError(f"There is no official build for this computer ({uname.sysname} {uname.machine}).")
    if system == "darwin" and arch == "x64" and _rosetta():
        arch = "arm64"  # An x64 shell under Rosetta on Apple silicon: use the native build.
    return Platform(system, arch, system == "linux" and _musl())


def _rosetta():
    try:
        found = subprocess.run(["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return found.stdout.strip() == "1"


def _musl():
    if any(Path(f"/lib/libc.musl-{machine}.so.1").exists() for machine in ("x86_64", "aarch64")):
        return True
    try:
        found = subprocess.run(["ldd", "/bin/ls"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return "musl" in (found.stdout + found.stderr).lower()


# What each publisher's release server says --------------------------------------------------

def claude_release(platform):
    """Claude Code's stable channel: about a week old, skipping releases with regressions."""
    version = _fetch(f"{CLAUDE_BASE}/stable").decode("ascii", "replace").strip()
    if not VERSION.fullmatch(version):
        raise InstallError("Claude Code's release server didn't name a version.")
    name = f"{platform.system}-{platform.arch}" + ("-musl" if platform.musl else "")
    binary = _manifest_entry(f"{CLAUDE_BASE}/{version}/manifest.json", version, name, "claude", "sha256")
    if not _zstd():
        return Release(version, f"{CLAUDE_BASE}/{version}/{name}/claude", "sha256", binary[1], binary[0], "none")
    packed = _manifest_entry(f"{CLAUDE_BASE}/{version}/manifest.zst.json", version, name, "claude.zst", "sha256")
    return Release(version, f"{CLAUDE_BASE}/{version}/{name}/claude.zst", "sha256", packed[1], packed[0], "zstd",
                   unpacked=binary)


def _manifest_entry(url, version, platform, binary, algorithm):
    data = _json(_fetch(url))
    entry = (data.get("platforms") or {}).get(platform) if data.get("version") == version else None
    width = hashlib.new(algorithm).digest_size * 2
    if (not isinstance(entry, dict) or entry.get("binary") != binary
            or not isinstance(entry.get("checksum"), str) or not re.fullmatch(f"[0-9a-f]{{{width}}}", entry["checksum"])
            or not isinstance(entry.get("size"), int) or not 0 < entry["size"] <= MAX_DOWNLOAD):
        raise InstallError("Claude Code's release manifest has no build for this computer.")
    return entry["size"], entry["checksum"]


def antigravity_release(platform):
    """The Antigravity CLI release its own updater would install."""
    arch = {"x64": "amd64", "arm64": "arm64"}[platform.arch]
    name = f"{platform.system}_{arch}" + ("_musl" if platform.musl else "")
    data = _json(_fetch(f"{ANTIGRAVITY_MANIFESTS}/{name}.json"))
    version, url, digest = data.get("version"), data.get("url"), data.get("sha512")
    if (not isinstance(version, str) or not VERSION.fullmatch(version)
            or not isinstance(url, str) or not url.startswith(ANTIGRAVITY_DOWNLOADS) or not url.endswith(".tar.gz")
            or re.search(r"[\s?#\\]|\.\./", url[len(ANTIGRAVITY_DOWNLOADS):])
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{128}", digest)):
        raise InstallError("The Antigravity CLI's release manifest has no build for this computer.")
    return Release(version, url, "sha512", digest, None, "tar", member="antigravity")


CLAUDE_CODE = Client("claude-code", "Claude Code", "claude", claude_release)
ANTIGRAVITY = Client("antigravity", "the Antigravity CLI", "agy", antigravity_release)


def _zstd():
    try:
        import compression.zstd  # noqa: F401  Python 3.14 and later
    except ImportError:
        return False
    return True


def _fetch(url, limit=MAX_SMALL):
    response = http.request("GET", url, headers={"Accept": "*/*"}, timeout=30, retries=2)
    if not response.ok:
        response.close()
        raise InstallError(f"The release server answered with HTTP {response.status}.")
    body = b""
    for chunk in response.chunks(64 * 1024):
        body += chunk
        if len(body) > limit:
            raise InstallError("The release server sent an unexpected answer.")
    return body


def _json(body):
    import json
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise InstallError("The release server sent an unexpected answer.")
    return data


# Installed copies ----------------------------------------------------------------------------

_locks = {}
_locks_lock = threading.Lock()


def current(client, tools_dir):
    """The installed binary in use, or None."""
    folder = Path(tools_dir) / client.name
    try:
        version = (folder / "current").read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    binary = folder / version / client.binary
    if VERSION.fullmatch(version) and binary.is_file() and os.access(binary, os.X_OK):
        return binary
    return None


def ensure(client, tools_dir, *, update=False, cancelled=None, progress=None):
    """The client's binary, downloading it first if there is none. With ``update``, also install
    a newer release when there is one. Setting ``cancelled`` stops a download within a moment.
    ``progress`` receives a short sentence for the owner as a download goes on, many times a
    second ("Downloading Claude Code: 48 of 112 MB").

    Raises ProviderError with a sentence for the chat.
    """
    with _locks_lock:
        lock = _locks.setdefault(client.name, threading.Lock())
    with lock:
        installed = current(client, tools_dir)
        if installed and not update:
            return installed
        try:
            with _stoppable(cancelled):
                release = client.release(detect_platform())
                if installed and installed.parent.name == release.version:
                    return installed
                return _install(client, Path(tools_dir), release, progress or (lambda _text: None))
        except Cancelled:
            raise ProviderError(f"Veyra stopped downloading {client.label}.") from None
        except (InstallError, http.Unreachable) as error:
            if installed:
                return installed  # Keep working with the copy Veyra has.
            reason = (str(error) if isinstance(error, InstallError)
                      else "Veyra couldn't reach the release server. Check the internet connection.")
            raise ProviderError(f"Veyra couldn't download {client.label}, which this subscription needs. "
                                f"{reason} Then try again.") from None


@contextmanager
def _stoppable(cancelled):
    """Run the block so that setting ``cancelled`` ends its downloads at once (``Cancelled``)."""
    job, done = Cancellation(), threading.Event()

    def relay():
        while not done.wait(0.1):
            if cancelled is not None and cancelled.is_set():
                job.cancel()
                return

    watcher = threading.Thread(target=relay, daemon=True)
    watcher.start()
    try:
        with scope(job):
            yield
    finally:
        done.set()


def _install(client, tools_dir, release, report):
    folder = tools_dir / client.name
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    needed = (release.size or 0) + (release.unpacked[0] if release.unpacked else 0) + SPARE_BYTES
    if release.size and shutil.disk_usage(folder).free < needed:
        raise InstallError(f"It needs about {needed // (1024 * 1024)} MB of free disk space.")
    work = folder / f".download-{secrets.token_hex(6)}"
    work.mkdir(mode=0o700)
    try:
        download = work / "download"

        def received(done, total):
            amount = f"{_megabytes(done)} of {_megabytes(total)} MB" if total else f"{_megabytes(done)} MB"
            report(f"Downloading {client.label}: {amount}")

        _download(release, download, received)
        report(f"Checking {client.label}…")
        staged = work / release.version
        staged.mkdir(mode=0o755)
        _unpack(release, download, staged / client.binary)
        download.unlink(missing_ok=True)  # Moved into place when there was nothing to unpack.
        (staged / client.binary).chmod(0o755)
        target = folder / release.version
        if target.exists():
            shutil.rmtree(target)  # A copy that never became current, from an interrupted install.
        os.replace(staged, target)
        pointer = folder / f".current-{secrets.token_hex(6)}"
        pointer.write_text(release.version + "\n", encoding="ascii")
        os.replace(pointer, folder / "current")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    for old in folder.iterdir():  # Earlier versions and leftovers of interrupted downloads.
        if old.name in (release.version, "current"):
            continue
        if old.is_dir() and not old.is_symlink():
            shutil.rmtree(old, ignore_errors=True)
        elif old.name.startswith("."):
            old.unlink(missing_ok=True)
    return folder / release.version / client.binary


def _megabytes(count):
    return f"{count / 1_000_000:.0f}"


def _download(release, path, received):
    """Stream the release to ``path``, checking it; ``received(done, total)`` follows along,
    with ``total`` None when neither the manifest nor the server states the size."""
    response = http.request("GET", release.url, headers={"Accept": "*/*"}, timeout=60, retries=2)
    if not response.ok:
        response.close()
        raise InstallError(f"The download answered with HTTP {response.status}.")
    limit = release.size or MAX_DOWNLOAD
    stated = release.size or _content_length(response)
    digest, total = hashlib.new(release.algorithm), 0
    received(0, stated)
    with open(path, "wb") as out:
        for chunk in response.chunks(CHUNK):
            total += len(chunk)
            if total > limit:
                raise InstallError("The download was larger than the release manifest says.")
            digest.update(chunk)
            out.write(chunk)
            received(total, stated and max(stated, total))
    if release.size is not None and total != release.size:
        raise InstallError("The download was incomplete.")
    if not hmac.compare_digest(digest.hexdigest(), release.digest):
        raise InstallError("The download didn't match the publisher's checksum, so it was discarded.")


def _content_length(response):
    value = response.headers.get("content-length", "")
    return int(value) if value.isdigit() and 0 < int(value) <= MAX_DOWNLOAD else None


def _unpack(release, source, target):
    if release.unpack == "none":
        os.replace(source, target)
        return
    if release.unpack == "zstd":
        from compression import zstd
        size, expected = release.unpacked
        try:
            _copy_checked(zstd.open(source, "rb"), target, size, expected)
        except (zstd.ZstdError, EOFError, OSError):
            raise InstallError("The download couldn't be unpacked.") from None
        return
    try:
        with tarfile.open(source, "r:gz") as archive:
            member = archive.getmember(release.member)
            if not member.isfile() or member.size > MAX_DOWNLOAD:
                raise InstallError("The download doesn't contain the client.")
            _copy_checked(archive.extractfile(member), target, member.size, None)
    except (tarfile.TarError, KeyError, EOFError, OSError):
        raise InstallError("The download couldn't be unpacked.") from None


def _copy_checked(stream, target, size, sha256):
    """Copy at most ``size`` bytes to ``target``; with ``sha256``, they must match it exactly."""
    digest, total = hashlib.sha256(), 0
    with stream, open(target, "wb") as out:
        while chunk := stream.read(CHUNK):
            total += len(chunk)
            if total > size:
                raise InstallError("The unpacked client is larger than the release manifest says.")
            digest.update(chunk)
            out.write(chunk)
    if total != size or (sha256 is not None and not hmac.compare_digest(digest.hexdigest(), sha256)):
        raise InstallError("The unpacked client didn't match the publisher's checksum, so it was discarded.")
