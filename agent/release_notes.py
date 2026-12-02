"""The notes each new version shows once it is ready: what changed and how to try it."""

import json
from pathlib import Path
from urllib.parse import unquote, urlsplit

LIMITS = {"summary": 300, "instructions": 3000}
MAX_LINKS = 8


def load_notes(path):
    """Validated notes from ``release_notes.json``, or None when a version has none."""
    path = Path(path)
    if not path.is_file():
        return None
    if path.stat().st_size > 16000:
        raise ValueError("Release notes are too large.")
    return validate_notes(json.loads(path.read_text(encoding="utf-8")))


def validate_notes(notes):
    if not isinstance(notes, dict):
        raise ValueError("Release notes must be an object.")
    for field, limit in LIMITS.items():
        if not isinstance(notes.get(field), str) or not 1 <= len(notes[field].strip()) <= limit:
            raise ValueError(f"Release notes need {field} (1–{limit} characters).")
    links = notes.get("links", [])
    if not isinstance(links, list) or len(links) > MAX_LINKS:
        raise ValueError("Release notes support up to eight links.")
    for link in links:
        if not isinstance(link, dict) or not isinstance(link.get("label"), str) or not 1 <= len(link["label"].strip()) <= 80:
            raise ValueError("Each release link needs a label.")
        if not isinstance(link.get("path"), str) or not 1 <= len(link["path"]) <= 500 or not local_path(link["path"]):
            raise ValueError("Release links must stay on the Veyra website.")
    return {"summary": notes["summary"].strip(), "instructions": notes["instructions"].strip(),
            "links": [{"label": link["label"].strip(), "path": link["path"]} for link in links]}


def local_path(path):
    decoded = unquote(path)
    parts = urlsplit(decoded)
    return (decoded.startswith("/") and not decoded.startswith("//") and "\\" not in decoded
            and not any(character.isspace() or ord(character) < 32 for character in decoded)
            and not parts.netloc and not parts.scheme)
