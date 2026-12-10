"""Running a shell command the owner approved.

A command has no time limit and its output is kept whole: it runs until it finishes or the owner
stops the request, which kills it and everything it started.
"""

import subprocess

from cancellation import current, kill_group
from providers import CommandResult


def run_command(command, cwd):
    """Run one command in a fresh non-interactive shell. Output is always text.

    When the owner stops the request, the command and everything it started are killed; then the
    result says it was stopped, with the output it had so far.
    """
    job = current()
    job.check()
    process = subprocess.Popen(command, shell=True, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="backslashreplace",
                               start_new_session=True)
    end = kill_group(process)
    job.watch(end)  # Harmless once the command is over: kill_group skips a finished process.
    stdout, stderr = process.communicate()
    if job.cancelled:
        return CommandResult(command, stdout, stderr, None, stopped=True)
    return CommandResult(command, stdout, stderr, process.returncode)


def describe(result):
    """What the owner sees under a command: its output, then how it ended."""
    output = (result.stdout + "\n" + result.stderr).strip()
    ending = "Stopped before it finished." if result.stopped else f"Exit code {result.exit_code}."
    return (output + "\n" + ending).strip()
