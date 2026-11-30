"""Stop what the MCP servers of a step session leave running once that session has ended.

A step with MCP servers (step 13b and its Playwright MCP) gets a tag of its own for each session:
the orchestrator writes `HARNESS_MCP_SESSION=<tag>` into the `env` of every server in the step's
MCP config, so the server and everything it starts (npm, sh, node, the browser) carry it in their
environment. When the session's `claude -p` process has ended, however it ended, the processes
that carry the tag, and their children, get SIGTERM and, 2 s later, SIGKILL.

A signal to the session's process group is not enough: Playwright starts the browser in a process
group of its own. Processes are chosen by the exact tag and nothing else, never by their name, so
the servers and browsers of another session (another run, another harness copy) are left alone.
Linux only: on a system without /proc nothing is found and nothing is stopped.
"""

from __future__ import annotations

import os
import secrets
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

TAG_VAR = "HARNESS_MCP_SESSION"
TERM_GRACE_S = 2.0  # after SIGTERM: time for a server to close its browser and exit
KILL_WAIT_S = 1.0  # after SIGKILL: time for the killed processes to disappear
POLL_S = 0.1
PROC = Path("/proc")


@dataclass
class Leftovers:
    found: list[int] = field(default_factory=list)  # pids that carried the tag; every one was signalled
    left: list[int] = field(default_factory=list)  # pids still running when the stop gave up (normally none)


def new_tag(run_id: str, step_id: str, execution: int) -> str:
    """`<run id>:<step>:<execution>:<8 hex digits>`; the random end keeps two sessions apart even when
    two harness copies run the same run id."""
    return f"{run_id}:{step_id}:{execution}:{secrets.token_hex(4)}"


class ProcStat(NamedTuple):
    state: str
    ppid: int
    start: str

    @property
    def live(self) -> bool:
        """Not a zombie nor dead."""
        return self.state not in ("Z", "X")


def _stat(pid: int) -> ProcStat | None:
    """State, parent pid and start time of a process; None when it is gone."""
    try:
        # the command name in parentheses may itself hold spaces or ")"
        rest = (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return ProcStat(rest[0], int(rest[1]), rest[19])
    except (OSError, IndexError, ValueError):
        return None


def _running(pid: int, started: str) -> bool:
    """Still the process that was found: same pid, same start time, not a zombie."""
    stat = _stat(pid)
    return stat is not None and stat.live and stat.start == started


def tagged_processes(tag: str) -> dict[int, str]:
    """{pid: start time} of the running processes whose environment holds `HARNESS_MCP_SESSION=<tag>`
    as a whole entry, plus their descendants whatever their own environment. Never the calling process."""
    if not PROC.is_dir():
        return {}
    entry = f"{TAG_VAR}={tag}".encode()
    parents: dict[int, int] = {}
    started: dict[int, str] = {}
    tagged: set[int] = set()
    for folder in PROC.iterdir():
        if not folder.name.isdigit():
            continue
        pid = int(folder.name)
        stat = _stat(pid)
        if stat is None or not stat.live:
            continue
        parents[pid], started[pid] = stat.ppid, stat.start
        try:
            if entry in (folder / "environ").read_bytes().split(b"\0"):
                tagged.add(pid)
        except OSError:  # gone meanwhile, or another user's process
            continue
    tagged = _with_descendants(tagged, parents)
    tagged.discard(os.getpid())
    return {pid: started[pid] for pid in tagged}


def _with_descendants(tagged: set[int], parents: dict[int, int]) -> set[int]:
    """Add every descendant of a tagged pid, however deep."""
    tagged = set(tagged)
    grew = True
    while grew:
        grew = False
        for pid, parent in parents.items():
            if parent in tagged and pid not in tagged:
                tagged.add(pid)
                grew = True
    return tagged


def _signal_until_gone(tag: str, sig: int, wait_s: float, ever_found: dict[int, str]) -> dict[int, str]:
    """Send `sig` once to every process of the tag, also to one that appears while waiting; return
    those still running when they are all gone or `wait_s` is up. `ever_found` keeps every process ever
    found, so one whose parent died is still followed."""
    deadline = time.monotonic() + wait_s
    signalled: set[int] = set()
    while True:
        ever_found.update(tagged_processes(tag))
        left = {pid: start for pid, start in ever_found.items() if _running(pid, start)}
        for pid in left.keys() - signalled:
            signalled.add(pid)
            try:
                os.kill(pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
        if not left or time.monotonic() >= deadline:
            return left
        time.sleep(POLL_S)


def stop_tagged(tag: str, grace_s: float = TERM_GRACE_S, kill_wait_s: float = KILL_WAIT_S) -> Leftovers:
    """SIGTERM to every process of the tag, SIGKILL to those still there after `grace_s`, then up to
    `kill_wait_s` for them to disappear. Returns at once when nothing carries the tag."""
    ever_found: dict[int, str] = {}
    # ever_found is shared: the SIGKILL pass also follows processes the SIGTERM pass found, even after their parent died
    _signal_until_gone(tag, signal.SIGTERM, grace_s, ever_found)
    left = _signal_until_gone(tag, signal.SIGKILL, kill_wait_s, ever_found)
    return Leftovers(found=sorted(ever_found), left=sorted(left))


@contextmanager
def stopped_at_session_end(tag: str | None) -> Iterator[Leftovers]:
    """Run a session inside the block; when the block is left, normally or by any exception, the
    processes of `tag` are stopped and the yielded Leftovers is filled. A SIGTERM to this process
    inside the block (a run stopped by AgentHub) makes the same stop, then ends the process as the
    signal did before. With `tag` None (a step without MCP servers) nothing is done."""
    leftovers = Leftovers()
    if tag is None:
        yield leftovers
        return

    previous = None

    def on_sigterm(signum, frame):
        stop_tagged(tag)
        signal.signal(signum, previous or signal.SIG_DFL)
        os.kill(os.getpid(), signum)

    # signal handlers can only be set from the main thread
    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread:
        previous = signal.signal(signal.SIGTERM, on_sigterm)
    try:
        yield leftovers
    finally:
        result = stop_tagged(tag)
        leftovers.found, leftovers.left = result.found, result.left
        if in_main_thread:
            signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)
