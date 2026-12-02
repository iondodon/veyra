"""Running a shell command the owner approved."""

import subprocess

from cancellation import current, kill_group
from providers import CommandResult

TIMEOUT_SECONDS = 120
SHOWN_OUTPUT = 64000


def run_command(command, cwd, timeout=TIMEOUT_SECONDS):
    """Run one command in a fresh non-interactive shell. Output is always text.

    The command and everything it started are killed when it times out, or when the owner stops
    the request; then the result says it was stopped, with the output it had so far.
    """
    job = current()
    job.check()
    process = subprocess.Popen(command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="backslashreplace",
                               start_new_session=True)
    end = kill_group(process)
    job.watch(end)  # Harmless once the command is over: kill_group skips a finished process.
    try:
        stdout, stderr = process.communicate(timeout=timeout)
        timed_out = None
    except subprocess.TimeoutExpired:
        end()
        stdout, stderr = process.communicate()
        timed_out = timeout
    if job.cancelled:
        return CommandResult(command, stdout, stderr, None, None, stopped=True)
    return CommandResult(command, stdout, stderr, None if timed_out else process.returncode, timed_out)


def describe(result):
    """What the owner sees under a command: its output, then how it ended."""
    output = (result.stdout + "\n" + result.stderr).strip()
    if len(output) > SHOWN_OUTPUT:
        output = output[:SHOWN_OUTPUT] + "\n[Output truncated]"
    ending = ("Stopped before it finished." if result.stopped
              else f"Timed out after {result.timed_out_after} seconds." if result.exit_code is None
              else f"Exit code {result.exit_code}.")
    return (output + "\n" + ending).strip()
