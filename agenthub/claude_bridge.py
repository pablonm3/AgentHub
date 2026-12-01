"""The Claude bridge: the harness copy driven from a Claude Code session on the human's own computer.

`ui_bridge` gives the harness what it needs when the web app starts a run. `claude-bridge` does the
same when a Claude Code session (or the human) types the command: every `agenthub-harness` command
goes through it with the three roots set, and around `run` and `resume` it

- starts the SigNoz stack named in `<private>/claude_bridge/config.yaml`, with `<private>/.env` as
  its env file and `<data>/signoz/` as its data folder, and stops it afterwards when no other run
  of this bridge is alive;
- makes the run pause on every question (`on_question=pause`): the session relays it to the human;
- refuses `resume` until the decision file says `answered: true`, and releases a gate with it;
- commits and pushes the private folder when the run's process exits, as the web app does.

`claude-bridge setup` enables the bridge on a machine: it writes the git-ignored `CLAUDE.md` of the
repo root, which makes Claude Code load the bridge's instructions from the private folder. The web
app never imports this module, and the command refuses inside an AgentHub task or a harness step,
where runs go through `agenthub harness …`.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

from harness.naming import FEATURE_RE, next_run_number, run_id as make_run_id
from harness.observability import Observability
from harness.orchestrator import pending_question

from .config import Config
from .private_sync import PrivateSync
from .signoz_stack import SignozStack

BRIDGE_FOLDER = "claude_bridge"
INSTRUCTIONS = "CLAUDE_BRIDGE.md"
SETTINGS = "config.yaml"
KEPT_UP = "kept-up"  # written by `obs up`: the stack was started by hand and is not stopped after a run
STACK_DATA = "signoz"  # the stack's databases, in the app's data folder
# set in an AgentHub task (the first two) and in a harness step: runs do not start from there
FOREIGN_SESSION_VARS = ("AGENTHUB_TASK_TOKEN", "AGENTHUB_TASK_ID", "HARNESS_RUN_ID")
STACK_COMMANDS = ("up", "down", "open")

USAGE = """claude-bridge: the harness copy from a Claude Code session on your own computer

  claude-bridge setup               enable the bridge here: write the repo root's CLAUDE.md
  claude-bridge obs up|down|open    start, stop or open the SigNoz stack by hand
  claude-bridge <command> …         any agenthub-harness command (run, resume, status, project, …)

`run` and `resume` start SigNoz first, pause on every question, and commit and push the private
folder when the run's process exits. The agenthub-harness commands:
"""


@dataclass
class BridgeSettings:
    signoz_stack: Path | None = None  # the folder holding the stack's docker-compose.yml; None: not managed
    stop_signoz_when_idle: bool = True

    @classmethod
    def load(cls, path: Path) -> "BridgeSettings":
        data = (yaml.safe_load(path.read_text()) or {}) if path.is_file() else {}
        stack = data.get("signoz_stack")
        return cls(
            # a relative path starts at the settings file's folder, so the file is the same on every machine
            signoz_stack=path.parent / Path(str(stack)).expanduser() if stack else None,
            stop_signoz_when_idle=bool(data.get("stop_signoz_when_idle", True)),
        )


class ClaudeBridge:
    def __init__(self, config: Config, environ: dict[str, str] | None = None):
        self.config = config
        self.layout = config.layout()
        self.environ = dict(os.environ if environ is None else environ)
        self.folder = config.private_dir / BRIDGE_FOLDER
        self.settings = BridgeSettings.load(self.folder / SETTINGS)
        self.private = PrivateSync(config.private_dir)
        self.live_runs = config.orchestrator_dir / BRIDGE_FOLDER  # one `<pid>.pid` per `run`/`resume` under way
        stack_dir = self.settings.signoz_stack
        self.stack = (
            SignozStack(
                stack_dir,
                Observability(self.layout),
                data_dir=config.data_dir / STACK_DATA,
                env_file=config.private_dir / ".env",  # the file `Observability` reads the ports from
            )
            if stack_dir
            else None
        )

    # ================================================================ commands
    def dispatch(self, argv: list[str]) -> int:
        foreign = next((v for v in FOREIGN_SESSION_VARS if self.environ.get(v)), None)
        if foreign:
            _say(f"not available inside an AgentHub task or a harness step ({foreign} is set); use `agenthub harness …` there")
            return 2
        command = argv[0] if argv else ""
        if command == "setup":
            return self.setup()
        if command in ("", "-h", "--help"):
            print(USAGE, flush=True)
            return self._harness(["--help"])
        if not self._enabled():
            _say("not set up on this machine: run `claude-bridge setup` once")
            return 2
        if command == "obs" and len(argv) > 1 and argv[1] in STACK_COMMANDS:
            return self._stack_command(argv[1])
        if command == "run":
            return self._run(argv)
        if command == "resume":
            return self._resume(argv)
        return self._harness(argv)

    def setup(self) -> int:
        """Write the root `CLAUDE.md` imports; a file that is already there keeps its other lines."""
        instructions = self.folder / INSTRUCTIONS
        if not instructions.is_file():
            _say(f"{instructions} is missing: the bridge's instructions live in the private folder")
            return 2
        claude_md = self.config.root / "CLAUDE.md"
        existing = claude_md.read_text() if claude_md.is_file() else ""
        missing = [line for line in self._import_lines() if line not in existing.splitlines()]
        if missing:
            separator = "" if not existing or existing.endswith("\n") else "\n"
            claude_md.write_text(existing + separator + "".join(f"{line}\n" for line in missing))
        self.layout.tickets.mkdir(parents=True, exist_ok=True)
        print(f"claude-bridge: {claude_md} imports the bridge's instructions; tickets go in {self.layout.tickets}")
        return 0

    def _run(self, argv: list[str]) -> int:
        positional = _positionals(argv[1:])
        feature = positional[1] if len(positional) > 1 else ""
        # the id the harness will give the run; a name it refuses gets none, and the harness says why
        run_id = make_run_id(feature, next_run_number(self.layout, feature)) if FEATURE_RE.match(feature) else None
        return self._around([*argv, "--set", "on_question=pause"], run_id)

    def _resume(self, argv: list[str]) -> int:
        positional = _positionals(argv[1:])
        run_id = positional[0] if positional else None
        release: dict[str, str] = {}
        pending = self._pending(run_id) if run_id else None
        if pending:
            decision = Path(pending["decision_file"])
            if not _answered(decision):
                _say(f"run {run_id} waits for an answer and {decision} does not say `answered: true` yet: record the human's answer first")
                return 2
            if pending["kind"] == "gate":
                release = {"HARNESS_GATE_RELEASE": decision.name}
        return self._around(argv, run_id, release)

    def _around(self, args: list[str], run_id: str | None, extra_env: dict[str, str] | None = None) -> int:
        """One `run` or `resume`: SigNoz before it, the private folder and the pending question after it."""
        mine = self.live_runs / f"{os.getpid()}.pid"
        self.live_runs.mkdir(parents=True, exist_ok=True)
        mine.write_text("")
        try:
            self._start_stack()
            code = self._harness(args, extra_env)
            self._sync_private(run_id)
            self._report(run_id)
        finally:
            mine.unlink(missing_ok=True)
            self._stop_stack_when_idle()
        return code

    # ================================================================ the harness process
    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        # a gate is released by `_resume` only, never by a variable the caller's shell happens to hold
        env = {k: v for k, v in self.environ.items() if k != "HARNESS_GATE_RELEASE"}
        env.update(
            {
                "HARNESS_ROOT": str(self.config.root),
                "HARNESS_PRIVATE_ROOT": str(self.config.private_dir),
                "HARNESS_DATA_ROOT": str(self.config.orchestrator_dir),
            }
        )
        env.update(extra or {})
        return env

    def _harness(self, args: list[str], extra_env: dict[str, str] | None = None) -> int:
        proc = subprocess.Popen([sys.executable, "-m", "harness.cli", *args], cwd=self.config.root, env=self._env(extra_env))
        try:
            return proc.wait()
        except KeyboardInterrupt:
            return proc.wait()  # the harness got the same Ctrl+C: it saves the run as paused and exits

    def _pending(self, run_id: str) -> dict | None:
        """What the paused run waits for; None also for a run the harness cannot read, which it then reports itself."""
        try:
            return pending_question(self.layout, run_id)
        except (SystemExit, Exception):
            return None

    def _report(self, run_id: str | None) -> None:
        if not run_id:
            return
        try:
            state = json.loads(self.layout.state_file(run_id).read_text())
        except (OSError, json.JSONDecodeError):
            return
        pending = self._pending(run_id) if state.get("status") == "paused" else None
        if pending:
            _say(f"run {run_id} waits for the human: {pending['kind']} at step {pending['step']} ({pending['reason']})")
            _say(f"decision file: {pending['decision_file']}")
        elif state.get("status") in ("failed", "blocked"):
            _say(f"run {run_id} ended {state['status']}: {state.get('error') or 'no error recorded'}")

    def _sync_private(self, run_id: str | None) -> None:
        result = self.private.sync(f"run {run_id}" if run_id else "claude-bridge run")
        if result.error:
            _say(f"the private folder was not pushed: {result.error}")
        elif result.pushed:
            _say("the private folder's changes are committed and pushed")

    # ================================================================ SigNoz
    def _start_stack(self) -> None:
        if self.stack is None:
            return
        problem = self.stack.ensure_up()
        if problem:
            _say(f"telemetry is off: SigNoz did not start ({problem}). The run goes on without it")
            return
        problem = self.stack.telemetry_problem()
        if problem:
            _say(f"telemetry is off: {problem}. The run goes on without it")

    def _stop_stack_when_idle(self) -> None:
        if self.stack is None or not self.settings.stop_signoz_when_idle or (self.live_runs / KEPT_UP).exists():
            return
        if self._another_run_is_alive() or not self.stack.is_up():
            return
        problem = self.stack.down()
        if problem:
            _say(f"SigNoz was not stopped: {problem}")

    def _another_run_is_alive(self) -> bool:
        for entry in self.live_runs.glob("*.pid"):
            pid = int(entry.stem) if entry.stem.isdigit() else 0
            if pid == os.getpid():
                continue
            if pid and _pid_alive(pid):
                return True
            entry.unlink(missing_ok=True)  # left by a bridge that was killed
        return False

    def _stack_command(self, action: str) -> int:
        if self.stack is None:
            _say(f"no SigNoz stack is configured: set `signoz_stack` in {self.folder / SETTINGS}")
            return 2
        kept_up = self.live_runs / KEPT_UP
        if action == "down":
            kept_up.unlink(missing_ok=True)
            problem = self.stack.down()
        else:
            problem = self.stack.ensure_up()
            if not problem:
                self.live_runs.mkdir(parents=True, exist_ok=True)
                kept_up.write_text("")
        if problem:
            _say(problem)
            return 1
        if action == "open":
            url = self.stack.obs.ui_url()
            print(url)
            if platform.system() == "Darwin":
                subprocess.run(["open", url], check=False)
        else:
            print(self.stack.obs.status_text())
        if action != "down":
            problem = self.stack.telemetry_problem()  # the stack is up all the same: `open` shows where to sign up
            if problem:
                _say(problem)
        return 0

    # ================================================================ set-up
    def _import_lines(self) -> list[str]:
        return [f"@{self._from_root(self.layout.general_md)}", f"@{self._from_root(self.folder / INSTRUCTIONS)}"]

    def _from_root(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.config.root.resolve()))
        except ValueError:
            return str(path)

    def _enabled(self) -> bool:
        claude_md = self.config.root / "CLAUDE.md"
        return claude_md.is_file() and self._import_lines()[1] in claude_md.read_text().splitlines()


def _positionals(args: list[str]) -> list[str]:
    """The arguments of `run` or `resume` that are not options (`--set` takes one value)."""
    out, skip = [], False
    for arg in args:
        if skip:
            skip = False
        elif arg == "--set":
            skip = True
        elif not arg.startswith("-"):
            out.append(arg)
    return out


def _answered(decision: Path) -> bool:
    try:
        head = decision.read_text().split("---", 2)
    except OSError:
        return False
    return len(head) >= 3 and re.search(r"^answered:\s*true\s*$", head[1], re.M) is not None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _say(text: str) -> None:
    print(f"claude-bridge: {text}", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    return ClaudeBridge(Config.from_env()).dispatch(list(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    sys.exit(main())
