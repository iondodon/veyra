"""Running a shell command the owner approved."""

import subprocess

from providers import CommandResult

TIMEOUT_SECONDS = 120
SHOWN_OUTPUT = 64000


def run_command(command, cwd, timeout=TIMEOUT_SECONDS):
    """Run one command in a fresh non-interactive shell. Output is always text."""
    try:
        done = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, stdin=subprocess.DEVNULL,
                              text=True, encoding="utf-8", errors="backslashreplace", timeout=timeout)
        return CommandResult(command, done.stdout, done.stderr, done.returncode, None)
    except subprocess.TimeoutExpired as stopped:
        return CommandResult(command, as_text(stopped.stdout), as_text(stopped.stderr), None, timeout)


def as_text(value):
    return value.decode("utf-8", "backslashreplace") if isinstance(value, bytes) else value or ""


def describe(result):
    """What the owner sees under a command: its output, then how it ended."""
    output = (result.stdout + "\n" + result.stderr).strip()
    if len(output) > SHOWN_OUTPUT:
        output = output[:SHOWN_OUTPUT] + "\n[Output truncated]"
    ending = (f"Timed out after {result.timed_out_after} seconds." if result.exit_code is None
              else f"Exit code {result.exit_code}.")
    return (output + "\n" + ending).strip()
