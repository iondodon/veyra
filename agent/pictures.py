"""Images sent with chat messages.

The page sends each image as PNG or JPEG data, already drawn again at most 2048 pixels a side, which
also drops its metadata (such as where a photo was taken). Each is kept once in
``state/chat-images`` under the SHA-256 of its bytes, so a message names it by that id. The folder
belongs to this branch; another branch sharing ``state/`` keeps its images elsewhere.
"""

import base64
import binascii
import hashlib
import os
import re
from pathlib import Path

TYPES = {"image/png": (".png", b"\x89PNG\r\n\x1a\n"), "image/jpeg": (".jpg", b"\xff\xd8\xff")}
PICTURE_ID = re.compile(r"[0-9a-f]{64}")


class Pictures:
    def __init__(self, directory):
        self.directory = Path(directory)

    @staticmethod
    def read(sent):
        """The images a message carries, as [(media type, bytes)]. ValueError says what's wrong."""
        if not isinstance(sent, list):
            raise ValueError("Send images as a list.")
        found = []
        for image in sent:
            kind = image.get("type") if isinstance(image, dict) else None
            data = image.get("data") if isinstance(image, dict) else None
            if kind not in TYPES or not isinstance(data, str):
                raise ValueError("Send images as PNG or JPEG.")
            try:
                raw = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("An image didn't arrive whole. Add it again.") from None
            if not raw.startswith(TYPES[kind][1]):
                raise ValueError("An image isn't the PNG or JPEG it says it is. Add it again.")
            found.append((kind, raw))
        return found

    def save(self, kind, raw):
        """Keep an image; returns its id."""
        picture_id = hashlib.sha256(raw).hexdigest()
        path = self.directory / (picture_id + TYPES[kind][0])
        if not path.exists():
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            partial = path.with_suffix(".part")
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as file:
                file.write(raw)
            os.replace(partial, path)
        return picture_id

    def load(self, picture_id):
        """(media type, bytes) of a kept image, or None."""
        if not isinstance(picture_id, str) or not PICTURE_ID.fullmatch(picture_id):
            return None
        for kind, (suffix, _) in TYPES.items():
            path = self.directory / (picture_id + suffix)
            if path.is_file():
                return kind, path.read_bytes()
        return None

    def remove(self, picture_id):
        if isinstance(picture_id, str) and PICTURE_ID.fullmatch(picture_id):
            for suffix, _ in TYPES.values():
                (self.directory / (picture_id + suffix)).unlink(missing_ok=True)


def encoded(kind, raw):
    """An image as the services take it: (media type, base64 text)."""
    return kind, base64.b64encode(raw).decode("ascii")
