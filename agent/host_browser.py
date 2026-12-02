"""Open a sign-in link in a browser on the computer running Veyra.

Sign-in callbacks return to that computer, so the browser has to open there, in the owner's
desktop session, even when Veyra runs as a background service.
"""

import os
from pathlib import Path
import subprocess
import sys

DESKTOP = ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
           "XDG_RUNTIME_DIR", "XDG_CURRENT_DESKTOP", "XDG_SESSION_TYPE")
# Only what a browser needs: never API keys, tokens or other secrets from Veyra's environment.
PASSED = (*DESKTOP, "PATH", "HOME", "USER", "LOGNAME", "SHELL", "BROWSER", "LANG", "LC_ALL",
          "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
          "http_proxy", "https_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")


def open_sign_in(url):
    """Return True when a browser accepted the link."""
    env = {name: os.environ[name] for name in PASSED if name in os.environ}
    if sys.platform.startswith("linux") and not has_display(env):
        env.update(desktop_session(env))
        if not has_display(env):
            return False
    try:
        opened = subprocess.run([sys.executable, str(Path(__file__).resolve()), url], env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10)
        return opened.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def has_display(env):
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def desktop_session(env):
    """A service may start before the desktop; borrow only its display variables from systemd."""
    try:
        shown = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if shown.returncode != 0:
        return {}
    found = {}
    for line in shown.stdout.splitlines():
        name, separator, value = line.partition("=")
        if separator and name in DESKTOP and not env.get(name):
            found[name] = value
    return found


if __name__ == "__main__":
    import webbrowser
    try:
        opened = len(sys.argv) == 2 and webbrowser.open(sys.argv[1], new=2)
    except (webbrowser.Error, OSError):
        opened = False
    raise SystemExit(0 if opened else 1)
