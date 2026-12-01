"""The Claude bridge: `claude-bridge` around the harness copy's commands (fake harness process, fake
SigNoz stack, a fake `docker`; the private folder is the temp clone with its temp remote)."""

import http.server
import os
import socketserver
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agenthub import claude_bridge
from agenthub.claude_bridge import BridgeSettings, ClaudeBridge, FOREIGN_SESSION_VARS
from agenthub.config import Config
from agenthub.signoz_stack import SignozStack


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


class FakeStack:
    def __init__(self, log, up=False, problem=None):
        self.log, self.up, self.problem = log, up, problem
        self.takes_no_telemetry = None  # why, as `telemetry_problem` gives it
        self.obs = SimpleNamespace(ui_url=lambda: "http://localhost:1", status_text=lambda: "fake stack status")

    def is_up(self):
        return self.up

    def ensure_up(self):
        self.log.append("stack up")
        self.up = self.problem is None
        return self.problem

    def telemetry_problem(self):
        return self.takes_no_telemetry

    def down(self):
        self.log.append("stack down")
        self.up = False
        return None


class Bridge:
    """A bridge on a temp repo root, with the harness process and the stack replaced by recorders."""

    def __init__(self, tmp_path, env, settings=None, environ=None, stack=True, set_up=True):
        self.log: list = []
        self.harness_calls: list[tuple[list[str], dict[str, str]]] = []
        self.exit_code = 0
        self.during_run = lambda: None
        root = tmp_path / "repo"
        (root / "agentmds").mkdir(parents=True)
        (root / "agentmds" / "GENERAL.md").write_text("# general rules\n")
        folder = env.private / "claude_bridge"
        folder.mkdir()
        (folder / "CLAUDE_BRIDGE.md").write_text("# bridge rules\n")
        if settings:
            (folder / "config.yaml").write_text(yaml.safe_dump(settings))
        _git(env.private, "add", "-A")
        _git(env.private, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "bridge folder")
        _git(env.private, "push", "-q", "origin", "HEAD:main")
        self.config = Config(root=root, data_dir=tmp_path / "data", private_dir=env.private)
        self.bridge = ClaudeBridge(self.config, environ={"PATH": os.environ["PATH"], **(environ or {})})
        self.bridge.stack = FakeStack(self.log) if stack else None
        self.bridge._harness = self._fake_harness
        if set_up:
            assert self.bridge.setup() == 0

    def _fake_harness(self, args, extra_env=None):
        self.log.append("harness")
        self.harness_calls.append((list(args), self.bridge._env(extra_env)))
        self.during_run()
        return self.exit_code

    def __call__(self, *argv):
        return self.bridge.dispatch(list(argv))


@pytest.fixture
def bridge(tmp_path, env):
    return Bridge(tmp_path, env)


def _paused_run(b, monkeypatch, kind, answered):
    """A run paused on a decision file; `pending_question` answers for it as the harness would."""
    decision = b.config.layout().run_dir("feat-a_1") / "decision_feat-a_1_v1.md"
    decision.parent.mkdir(parents=True)
    decision.write_text(f"---\nrun_id: feat-a_1\nkind: {kind}\nanswered: {'true' if answered else 'false'}\n---\n# Question\n\n## Answer\n")
    pending = {"kind": kind, "step": "7", "reason": "GATE 1", "question": "Approve?", "decision_file": str(decision), "chat_prompt": ""}
    monkeypatch.setattr(claude_bridge, "pending_question", lambda layout, run_id: pending if run_id == "feat-a_1" else None)
    return decision


# ================================================================ set-up and guards
def test_setup_writes_the_root_claude_md_once_and_keeps_its_other_lines(tmp_path, env):
    b = Bridge(tmp_path, env, set_up=False)
    claude_md = b.config.root / "CLAUDE.md"
    claude_md.write_text("# my own notes")
    assert b("setup") == 0 and b("setup") == 0
    assert claude_md.read_text() == "# my own notes\n@agentmds/GENERAL.md\n@" + str(env.private / "claude_bridge" / "CLAUDE_BRIDGE.md") + "\n"
    assert b.config.layout().tickets.is_dir()


def test_setup_needs_the_instructions_of_the_private_folder(tmp_path, env):
    b = Bridge(tmp_path, env, set_up=False)
    (env.private / "claude_bridge" / "CLAUDE_BRIDGE.md").unlink()
    assert b("setup") == 2 and not (b.config.root / "CLAUDE.md").exists()


def test_nothing_runs_before_setup(tmp_path, env, capsys):
    b = Bridge(tmp_path, env, set_up=False)
    assert b("run", "feature-v1", "feat-a") == 2 and b("status") == 2
    assert b.log == [] and "claude-bridge setup" in capsys.readouterr().err


@pytest.mark.parametrize("variable", FOREIGN_SESSION_VARS)
def test_refused_inside_an_agenthub_task_or_a_harness_step(tmp_path, env, variable, capsys):
    b = Bridge(tmp_path, env, environ={variable: "1"})
    assert b("run", "feature-v1", "feat-a") == 2 and b("resume", "feat-a_1") == 2 and b("setup") == 2
    assert b.log == [] and "agenthub harness" in capsys.readouterr().err


# ================================================================ run
def test_run_starts_signoz_first_pauses_on_questions_and_pushes_the_private_folder(bridge, env):
    bridge.during_run = lambda: (env.private / "agentmds" / "note_from_a_step.md").write_text("learned\n")
    bridge.exit_code = 1

    assert bridge("run", "feature-v1", "feat-a", "--set", "push=never") == 1

    assert bridge.log == ["stack up", "harness", "stack down"]
    args, harness_env = bridge.harness_calls[0]
    assert args == ["run", "feature-v1", "feat-a", "--set", "push=never", "--set", "on_question=pause"]
    assert harness_env["HARNESS_ROOT"] == str(bridge.config.root)
    assert harness_env["HARNESS_PRIVATE_ROOT"] == str(env.private)
    assert harness_env["HARNESS_DATA_ROOT"] == str(bridge.config.orchestrator_dir)
    assert "HARNESS_NO_NOTIFY" not in harness_env and "HARNESS_GATE_RELEASE" not in harness_env
    assert "agentmds/note_from_a_step.md" in _git(env.private_remote, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert _git(env.private_remote, "log", "-1", "--format=%s", "main") == "run feat-a_1"
    assert not list(bridge.bridge.live_runs.glob("*.pid"))


def test_a_signoz_that_does_not_start_does_not_stop_the_run(bridge, capsys):
    bridge.bridge.stack.problem = "Docker is not running"
    assert bridge("run", "feature-v1", "feat-a") == 0
    assert bridge.log == ["stack up", "harness"]  # nothing is up, so nothing is stopped
    assert "Docker is not running" in capsys.readouterr().err


def test_a_signoz_that_is_up_but_takes_no_telemetry_is_said_and_does_not_stop_anything(bridge, capsys):
    bridge.bridge.stack.takes_no_telemetry = "SigNoz takes no telemetry before its first user exists"
    assert bridge("run", "feature-v1", "feat-a") == 0
    assert bridge.log == ["stack up", "harness", "stack down"]
    assert "telemetry is off: SigNoz takes no telemetry before its first user exists. The run goes on" in capsys.readouterr().err
    assert bridge("obs", "open") == 0  # the stack is up: the UI is shown, where the user is created
    assert "SigNoz takes no telemetry before its first user exists" in capsys.readouterr().err


def test_without_a_configured_stack_a_run_just_runs(tmp_path, env):
    b = Bridge(tmp_path, env, stack=False)
    assert b("run", "feature-v1", "feat-a") == 0 and b.log == ["harness"]
    assert b("obs", "up") == 2


# ================================================================ resume
def test_resume_is_refused_until_the_answer_is_recorded(bridge, monkeypatch, capsys):
    decision = _paused_run(bridge, monkeypatch, "gate", answered=False)
    assert bridge("resume", "feat-a_1") == 2
    assert bridge.log == [] and str(decision) in capsys.readouterr().err


def test_a_recorded_answer_releases_the_gate(bridge, monkeypatch):
    decision = _paused_run(bridge, monkeypatch, "gate", answered=True)
    assert bridge("resume", "feat-a_1") == 0
    args, harness_env = bridge.harness_calls[0]
    assert args == ["resume", "feat-a_1"] and harness_env["HARNESS_GATE_RELEASE"] == decision.name


def test_a_question_needs_no_release_and_an_inherited_release_is_dropped(tmp_path, env, monkeypatch):
    b = Bridge(tmp_path, env, environ={"HARNESS_GATE_RELEASE": "decision_other_1_v1.md"})
    _paused_run(b, monkeypatch, "question", answered=True)
    assert b("resume", "feat-a_1") == 0
    assert "HARNESS_GATE_RELEASE" not in b.harness_calls[0][1]


def test_a_paused_run_is_reported_with_its_decision_file(bridge, monkeypatch, capsys):
    decision = _paused_run(bridge, monkeypatch, "gate", answered=True)
    bridge.config.layout().state_file("feat-a_1").write_text('{"status": "paused"}')
    assert bridge("resume", "feat-a_1") == 0
    err = capsys.readouterr().err
    assert "run feat-a_1 waits for the human: gate at step 7 (GATE 1)" in err and f"decision file: {decision}" in err


# ================================================================ when SigNoz is stopped
def test_signoz_stays_up_while_another_run_is_alive(bridge):
    bridge.bridge.live_runs.mkdir(parents=True)
    other = bridge.bridge.live_runs / f"{os.getppid()}.pid"  # a live process that is not this one
    other.write_text("")
    assert bridge("run", "feature-v1", "feat-a") == 0
    assert bridge.log == ["stack up", "harness"] and other.exists()


def test_a_run_file_left_by_a_killed_bridge_does_not_keep_signoz_up(bridge):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    bridge.bridge.live_runs.mkdir(parents=True)
    left = bridge.bridge.live_runs / f"{dead.pid}.pid"
    left.write_text("")
    assert bridge("run", "feature-v1", "feat-a") == 0
    assert bridge.log == ["stack up", "harness", "stack down"] and not left.exists()


def test_a_stack_started_by_hand_is_not_stopped_after_a_run(bridge, capsys):
    assert bridge("obs", "up") == 0 and "fake stack status" in capsys.readouterr().out
    assert bridge("run", "feature-v1", "feat-a") == 0
    assert bridge.log == ["stack up", "stack up", "harness"]
    assert bridge("obs", "down") == 0
    assert bridge("run", "feature-v1", "feat-b") == 0
    assert bridge.log[3:] == ["stack down", "stack up", "harness", "stack down"]


def test_the_stop_can_be_switched_off_in_the_settings(tmp_path, env):
    b = Bridge(tmp_path, env, settings={"stop_signoz_when_idle": False})
    assert b("run", "feature-v1", "feat-a") == 0 and b.log == ["stack up", "harness"]


# ================================================================ everything else
def test_other_commands_reach_the_harness_untouched(bridge):
    assert bridge("status", "feat-a_1") == 0 and bridge("project", "list") == 0
    assert [args for args, _ in bridge.harness_calls] == [["status", "feat-a_1"], ["project", "list"]]
    assert bridge.log == ["harness", "harness"]  # no stack, and the private folder is not committed


def test_status_through_the_real_harness_process(tmp_path, env, capfd):
    b = Bridge(tmp_path, env)
    b.bridge._harness = ClaudeBridge._harness.__get__(b.bridge)  # the real `python -m harness.cli`
    assert b("status") == 0
    assert "no runs" in capfd.readouterr().out


def test_settings_file(tmp_path):
    assert BridgeSettings.load(tmp_path / "missing.yaml") == BridgeSettings(None, True)
    (tmp_path / "config.yaml").write_text("signoz_stack: ~/stack\nstop_signoz_when_idle: false\n")
    assert BridgeSettings.load(tmp_path / "config.yaml") == BridgeSettings(Path("~/stack").expanduser(), False)
    (tmp_path / "config.yaml").write_text("signoz_stack: signoz\n")  # relative: from the settings file's folder
    assert BridgeSettings.load(tmp_path / "config.yaml") == BridgeSettings(tmp_path / "signoz", True)


def test_the_stack_gets_the_private_env_file_and_the_apps_data_folder(tmp_path, env):
    b = Bridge(tmp_path, env, settings={"signoz_stack": "signoz"})
    stack = ClaudeBridge(b.config, environ={}).stack
    assert stack.dir == env.private / "claude_bridge" / "signoz"
    assert stack.data_dir == b.config.data_dir / "signoz" and stack.env_file == env.private / ".env"


# ================================================================ the SigNoz stack (fake docker)
FAKE_DOCKER = """#!{python}
import os, pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "docker.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1] == "info":
    sys.exit(1 if (here / "not-running").exists() else 0)
(here / "compose-data-dir").write_text(os.environ.get("SIGNOZ_DATA_DIR", ""))
if (here / "compose-fails").exists():
    sys.stderr.write("compose says no\\n")
    sys.exit(1)
if sys.argv[-2:] == ["up", "-d"]:
    (here / "up").write_text("")
if sys.argv[-1] == "down":
    (here / "up").unlink()
"""


@pytest.fixture
def stack(tmp_path):
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER.format(python=sys.executable))
    docker.chmod(0o755)
    stack_dir = tmp_path / "stack"
    stack_dir.mkdir()
    (stack_dir / "docker-compose.yml").write_text("services: {}\n")
    answers = lambda: (tmp_path / "up").exists()
    obs = SimpleNamespace(collector_up=answers, ui_up=answers, collector_port=4317, env={}, ui_url=lambda: "http://localhost:1")
    stack = SignozStack(stack_dir, obs, docker=str(docker))
    stack.collector_ready, stack.needs_first_user = answers, lambda: False
    stack.port_wait_s, stack.ready_wait_s, stack.poll_s = 0.2, 0.2, 0.01
    stack.docker_calls = lambda: (tmp_path / "docker.log").read_text().splitlines() if (tmp_path / "docker.log").exists() else []
    return stack


def test_the_stack_is_started_with_compose_and_stopped_with_its_data_kept(stack):
    compose = f"compose -f {stack.compose_file}"
    assert stack.ensure_up() is None and stack.is_up()
    assert stack.docker_calls() == ["info", f"{compose} up -d"]
    assert all((stack.dir / "data" / name).is_dir() for name in ("clickhouse", "zookeeper", "sqlite"))
    assert stack.ensure_up() is None and len(stack.docker_calls()) == 2  # already up: Docker is not asked again
    assert stack.down() is None and not stack.is_up()
    assert stack.docker_calls()[2:] == ["info", f"{compose} down"]


def test_compose_gets_the_env_file_and_the_data_folder_it_binds(stack, tmp_path):
    stack.data_dir, stack.env_file = tmp_path / "data" / "signoz", tmp_path / "private.env"
    stack.env_file.write_text("OTLP_GRPC_PORT=4317\n")
    assert stack.ensure_up() is None
    assert stack.docker_calls()[1] == f"compose -f {stack.compose_file} --env-file {stack.env_file} up -d"
    assert (tmp_path / "compose-data-dir").read_text() == str(stack.data_dir)
    assert all((stack.data_dir / name).is_dir() for name in ("clickhouse", "zookeeper", "sqlite"))
    assert not (stack.dir / "data").exists()  # nothing that changes at run time is written into the stack folder
    stack.env_file.unlink()  # without the file compose is left to read the `.env` next to the compose file
    assert stack.down() is None and stack.docker_calls()[-1] == f"compose -f {stack.compose_file} down"


def test_why_the_stack_did_not_start(stack, tmp_path, monkeypatch):
    monkeypatch.setattr("agenthub.signoz_stack.platform.system", lambda: "Linux")  # never opens Docker Desktop
    (tmp_path / "not-running").write_text("")
    assert stack.ensure_up() == "Docker is not running"
    (tmp_path / "not-running").unlink()
    (tmp_path / "compose-fails").write_text("")
    assert stack.ensure_up() == "docker compose up failed: compose says no"
    (tmp_path / "compose-fails").unlink()
    stack.compose_file.unlink()
    assert stack.ensure_up() == f"no docker-compose.yml in {stack.dir}"


def test_a_collector_that_never_answers_is_reported(stack):
    stack.obs.collector_up = lambda: False
    assert stack.ensure_up() == "the collector on port 4317 did not answer within 0.2s"


def test_a_stack_that_is_up_is_asked_whether_its_collector_takes_telemetry(stack, capsys):
    assert stack.ensure_up() is None and stack.telemetry_problem() is None
    assert "waiting" not in capsys.readouterr().out
    polls = iter([False, False, True, True])  # the schema migrations of an empty database end
    stack.collector_ready = lambda: next(polls)
    assert stack.telemetry_problem() is None
    assert "waiting for the collector to take telemetry" in capsys.readouterr().out
    stack.collector_ready = lambda: False
    assert stack.telemetry_problem() == "the collector took no telemetry within 0.2s"
    stack.needs_first_user = lambda: True  # known at once: nothing to wait for
    stack.ready_wait_s = 60
    assert stack.telemetry_problem() == "SigNoz takes no telemetry before its first user exists: create the admin user at http://localhost:1"


def test_what_the_stack_asks_the_collector_and_signoz(tmp_path):
    class ClosesAtOnce(socketserver.BaseRequestHandler):  # Docker's port forward before the collector listens
        def handle(self):
            pass

    class Answers(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/api/v1/version":
                return self.send_error(404)  # the collector's answer to a GET on its OTLP port
            body = b'{"version": "v0.129.0", "setupCompleted": %s}' % self.server.setup_completed
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    obs = SimpleNamespace(env={}, ui_url=lambda: f"http://127.0.0.1:{obs.env['OTLP_HTTP_PORT']}")
    stack = SignozStack(tmp_path, obs)
    for handler, ready, setup_completed, first_user in ((ClosesAtOnce, False, b"", False), (Answers, True, b"false", True), (Answers, True, b"true", False)):
        with socketserver.TCPServer(("127.0.0.1", 0), handler) as server:
            server.setup_completed = setup_completed
            threading.Thread(target=server.serve_forever, daemon=True).start()
            obs.env["OTLP_HTTP_PORT"] = str(server.server_address[1])
            assert stack.collector_ready() is ready and stack.needs_first_user() is first_user
            server.shutdown()
    assert not stack.collector_ready() and not stack.needs_first_user()  # nothing listens on that port any more


def test_a_missing_docker_is_reported(stack):
    stack.docker = "no-such-docker-command"
    assert stack.ensure_up() == "docker is not installed" and stack.down() == "docker is not installed"
