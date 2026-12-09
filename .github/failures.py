"""Name each failed test in a GitHub annotation, so the run's page, and its API, show what failed.

Usage: python3 .github/failures.py LOG... (each LOG is what `python -m unittest` printed).
"""

import re
import sys

LIMIT = 4000  # characters of each failure's traceback, from its end
SEPARATOR = re.compile(r"^={70}$", re.MULTILINE)
SUMMARY = re.compile(r"^-{70}\nRan \d+ tests? in ", re.MULTILINE)


def data(text):
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def prop(text):
    return data(text).replace(":", "%3A").replace(",", "%2C")


def failures(log):
    """(heading, traceback) for each failure unittest reported, in its order."""
    for block in SEPARATOR.split(log)[1:]:
        heading, _, rest = block.strip("\n").partition("\n")
        yield heading.strip(), SUMMARY.split(rest)[0].strip("-\n")


def main(paths):
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                log = file.read()
        except FileNotFoundError:
            continue
        found = list(failures(log))
        if not found and "\nOK" not in log:  # It ended some other way: show how.
            found = [("no unittest summary", "\n".join(log.splitlines()[-40:]))]
        for heading, traceback in found:
            print(f"::error title={prop(f'{path}: {heading}')}::{data(traceback[-LIMIT:])}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
