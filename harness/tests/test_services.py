"""The services of a project (harness.yaml `services`, spec 6.4): started before a step, shared by
the runs that use them, stopped when no run needs them, and a pause for the human when one stays down.

The service is fake_service.py: up while its marker file exists. The first tests drive
`harness.services` alone; the last ones run the orchestrator against the fake `claude` in a scratch
harness root with the real feature-v1 workflow, as test_e2e.py does.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness.config import ConfigError, Service, load_manifest
from harness.naming import read_frontmatter
from harness.orchestrator import Orchestrator, pending_question
from harness.paths import Layout
from harness.services import ServiceDown, Services, _identity
from harness.state import State

HARNESS_ROOT = Path(__file__).resolve().parents[2]
FAKE = Path(__file__).resolve().parent / "fake_claude.py"
FAKE_SERVICE = Path(__file__).resolve().parent / "fake_service.py"


def _service(tmp_path: Path, ready_timeout: float = 10) -> Service:
    """The fake service `db`: its marker is tmp_path/up, and tmp_path/broken makes its start fail."""
    marker, broken = tmp_path / "up", tmp_path / "broken"
    return Service(name="db", start=f"{sys.executable} {FAKE_SERVICE} {marker} {broken}", check=f"test -f {marker}", ready_timeout=ready_timeout)


def _wait_gone(path: Path, seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    return not path.exists()


@pytest.fixture
def bystander():
    """A live process that is not this one: stands in for another harness process using a service."""
    proc = subprocess.Popen(["sleep", "60"])
    yield proc
    proc.kill()
    proc.wait()


# ---------------------------------------------------------------- harness.services alone
def test_a_service_that_is_down_is_started_and_stopped_at_release(tmp_path):
    # Constraint: a service runs only while a harness process needs it.
    # Input: the service is down; one harness process ensures it, ensures it again, then releases it
    # Expected output: the first ensure starts it and records its process with this process as its user; the
    #                  second starts nothing; the release stops it and removes the record
    folder, service = tmp_path / "services", _service(tmp_path)
    services = Services(folder, [service], holder="feat_1")
    [line] = services.ensure()
    assert line.startswith("service db: started (pid ")
    assert (tmp_path / "up").exists()
    record = json.loads((folder / "db.json").read_text())
    assert _identity(record["pid"]) == record["started"]
    assert [(u["pid"], u["holder"]) for u in record["users"]] == [(os.getpid(), "feat_1")]
    assert services.ensure() == []
    assert services.release() == ["service db: stopped"]
    assert not (tmp_path / "up").exists()
    assert _identity(record["pid"]) is None
    assert not (folder / "db.json").exists()
    assert services.release() == []


def test_a_service_the_harness_did_not_start_is_used_and_left_running(tmp_path):
    # Constraint: a service that answers without a process of the harness (the human's own tunnel, a local
    #             database) is never stopped by a run.
    # Input: the service is already up, started outside the harness; a harness process ensures and releases it
    # Expected output: nothing is started, nothing is recorded, and the service is still up after the release
    folder, service = tmp_path / "services", _service(tmp_path)
    own = subprocess.Popen([sys.executable, str(FAKE_SERVICE), str(tmp_path / "up")])
    try:
        while not (tmp_path / "up").exists():
            time.sleep(0.05)
        services = Services(folder, [service], holder="feat_1")
        assert services.ensure() == []
        assert not (folder / "db.json").exists()
        assert services.release() == []
        assert (tmp_path / "up").exists() and own.poll() is None
    finally:
        own.terminate()
        own.wait()


def test_a_shared_service_is_stopped_by_the_last_run_that_leaves(tmp_path, bystander):
    # Constraint: several runs share one service; a run that ends does not take it from a run still working.
    # Input: one harness process starts the service; a second live process is written into its record as a
    #        user (what a second run's ensure does); the first releases; the second is gone; a third run
    #        ensures and releases
    # Expected output: the first release leaves the service up and says for whom; the third run starts nothing
    #                  (the service still answers) and its release, the last one, stops it
    folder, service = tmp_path / "services", _service(tmp_path)
    first = Services(folder, [service], holder="feat_1")
    first.ensure()
    record = json.loads((folder / "db.json").read_text())
    record["users"].append({"pid": bystander.pid, "started": _identity(bystander.pid), "holder": "other_2"})
    (folder / "db.json").write_text(json.dumps(record))
    assert first.release() == ["service db: left running for other_2"]
    assert (tmp_path / "up").exists()

    bystander.kill()
    bystander.wait()
    third = Services(folder, [service], holder="third_1")
    assert third.ensure() == []
    assert [u["holder"] for u in json.loads((folder / "db.json").read_text())["users"]] == ["third_1"]
    assert third.release() == ["service db: stopped"]
    assert _wait_gone(tmp_path / "up")


def test_a_service_that_died_is_started_again_for_every_run_that_uses_it(tmp_path, bystander):
    # Constraint: a service that stopped answering during a run is brought back before the next step, and the
    #             other runs that use it stay written into its record.
    # Input: a started service shared with a second live user; its process is killed; ensure is called again
    # Expected output: a new process is started, the record names it and keeps both users
    folder, service = tmp_path / "services", _service(tmp_path)
    services = Services(folder, [service], holder="feat_1")
    services.ensure()
    record = json.loads((folder / "db.json").read_text())
    record["users"].append({"pid": bystander.pid, "started": _identity(bystander.pid), "holder": "other_2"})
    (folder / "db.json").write_text(json.dumps(record))
    os.killpg(record["pid"], signal.SIGTERM)
    assert _wait_gone(tmp_path / "up")

    [line] = services.ensure()
    again = json.loads((folder / "db.json").read_text())
    assert line == f"service db: started (pid {again['pid']})" and again["pid"] != record["pid"]
    assert sorted(u["holder"] for u in again["users"]) == ["feat_1", "other_2"]
    assert (tmp_path / "up").exists()
    bystander.kill()
    bystander.wait()
    assert services.release() == ["service db: stopped"]


def test_a_service_that_cannot_start_is_reported_with_its_output(tmp_path):
    # Constraint: a service that stays down is an error the human can act on, and nothing is left behind.
    # Input: the start command exits 1 with a message (the server cannot be reached)
    # Expected output: ServiceDown carrying the exit code and the command's output; no record, no process
    folder, service = tmp_path / "services", _service(tmp_path)
    (tmp_path / "broken").touch()
    services = Services(folder, [service], holder="feat_1")
    with pytest.raises(ServiceDown) as down:
        services.ensure()
    assert down.value.service.name == "db"
    assert "ended with exit code 1" in down.value.detail
    assert "Connection refused" in down.value.detail
    assert not (folder / "db.json").exists()
    assert services.release() == []


def test_a_start_that_loses_the_port_to_a_service_opened_by_hand_is_no_failure(tmp_path):
    # Constraint: when something outside the harness brings the service up between a run's failed check and its
    #             own start, the start fails (the port is taken) although the service answers: the run goes on
    #             and does not treat the service as its own.
    # Input: the service is down at the check; the start command exits 1 after the service came up by other hands
    # Expected output: ensure raises nothing and starts nothing; no record; the release leaves the service up
    folder, marker = tmp_path / "services", tmp_path / "up"
    service = Service(name="db", start=f"touch {marker}; echo 'bind: Address already in use'; exit 1", check=f"test -f {marker}")
    services = Services(folder, [service], holder="feat_1")
    assert services.ensure() == []
    assert not (folder / "db.json").exists()
    assert services.release() == []
    assert marker.exists()


def test_a_service_that_never_answers_is_stopped_and_reported(tmp_path):
    # Constraint: a start command that keeps running without the service ever answering does not hold the run.
    # Input: a start command that only sleeps, a check that never passes, a ready timeout of 1 s
    # Expected output: ServiceDown after the timeout naming the failing check; the started process is gone
    folder = tmp_path / "services"
    pid_file = tmp_path / "pid"
    service = Service(name="db", start=f"echo $$ > {pid_file}; exec sleep 60", check="false", ready_timeout=1)
    with pytest.raises(ServiceDown) as down:
        Services(folder, [service], holder="feat_1").ensure()
    assert "`false` still fails 1 s after" in down.value.detail
    assert _identity(int(pid_file.read_text())) is None
    assert not (folder / "db.json").exists()


def test_the_manifest_names_services_once_and_projects_refer_to_them(tmp_path):
    # Constraint: a service is defined once in harness.yaml and shared by the projects that list it; a project
    #             cannot list a service that is not defined, and a service needs both of its commands.
    # Input: a manifest with one service and two projects (one lists it); then a project listing an unknown
    #        service; then a service without `check`
    # Expected output: the service's commands and default timeout; services per project; both mistakes refused
    manifest = tmp_path / "harness.yaml"
    manifest.write_text(
        "services:\n  db:\n    start: open-tunnel\n    check: tunnel-answers\n"
        "projects:\n  a:\n    repo: x\n    services: [db]\n  b:\n    repo: y\n"
    )
    loaded = load_manifest(Layout(tmp_path))
    assert loaded.services["db"] == Service(name="db", start="open-tunnel", check="tunnel-answers", ready_timeout=30.0)
    assert [s.name for s in loaded.services_of(loaded.project("a"))] == ["db"]
    assert loaded.services_of(loaded.project("b")) == []

    manifest.write_text("projects:\n  a:\n    repo: x\n    services: [db]\n")
    with pytest.raises(ConfigError, match="projects.a.services names db"):
        load_manifest(Layout(tmp_path))
    manifest.write_text("services:\n  db:\n    start: open-tunnel\nprojects: {}\n")
    with pytest.raises(ConfigError, match="services.db needs a `start` and a `check` command"):
        load_manifest(Layout(tmp_path))


# ---------------------------------------------------------------- a run of the orchestrator
def _git(args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A scratch harness root whose project `demo` needs the fake service `db`; its setup list fails
    without the service, so a finished step 2 shows the service was up before it."""
    seed, remote = tmp_path / "seed", tmp_path / "remote.git"
    seed.mkdir()
    (seed / "README.md").write_text("demo\n")
    _git(["init", "-q", "-b", "dev"], seed)
    _git(["add", "."], seed)
    _git(["commit", "-q", "-m", "init"], seed)
    _git(["clone", "-q", "--bare", str(seed), str(remote)], tmp_path)

    r = tmp_path / "harness"
    for d in ("tickets", "runs", "workflow_logs", "archived", "agentmds/demo", "skills/general", "skills/projects/demo", "observability"):
        (r / d).mkdir(parents=True)
    shutil.copytree(HARNESS_ROOT / "workflows" / "feature-v1", r / "workflows" / "feature-v1")
    service = _service(tmp_path)
    (r / "harness.yaml").write_text(
        "observability: off\n"
        f"services:\n  db:\n    start: {service.start}\n    check: {service.check}\n    ready_timeout: 10\n"
        f"projects:\n  demo:\n    repo: {remote}\n    default_base: dev\n    agentsmd: agentmds/demo/AGENTS.md\n"
        f"    skills: skills/projects/demo\n    services: [db]\n    setup:\n      - {service.check} && echo ok > .setup_ok\n"
    )
    (r / "agentmds" / "demo" / "AGENTS.md").write_text("# demo\n\nRun tests with `true`.\n")
    (r / "tickets" / "demo-feat.md").write_text("---\nproject: demo\nbase_branch: dev\n---\n# Demo feature\n\nDo the thing.\n")
    _git(["init", "-q"], r)
    _git(["add", "."], r)
    _git(["commit", "-q", "-m", "scratch harness"], r)

    scenario = r / "scenario.json"
    scenario.write_text(json.dumps({"triage": ["done"]}))
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", str(scenario))
    monkeypatch.setenv("HARNESS_CLAUDE_BIN", str(FAKE))
    monkeypatch.setenv("HARNESS_NO_NOTIFY", "1")
    monkeypatch.setenv("HARNESS_NO_TELEMETRY", "1")
    os.chmod(FAKE, 0o755)
    return r


def _service_up_at_each_step(monkeypatch, marker: Path) -> dict[str, bool]:
    """Record, for every step session the orchestrator launches, whether the service was up at that moment."""
    import harness.orchestrator as orch_mod

    seen: dict[str, bool] = {}
    launch = orch_mod.run_step

    def recording(**kwargs):
        seen[kwargs["env"]["HARNESS_STEP"]] = marker.exists()
        return launch(**kwargs)

    monkeypatch.setattr(orch_mod, "run_step", recording)
    return seen


def _start(root: Path) -> State:
    layout = Layout(root)
    orch = Orchestrator.start(layout, "feature-v1", "demo-feat", {"on_question": "pause"}, quiet=True)
    if orch.state.status == "running":
        orch.run()
    return State.load(layout.state_file("demo-feat_1"))


def _answer_and_resume(root: Path, monkeypatch, st: State) -> State:
    """Record an answer in the pending decision file, release it when it is a gate, and resume the run."""
    decision = root / st["pending_chat"]["decision_file"]
    question, _ = decision.read_text().split("## Answer")
    decision.write_text(question.replace("answered: false", "answered: true") + "## Answer\n\nFixed, continue.\n")
    monkeypatch.setenv("HARNESS_GATE_RELEASE", decision.name)
    layout = Layout(root)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    return State.load(layout.state_file("demo-feat_1"))


def test_a_run_starts_its_projects_service_and_stops_it_when_its_process_ends(root, monkeypatch, capsys):
    # Constraint: the orchestrator brings a project's services up before the setup list and before every step,
    #             and stops them when the run's process ends, here at the pause of GATE 1.
    # Input: the service is down when the run starts; the run goes up to GATE 1
    # Expected output: paused at step 7; the setup list, which needs the service, passed; the service was up
    #                  when steps 4, 5 and 6 were launched; it is down again after the run and nothing is recorded
    marker = root.parent / "up"
    seen = _service_up_at_each_step(monkeypatch, marker)
    st = _start(root)
    assert (st.status, st.current) == ("paused", "7"), st.get("error")
    assert (root / "worktrees" / "demo" / "demo-feat_1" / ".setup_ok").exists()
    assert seen == {"4": True, "5": True, "6": True}
    assert not marker.exists()
    assert not (root / "services" / "db.json").exists()
    out = capsys.readouterr().out
    assert out.count("service db: started (pid ") == 1 and out.count("service db: stopped") == 1


def test_a_service_that_stays_down_pauses_the_run_before_the_step_and_resume_goes_on_with_that_step(root, monkeypatch):
    # Constraint: a step never starts without the services it needs: when one stays down the run pauses for the
    #             human before the step, and after the human's answer the same step runs as its first execution.
    # Input: the run pauses at GATE 1 with the service stopped; the service is then made unable to start and
    #        the gate is released; later the service is repaired, the answer recorded and the run resumed
    # Expected output: after the first resume the run is paused at step 8 on a `service` question holding the
    #                  start command's output, with no execution of step 8; after the second resume step 8 has
    #                  run once under its first output name, the run reaches GATE 2 and the service is down again
    marker, broken = root.parent / "up", root.parent / "broken"
    st = _start(root)
    assert (st.status, st.current) == ("paused", "7"), st.get("error")

    broken.touch()
    st = _answer_and_resume(root, monkeypatch, st)
    assert (st.status, st.current) == ("paused", "8"), st.get("error")
    assert st.execution_count("8") == 0
    pending = pending_question(Layout(root), "demo-feat_1")
    assert (pending["kind"], pending["step"], pending["reason"]) == ("service", "8", "service db is down")
    decision = Path(pending["decision_file"])
    assert (read_frontmatter(decision)["kind"], read_frontmatter(decision)["answered"]) == ("service", False)
    assert "Connection refused" in decision.read_text() and "so step 8 did not start" in decision.read_text()
    assert "before step 8" in pending["chat_prompt"] and "${" not in pending["chat_prompt"]

    broken.unlink()
    seen = _service_up_at_each_step(monkeypatch, marker)
    st = _answer_and_resume(root, monkeypatch, st)
    assert (st.status, st.current) == ("paused", "19"), st.get("error")
    assert [e["k"] for e in st.executions_of("8")] == [1]
    run_dir = root / "runs" / "demo-feat_1"
    assert (run_dir / "testing_demo-feat_1.md").exists() and not (run_dir / "testing_demo-feat_1_v2.md").exists()
    assert seen["8"] is True and all(seen.values())
    assert not marker.exists()
    assert f"runs/demo-feat_1/{decision.name}" in (root / "workflow_logs" / "demo-feat_1.log").read_text()


def test_a_service_down_at_the_start_pauses_the_run_before_the_setup_list(root, monkeypatch):
    # Constraint: the setup list of a new worktree runs only once the project's services are up.
    # Input: the service cannot start when the run begins; then it is repaired, the answer recorded, the run resumed
    # Expected output: paused at step 2 on a `service` question with the setup list not run; after the resume
    #                  the setup list has passed, in one new execution of step 2, and the run is at GATE 1
    broken = root.parent / "broken"
    broken.touch()
    st = _start(root)
    assert (st.status, st.current) == ("paused", "2"), st.get("error")
    assert st["pending_chat"]["kind"] == "service"
    worktree = root / "worktrees" / "demo" / "demo-feat_1"
    assert worktree.is_dir() and not (worktree / ".setup_ok").exists()

    broken.unlink()
    st = _answer_and_resume(root, monkeypatch, st)
    assert (st.status, st.current) == ("paused", "7"), st.get("error")
    assert (worktree / ".setup_ok").exists()
    assert [len(e.get("setup") or []) for e in st.executions_of("2")] == [0, 1]
    assert not (root.parent / "up").exists()


def test_the_service_is_released_while_a_run_waits_for_the_usage_limit(root, monkeypatch):
    # Constraint: a run that sleeps until the account's usage limit resets does not keep its services up.
    # Input: step 4 hits the usage limit on its first attempt; the sleep is replaced by a recorder
    # Expected output: the service is down during the wait and up again when step 4 continues its session
    import harness.orchestrator as orch_mod

    marker = root.parent / "up"
    up_during_wait = []
    monkeypatch.setattr(orch_mod, "_sleep_until", lambda until: up_during_wait.append(marker.exists()))
    (root / "scenario.json").write_text(json.dumps({"triage": ["done"], "faults": {"4": ["rate_limit"]}}))
    launches = []
    launch = orch_mod.run_step

    def recording(**kwargs):
        launches.append((kwargs["env"]["HARNESS_STEP"], marker.exists()))
        return launch(**kwargs)

    monkeypatch.setattr(orch_mod, "run_step", recording)
    st = _start(root)
    assert (st.status, st.current) == ("paused", "7"), st.get("error")
    assert up_during_wait == [False]
    assert launches[:2] == [("4", True), ("4", True)]
    assert not marker.exists()
