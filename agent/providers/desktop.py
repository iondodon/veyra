"""Keep the official clients off this computer's desktop, on Linux and on macOS.

The owner may be signing in from another device, so a client must never open a browser here. And
Antigravity's login must stay in its private home folder: in the owner's keyring it would mix with
the owner's own `agy` and outlive Veyra's sign-out.

On Linux, BROWSER and an unreachable session bus do both. macOS has no session bus, and its clients
may open links with ``open`` whatever BROWSER says. So there each client runs under a sandbox profile
that refuses to start ``/usr/bin/open``, and for `agy` ``/usr/bin/security`` as well, the tool its
keyring library reaches the Keychain through: with that refused, `agy` keeps its login in its home
folder, as on Linux. Claude Code keeps its Keychain entry, which its documentation keys to
CLAUDE_CONFIG_DIR, so Veyra's Claude sign-in is apart from the owner's own there too.
"""

import sys

MACOS = sys.platform == "darwin"
NO_BROWSER = "/usr/bin/true" if MACOS else "/bin/true"  # what BROWSER runs: nothing
SANDBOX = "/usr/bin/sandbox-exec"
OPEN = "/usr/bin/open"
KEYCHAIN = "/usr/bin/security"


def profile(refused):
    """A macOS sandbox profile that allows everything except starting the programs ``refused``."""
    return "(version 1)(allow default)" + "".join(f'(deny process-exec (literal "{path}"))' for path in refused)


def confined(command, keychain):
    """``command`` as Veyra runs a client: unchanged on Linux; on macOS without ``open``, and
    without the Keychain unless ``keychain``."""
    if not MACOS:
        return list(command)
    return [SANDBOX, "-p", profile((OPEN,) if keychain else (OPEN, KEYCHAIN)), *command]
