"""Stopping what the MCP servers of a step session leave running (harness/mcp_processes.py).

Every stand-in is `fake_mcp.py` (a Python "server" and a `sh`/`sleep` "browser" in a session of its
own, both ignoring SIGTERM) or a plain `sleep`; none is a browser. Each test stops what it started.
"""

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import mcp_processes
from harness.mcp_processes import TAG_VAR, Leftovers, new_tag, stop_tagged, stopped_at_session_end, tagged_processes

pytestmark = pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs /proc (Linux)")

HARNESS_ROOT = Path(__file__).resolve().parents[2]
FAKE_MCP = Path(__file__).resolve().parent / "fake_mcp.py"


def _alive(pid: int) -> bool:
    """The process runs: it exists and is not a zombie."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in ("Z", "X")


def _wait_until(condition, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


class Started:
    """Stand-in processes a test started; all of them are SIGKILLed when the test ends."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.procs: list[subprocess.Popen] = []
        self.pids: list[int] = []

    def session(self, tag: str, name: str, browser_child: bool = False) -> dict[str, int]:
        """A fake MCP server with `tag` in its environment and its browser: {role: pid}."""
        pid_file = self.tmp_path / f"{name}.pids"
        proc = subprocess.Popen(
            [sys.executable, str(FAKE_MCP), str(pid_file), *(["--browser-child"] if browser_child else [])],
            env={**os.environ, TAG_VAR: tag},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        )
        self.procs.append(proc)
        assert proc.stdout.readline().strip() == "ready"
        roles = {"server", "browser", "child"} if browser_child else {"server", "browser"}

        def read() -> dict[str, int]:
            return dict((role, int(pid)) for role, pid in (line.split() for line in pid_file.read_text().splitlines()))

        assert _wait_until(lambda: set(read()) == roles, 5), read()
        pids = read()
        self.pids += pids.values()
        return pids

    def plain(self, env: dict[str, str]) -> subprocess.Popen:
        """A `sleep` that ends on SIGTERM."""
        proc = subprocess.Popen(["sleep", "600"], env=env, stdin=subprocess.DEVNULL)
        self.procs.append(proc)
        self.pids.append(proc.pid)
        return proc

    def stop_all(self) -> None:
        for pid in self.pids:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for proc in self.procs:
            proc.wait(timeout=5)


@pytest.fixture
def started(tmp_path):
    s = Started(tmp_path)
    yield s
    s.stop_all()


def _tag() -> str:
    return new_tag("demo-feat_1", "13b", 1)


def test_new_tag_names_the_session_and_ends_at_random():
    # Constraint: a tag says which run, step and execution it belongs to, and two sessions never share one.
    # Input: two tags for the same run, step and execution
    # Expected output: both are <run id>:<step>:<execution>:<8 hex digits>, and they differ
    first, second = new_tag("demo-feat_1", "13b", 2), new_tag("demo-feat_1", "13b", 2)
    assert re.fullmatch(r"demo-feat_1:13b:2:[0-9a-f]{8}", first)
    assert re.fullmatch(r"demo-feat_1:13b:2:[0-9a-f]{8}", second)
    assert first != second


def test_stops_a_sessions_processes_that_ignore_sigterm(started):
    # Constraint: AC16, the server and the browser of a session are stopped even when both ignore SIGTERM and the
    #             browser is in a session of its own.
    # Input: tag A: a fake MCP server and its browser, both ignoring SIGTERM
    # Expected output: stop_tagged(A) returns within 5 s, found holds both pids, nothing is left, neither runs
    tag = _tag()
    pids = started.session(tag, "a")
    t0 = time.monotonic()
    leftovers = stop_tagged(tag)
    assert time.monotonic() - t0 < 5
    assert set(pids.values()) <= set(leftovers.found)
    assert leftovers.left == []
    assert not any(_alive(pid) for pid in pids.values())


def test_finds_a_browser_whose_server_is_already_dead(started):
    # Constraint: AC16, a browser is found by its own environment once the server that started it is gone.
    # Input: tag A: a fake MCP server and its browser; the server is killed first
    # Expected output: the browser is found and no longer runs
    tag = _tag()
    pids = started.session(tag, "a")
    os.kill(pids["server"], signal.SIGKILL)
    started.procs[0].wait(timeout=5)
    leftovers = stop_tagged(tag)
    assert pids["browser"] in leftovers.found
    assert not _alive(pids["browser"])


def test_takes_children_that_do_not_show_the_tag(started):
    # Constraint: AC16, a child of a tagged process is stopped even when its own environment does not show the tag.
    # Input: tag A: a fake MCP server whose browser has a child started with an emptied environment
    # Expected output: the child carries no tag, is in found and no longer runs
    tag = _tag()
    pids = started.session(tag, "a", browser_child=True)
    assert TAG_VAR.encode() not in Path(f"/proc/{pids['child']}/environ").read_bytes()
    leftovers = stop_tagged(tag)
    assert pids["child"] in leftovers.found
    assert not _alive(pids["child"])


def test_leaves_another_session_and_untagged_processes_alone(started):
    # Constraint: AC17, processes are chosen by the exact tag only: another session's, even one whose tag starts with
    #             this one, and untagged processes keep running.
    # Input: tag A and tag B (A followed by one more character) sessions, and one untagged sleep
    # Expected output: after stop_tagged(A) nothing of A runs; every process of B and the untagged sleep still run
    tag_a = _tag()
    tag_b = tag_a + "0"
    a = started.session(tag_a, "a")
    b = started.session(tag_b, "b")
    untagged = started.plain({k: v for k, v in os.environ.items() if k != TAG_VAR})
    stop_tagged(tag_a)
    assert not any(_alive(pid) for pid in a.values())
    assert all(_alive(pid) for pid in b.values())
    assert _alive(untagged.pid)


def test_a_process_that_ends_on_sigterm_gets_no_sigkill_and_the_stop_is_quick(started):
    # Constraint: SIGTERM comes first and SIGKILL only for what is still there, so a well-behaved server ends quickly.
    # Input: tag A: a plain sleep, which ends on SIGTERM
    # Expected output: the stop returns in under 1 s with nothing left; the sleep ended by SIGTERM
    tag = _tag()
    proc = started.plain({**os.environ, TAG_VAR: tag})
    t0 = time.monotonic()
    leftovers = stop_tagged(tag)
    assert time.monotonic() - t0 < 1
    assert (leftovers.found, leftovers.left) == ([proc.pid], [])
    assert proc.wait(timeout=5) == -signal.SIGTERM


def test_nothing_tagged_signals_nothing(monkeypatch):
    # Constraint: a session whose servers left nothing costs one search and no signal.
    # Input: a tag no process carries; os.kill recorded
    # Expected output: Leftovers([], []) in well under a second, no os.kill call
    calls = []
    monkeypatch.setattr(mcp_processes.os, "kill", lambda *args: calls.append(args))
    t0 = time.monotonic()
    assert stop_tagged(_tag()) == Leftovers([], [])
    assert time.monotonic() - t0 < 0.5
    assert calls == []


def test_sigterm_inside_the_block_stops_the_session_then_ends_the_process(started, tmp_path):
    # Constraint: AC16, a run stopped by AgentHub (SIGTERM to the orchestrator while a session runs) stops the
    #             session's processes, and the orchestrator still ends by SIGTERM as it did before.
    # Input: tag A running; a child Python process inside stopped_at_session_end(A) gets SIGTERM
    # Expected output: the child's return code is -SIGTERM; nothing of A runs 5 s later
    tag = _tag()
    pids = started.session(tag, "a")
    inside = tmp_path / "inside"
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from harness.mcp_processes import stopped_at_session_end\n"
        "with stopped_at_session_end(sys.argv[1]):\n"
        "    Path(sys.argv[2]).touch()\n"
        "    time.sleep(60)\n"
    )
    orchestrator = subprocess.Popen([sys.executable, "-c", code, tag, str(inside)], cwd=HARNESS_ROOT)
    try:
        assert _wait_until(inside.exists, 10)
        orchestrator.send_signal(signal.SIGTERM)
        assert orchestrator.wait(timeout=10) == -signal.SIGTERM
        assert _wait_until(lambda: not any(_alive(pid) for pid in pids.values()), 5)
    finally:
        if orchestrator.poll() is None:
            orchestrator.kill()
            orchestrator.wait()


def test_the_block_left_by_an_exception_stops_the_session_and_puts_the_handler_back(started):
    # Constraint: a session ended by Ctrl+C (or any exception) is stopped too, and the SIGTERM handler is only
    #             replaced while the session runs.
    # Input: tag A running; a SIGTERM handler of the caller; KeyboardInterrupt raised inside the block
    # Expected output: the exception goes on; nothing of A runs; inside the block another handler, after it the
    #                  caller's again
    tag = _tag()
    pids = started.session(tag, "a")

    def callers_handler(signum, frame):
        pass

    before = signal.signal(signal.SIGTERM, callers_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            with stopped_at_session_end(tag):
                assert signal.getsignal(signal.SIGTERM) is not callers_handler
                raise KeyboardInterrupt
        assert signal.getsignal(signal.SIGTERM) is callers_handler
    finally:
        signal.signal(signal.SIGTERM, before)
    assert not any(_alive(pid) for pid in pids.values())


def test_a_step_without_mcp_servers_takes_no_new_path(monkeypatch):
    # Constraint: a step without MCP servers (tag None) runs exactly as before: no handler, no search.
    # Input: stopped_at_session_end(None); tagged_processes replaced by a recorder
    # Expected output: the SIGTERM handler is unchanged inside the block; no search; empty Leftovers
    searched = []
    monkeypatch.setattr(mcp_processes, "tagged_processes", lambda tag: searched.append(tag) or {})
    before = signal.getsignal(signal.SIGTERM)
    with stopped_at_session_end(None) as leftovers:
        assert signal.getsignal(signal.SIGTERM) is before
    assert (searched, leftovers) == ([], Leftovers([], []))


def test_without_proc_nothing_is_found(monkeypatch, tmp_path):
    # Constraint: on a system without /proc (macOS) nothing is found and nothing is stopped, without an error.
    # Input: PROC pointed at a folder that does not exist
    # Expected output: tagged_processes returns {}; stop_tagged returns empty Leftovers at once
    monkeypatch.setattr(mcp_processes, "PROC", tmp_path / "no-proc")
    assert tagged_processes(_tag()) == {}
    t0 = time.monotonic()
    assert stop_tagged(_tag()) == Leftovers([], [])
    assert time.monotonic() - t0 < 0.1
