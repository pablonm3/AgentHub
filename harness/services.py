"""Services the steps of a project need running on this machine (spec 6.4): a tunnel to a dev
database, for example.

`harness.yaml` names each service once, with the command that starts it and the command that tells
whether it answers; a project lists the services its steps need. A harness process brings them up
before a step and stops them when it exits, so a service runs only while a run works.

Several runs share a service. Each harness process that uses one is written into the service's
record (`<data root>/services/<name>.json`), and the service is stopped by the last of them to
leave. A service that already answers without a process of the harness (the human's own tunnel, a
database that is local on this machine) is used as it is and never stopped.
"""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import Service

CHECK_TIMEOUT_S = 30.0  # a check that hangs counts as "does not answer"
POLL_S = 0.5  # between two checks while a service starts
TERM_GRACE_S = 5.0  # after SIGTERM: time for a service to exit before SIGKILL
TAIL_CHARS = 2000


class ServiceDown(Exception):
    """A service does not answer and its start command did not bring it up."""

    def __init__(self, service: Service, detail: str):
        super().__init__(f"service {service.name} is down")
        self.service = service
        self.detail = detail


def _identity(pid: int) -> str | None:
    """When the process started, as `ps` prints it; None when it is gone or a zombie. Together with
    the pid it tells a process from a later one that got the same pid."""
    try:
        r = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    fields = r.stdout.split(None, 1)
    if r.returncode != 0 or len(fields) < 2 or fields[0].startswith("Z"):
        return None
    return fields[1].strip()


def _same_process(entry: dict | None) -> bool:
    """Whether the process a record names (`pid`, `started`) is still running."""
    if not entry or not entry.get("pid") or not entry.get("started"):
        return False
    return _identity(int(entry["pid"])) == entry["started"]


def _answers(service: Service) -> tuple[bool, str]:
    """Run the service's check; (it passed, its output)."""
    try:
        r = subprocess.run(
            service.check, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, timeout=CHECK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return False, f"`{service.check}` gave no answer in {CHECK_TIMEOUT_S:.0f} s"
    return r.returncode == 0, (r.stdout or "").strip()


def _stop_group(pid: int, started: str) -> None:
    """SIGTERM to the service's process group, SIGKILL when it is still there after TERM_GRACE_S."""
    for sig, wait_s in ((signal.SIGTERM, TERM_GRACE_S), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if _identity(pid) != started:
                return
            time.sleep(0.1)


class Services:
    """The services of one project, as used by one harness process (`holder` is its run id)."""

    def __init__(self, folder: Path, services: list[Service], holder: str):
        self.folder = folder
        self.services = services
        self.holder = holder
        self._held: set[str] = set()  # services this process is written into the record of
        self._started: dict[str, subprocess.Popen] = {}  # those this process started itself
        self._locked: set[str] = set()
        self._previous_sigterm = None
        self._handles_sigterm = False

    # ------------------------------------------------------------ the two calls of the orchestrator
    def ensure(self) -> list[str]:
        """Bring up every service that does not answer; one line per service started. Raises
        ServiceDown for the first one that stays down."""
        lines = []
        if self.services:
            self._handle_sigterm()
        for service in self.services:
            with self._lock(service.name):
                line = self._ensure(service)
            if line:
                lines.append(line)
        return lines

    def release(self) -> list[str]:
        """This process no longer needs the services: stop each one no other harness process
        uses; one line per service stopped. Safe to call more than once."""
        lines = []
        for service in self.services:
            if service.name not in self._held and service.name not in self._started:
                continue
            with self._lock(service.name):
                line = self._release(service)
            if line:
                lines.append(line)
        self._restore_sigterm()
        return lines

    # ------------------------------------------------------------ one service, its record locked
    def _ensure(self, service: Service) -> str | None:
        record = self._read(service.name)
        running = _same_process(record)
        users = [u for u in (record or {}).get("users", []) if _same_process(u)]
        if _answers(service)[0]:
            if running:
                self._write(service.name, {**record, "users": self._with_me(users)})
                self._held.add(service.name)
            else:
                # it answers without a process of the harness: not ours to stop
                self._record_path(service.name).unlink(missing_ok=True)
            return None
        if running:  # ours, and it no longer serves
            _stop_group(int(record["pid"]), record["started"])
        log = self.folder / f"{service.name}.log"
        with open(log, "a") as out:
            out.write(f"\n$ {service.start}    # {time.strftime('%Y-%m-%d %H:%M:%S')}, for {self.holder}\n")
            out.flush()
            offset = out.tell()
            # a session of its own: a Ctrl+C or a stop of the run's process group does not reach it,
            # so it is this module that stops it, once no run needs it
            proc = subprocess.Popen(
                service.start, shell=True, cwd=self.folder, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        self._started[service.name] = proc
        problem = self._wait_until_it_answers(service, proc)
        started = _identity(proc.pid)
        if problem or not started:
            self._stop_started(service.name)
            self._record_path(service.name).unlink(missing_ok=True)
            if _answers(service)[0]:
                # something outside the harness brought it up in the same moment (the human, by hand)
                # and this start lost the port to it: the service answers, and it is not ours to stop
                return None
            said = log.read_text(errors="replace")[offset:].strip()[-TAIL_CHARS:]
            raise ServiceDown(service, "\n".join(x for x in (problem or "its process ended", said) if x))
        self._write(
            service.name,
            {"pid": proc.pid, "started": started, "command": service.start, "users": self._with_me(users)},
        )
        self._held.add(service.name)
        return f"service {service.name}: started (pid {proc.pid})"

    def _release(self, service: Service) -> str | None:
        self._held.discard(service.name)
        record = self._read(service.name)
        if record is None or not _same_process(record):
            # nothing recorded as running; a process this one started and never recorded goes too
            self._stop_started(service.name)
            self._record_path(service.name).unlink(missing_ok=True)
            return None
        users = [u for u in record.get("users", []) if _same_process(u) and int(u["pid"]) != os.getpid()]
        if users:
            self._write(service.name, {**record, "users": users})
            self._started.pop(service.name, None)
            return f"service {service.name}: left running for {', '.join(sorted({str(u.get('holder')) for u in users}))}"
        _stop_group(int(record["pid"]), record["started"])
        self._reap(service.name)
        self._record_path(service.name).unlink(missing_ok=True)
        return f"service {service.name}: stopped"

    def _wait_until_it_answers(self, service: Service, proc: subprocess.Popen) -> str | None:
        """None once the check passes; otherwise what went wrong."""
        deadline = time.monotonic() + service.ready_timeout
        said = ""
        while True:
            if proc.poll() is not None:
                return f"`{service.start}` ended with exit code {proc.returncode}"
            ok, said = _answers(service)
            if ok:
                return None
            if time.monotonic() >= deadline:
                return f"`{service.check}` still fails {service.ready_timeout:.0f} s after `{service.start}` was started: {said}"
            time.sleep(POLL_S)

    def _stop_started(self, name: str) -> None:
        proc = self._started.get(name)
        if proc is not None and proc.poll() is None:
            started = _identity(proc.pid)
            if started:
                _stop_group(proc.pid, started)
        self._reap(name)

    def _reap(self, name: str) -> None:
        proc = self._started.pop(name, None)
        if proc is not None:
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass

    def _with_me(self, users: list[dict]) -> list[dict]:
        me = os.getpid()
        others = [u for u in users if int(u["pid"]) != me]
        return [*others, {"pid": me, "started": _identity(me), "holder": self.holder}]

    # ------------------------------------------------------------ the record and its lock
    def _record_path(self, name: str) -> Path:
        return self.folder / f"{name}.json"

    def _read(self, name: str) -> dict | None:
        try:
            data = json.loads(self._record_path(name).read_text())
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _write(self, name: str, record: dict) -> None:
        tmp = self._record_path(name).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(record, indent=2) + "\n")
        tmp.replace(self._record_path(name))

    @contextmanager
    def _lock(self, name: str) -> Iterator[None]:
        """One harness process at a time reads and changes a service's record. A SIGTERM that
        arrives while this process holds the lock releases inside it, so the lock is not taken twice."""
        if name in self._locked:
            yield
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        with open(self.folder / f"{name}.lock", "w") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self._locked.add(name)
            try:
                yield
            finally:
                self._locked.discard(name)
                fcntl.flock(handle, fcntl.LOCK_UN)

    # ------------------------------------------------------------ a stopped run
    def _handle_sigterm(self) -> None:
        """A run that is stopped (SIGTERM) releases its services first, then ends as the signal
        did before. Signal handlers can only be set from the main thread."""
        if self._handles_sigterm or threading.current_thread() is not threading.main_thread():
            return

        def on_sigterm(signum, frame):
            self.release()
            os.kill(os.getpid(), signum)

        self._previous_sigterm = signal.signal(signal.SIGTERM, on_sigterm)
        self._handles_sigterm = True

    def _restore_sigterm(self) -> None:
        if not self._handles_sigterm:
            return
        self._handles_sigterm = False
        signal.signal(signal.SIGTERM, self._previous_sigterm or signal.SIG_DFL)
