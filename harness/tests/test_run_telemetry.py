"""A run's trace built from state.json (run_telemetry), its OTLP body (otlp) and `agenthub-harness obs send`.

Every state here is written by hand: a real state file holds paths of the machine it ran on.
"""

import copy
import json
import socket
from pathlib import Path

import pytest

from harness import cli, otlp
from harness.otlp import SendError
from harness.run_telemetry import SPAN_ATTRIBUTES, send, spans_of, trace_of
from harness.state import State, parse_iso
from harness.tests.otlp_receiver import OtlpReceiver

DAY = "2026-12-01T"


def _ns(t: str) -> int:
    """Nanoseconds of a time of day on DAY ("10:00:00") or of a whole state time."""
    return int(parse_iso(t if "T" in t else f"{DAY}{t}Z").timestamp()) * 1_000_000_000


def _exe(step, k, start, end, status="done", **extra) -> dict:
    return {"step": step, "skill": extra.pop("skill", None), "iteration": 1, "k": k, "started": f"{DAY}{start}Z",
            "ended": f"{DAY}{end}Z" if end else None, "status": status, "outcome": extra.pop("outcome", "written"),
            "cost_usd": extra.pop("cost_usd", None), "commits": extra.pop("commits", None), **extra}


def _old_state() -> dict:
    """A finished run as state.json held it before run events, waits and setup timings were recorded."""
    return {
        "run_id": "demo-feat_1", "workflow": "feature-v1", "feature": "demo-feat", "n": 1, "project": "demo",
        "status": "done", "started": f"{DAY}10:00:00Z", "ended": f"{DAY}12:00:00Z", "error": None,
        "telemetry": {"active": False, "since_step": None, "reason": "collector on port 4317 not answering"},
        "executions": [
            _exe("2", 1, "10:00:00", "10:00:20", outcome="worktree ready"),
            _exe("4", 1, "10:00:21", "10:10:21", skill="build-context", outcome="reproduced", cost_usd=1.25,
                 num_turns=30, session_id="s-4-1"),
            _exe("7", 0, "10:20:00", "10:50:00", skill="plan", outcome="chat: GATE 1"),
            _exe("9", 1, "10:50:01", "11:30:01", skill="build-plan", outcome="1 commit(s)", cost_usd=3.5, num_turns=80,
                 commits=1, session_id="s-9-1", waited_s=600.0, attempts=2),
            _exe("18", 1, "11:40:00", "11:40:00", outcome="written"),
            _exe("18b", 1, "11:40:00", "11:40:02", outcome="pushed origin/demo-feat_1 at abc1234"),
        ],
        "gates": {
            "7": [{"reached": f"{DAY}10:20:00Z", "released": f"{DAY}10:50:00Z", "after_execution": 2},
                  {"reached": f"{DAY}10:55:00Z", "released": f"{DAY}11:00:00Z", "after_execution": 3},
                  {"reached": f"{DAY}11:05:00Z", "released": f"{DAY}11:10:00Z", "after_execution": 3}],
            "19": [{"reached": f"{DAY}11:40:03Z", "released": f"{DAY}12:00:00Z", "after_execution": 6}],
        },
    }


def _new_state() -> dict:
    """The same run as this change records it: run events, a question wait, a usage-limit wait, setup timings."""
    s = _old_state()
    s["executions"][0]["setup"] = [
        {"command": "uv sync", "started": f"{DAY}10:00:05Z", "duration_s": 12.345, "exit_code": 0},
        {"command": "false", "started": f"{DAY}10:00:18Z", "duration_s": 0.004, "exit_code": 1},
    ]
    s["executions"][3]["limit_waits"] = [{"started": f"{DAY}11:00:01Z", "ended": f"{DAY}11:05:01Z", "until": f"{DAY}11:05:00Z"}]
    s["questions"] = [{"step": "4", "kind": "question", "reason": "build-context: not_reproduced",
                       "decision_file": "runs/demo-feat_1/decision_demo-feat_1_v1.md",
                       "asked": f"{DAY}10:05:00Z", "released": f"{DAY}10:08:00Z"}]
    s["events"] = [
        {"event": "started", "at": f"{DAY}10:00:00Z", "step": None},
        {"event": "paused", "at": f"{DAY}10:05:00Z", "step": "4", "cause": "question"},
        {"event": "resumed", "at": f"{DAY}10:08:00Z", "step": "4"},
        {"event": "failed", "at": f"{DAY}11:15:01Z", "step": "9", "status": "failed", "error": "step 9 failed (exit 1)"},
        {"event": "resumed", "at": f"{DAY}11:20:01Z", "step": "9"},
        {"event": "done", "at": f"{DAY}12:00:00Z", "step": "19"},
    ]
    return s


def _by_kind(spans, kind):
    return [s for s in spans if s.attrs["harness.kind"] == kind]


def test_each_execution_gives_one_span_with_the_times_and_values_of_state_json():
    # Constraint: AC1, AC2: one span per execution, in the run's trace, from its `started` to its `ended`, with the
    #             run and step attributes, status and outcome; cost, turns, commits and session id where state.json
    #             has them, and none where it has none.
    # Input: a finished run's state: steps 2, 4, 9 (two attempts, 600 s waited), 18, 18b and the k 0 execution of GATE 1
    # Expected output: one execution span per execution but step 7's, each with its state times and attributes; step
    #                  4 and 9 carry cost, turns, session id (9 also commits); step 2 carries none of them; step 9's
    #                  active time is its duration less the 600 s; every span but the root is a child of the root
    state = _old_state()
    spans = spans_of(state)
    executions = {(s.resource["step"], s.resource["execution"]): s for s in _by_kind(spans, "execution")}
    assert sorted(executions) == [("18", "1"), ("18b", "1"), ("2", "1"), ("4", "1"), ("9", "1")]
    for exe in state["executions"]:
        if exe["k"] == 0:
            continue
        span = executions[(exe["step"], str(exe["k"]))]
        assert (span.start_ns, span.end_ns) == (_ns(exe["started"]), _ns(exe["ended"]))
        assert span.resource["service.name"] == "agenthub-harness"
        assert {k: span.resource[k] for k in ("run_id", "feature", "project", "workflow", "step", "iteration", "execution")} == {
            "run_id": "demo-feat_1", "feature": "demo-feat", "project": "demo", "workflow": "feature-v1",
            "step": exe["step"], "iteration": "1", "execution": str(exe["k"])}
        assert (span.attrs["harness.status"], span.attrs["harness.outcome"]) == (exe["status"], exe["outcome"])
        assert span.parent == "run"
    build = executions[("9", "1")]
    assert build.resource["skill"] == "build-plan"
    assert {k: build.attrs[k] for k in ("harness.cost_usd", "harness.num_turns", "harness.commits", "session.id")} == {
        "harness.cost_usd": 3.5, "harness.num_turns": 80, "harness.commits": 1, "session.id": "s-9-1"}
    assert (build.attrs["harness.duration_s"], build.attrs["harness.waited_s"], build.attrs["harness.active_s"]) == (2400.0, 600.0, 1800.0)
    assert executions[("4", "1")].attrs["session.id"] == "s-4-1" and "harness.commits" not in executions[("4", "1")].attrs
    setup = executions[("2", "1")]
    assert not {"harness.cost_usd", "harness.num_turns", "harness.commits", "session.id"} & set(setup.attrs)
    assert "skill" not in setup.resource
    assert [s.key for s in spans if s.parent is None] == ["run"]


def test_a_gate_visit_is_one_human_wait_span_and_the_cost_adds_up_to_state_json():
    # Constraint: AC3, AC4: gate spans come from `gates`, one per visit from reached to released, marked human wait;
    #             the k 0 execution of a gate gives none; a visit not released yet gives none; the run's spans carry
    #             the cost of state.json once.
    # Input: GATE 1 reached three times and GATE 2 once; then the same state with GATE 2 not released yet
    # Expected output: three spans for GATE 1 and one for GATE 2, each naming its step, human wait, with the visit's
    #                  times; no execution span for step 7; the cost sum 4.75; without the release no GATE 2 span
    state = _old_state()
    spans = spans_of(state)
    gates = _by_kind(spans, "gate")
    assert [(s.resource["step"], s.attrs["harness.wait"]) for s in gates] == [("7", "human")] * 3 + [("19", "human")]
    assert [(s.start_ns, s.end_ns) for s in gates[:3]] == [(_ns("10:20:00"), _ns("10:50:00")), (_ns("10:55:00"), _ns("11:00:00")), (_ns("11:05:00"), _ns("11:10:00"))]
    assert not [s for s in _by_kind(spans, "execution") if s.resource["step"] == "7"]
    cost = sum(s.attrs.get("harness.cost_usd", 0) for s in spans)
    assert cost == pytest.approx(sum(e["cost_usd"] or 0 for e in state["executions"])) == pytest.approx(4.75)
    open_gate = copy.deepcopy(state)
    open_gate["gates"]["19"][0]["released"] = None
    open_gate.update(status="paused", ended=None)
    assert [s.resource["step"] for s in _by_kind(spans_of(open_gate), "gate")] == ["7", "7", "7"]


def test_a_state_written_before_this_change_gives_executions_gates_and_its_two_run_events():
    # Constraint: AC14: a state file without the new records is read without an error and gives its executions, gate
    #             visits, the started event and the final event, and nothing for what it does not hold.
    # Input: the old-format state of a done run; the same state ended failed
    # Expected output: kinds run_event, execution and gate only; the events started at the run's start and done at
    #                  its end; executions carry `harness.stopped_s` (waits of unknown kind); failed gives the event
    #                  failed with the status and the error, marked as an error
    spans = spans_of(_old_state())
    assert {s.attrs["harness.kind"] for s in spans} == {"run_event", "execution", "gate"}
    events = [(s.key, s.attrs["harness.event"], s.start_ns) for s in _by_kind(spans, "run_event")]
    assert events == [("run", "started", _ns("10:00:00")), ("event:final", "done", _ns("12:00:00"))]
    assert all(s.start_ns == s.end_ns for s in _by_kind(spans, "run_event"))
    assert _by_kind(spans, "execution")[2].attrs["harness.stopped_s"] == 600.0
    failed = {**_old_state(), "status": "failed", "error": "step 9 failed (exit 1)"}
    [final] = [s for s in spans_of(failed) if s.key == "event:final"]
    assert (final.attrs["harness.event"], final.attrs["harness.status"], final.attrs["harness.error"], final.error) == (
        "failed", "failed", "step 9 failed (exit 1)", True)


def test_the_records_of_this_change_give_question_limit_setup_event_and_stop_spans():
    # Constraint: AC5 to AC9 as spans: a question wait from asked to released, marked human wait; a usage-limit wait
    #             under its execution with no cost; one span per setup command under its step 2 execution, a failed one
    #             with its exit code and none after it; one span per run event at its time; the time from a failure to
    #             the next resume as a human wait. Every attribute is one SPAN_ATTRIBUTES names.
    # Input: the new-format state: a question at step 4, a 5-minute limit wait in step 9, setup `uv sync` then
    #        `false`, events started, paused, resumed, failed, resumed, done
    # Expected output: the spans and attributes listed above; executions carry no `harness.stopped_s`
    spans = spans_of(_new_state())
    [question] = _by_kind(spans, "question")
    assert (question.start_ns, question.end_ns, question.attrs["harness.wait"], question.attrs["harness.question_kind"]) == (
        _ns("10:05:00"), _ns("10:08:00"), "human", "question")
    assert question.resource["step"] == "4"
    [limit] = _by_kind(spans, "limit_wait")
    assert (limit.start_ns, limit.end_ns, limit.parent, limit.attrs["harness.wait"]) == (_ns("11:00:01"), _ns("11:05:01"), "exe:9:1", "limit")
    assert "harness.cost_usd" not in limit.attrs and limit.resource["execution"] == "1"
    setup = _by_kind(spans, "setup_command")
    assert [(s.attrs["harness.command"], s.attrs["harness.exit_code"], s.attrs["harness.duration_s"], s.error, s.parent) for s in setup] == [
        ("uv sync", 0, 12.345, False, "exe:2:1"), ("false", 1, 0.004, True, "exe:2:1")]
    assert setup[0].end_ns - setup[0].start_ns == 12_345_000_000
    events = [(s.attrs["harness.event"], s.start_ns) for s in _by_kind(spans, "run_event")]
    assert events == [("started", _ns("10:00:00")), ("paused", _ns("10:05:00")), ("resumed", _ns("10:08:00")),
                      ("failed", _ns("11:15:01")), ("resumed", _ns("11:20:01")), ("done", _ns("12:00:00"))]
    [stopped] = _by_kind(spans, "stopped")
    assert (stopped.start_ns, stopped.end_ns, stopped.attrs["harness.wait"], stopped.attrs["harness.cause"]) == (
        _ns("11:15:01"), _ns("11:20:01"), "human", "failed")
    assert not any("harness.stopped_s" in s.attrs for s in _by_kind(spans, "execution"))
    assert {a for s in spans for a in s.attrs} <= SPAN_ATTRIBUTES
    assert len({s.key for s in spans}) == len(spans)


def test_a_ctrl_c_stop_until_the_next_resume_is_one_human_wait_span():
    # Constraint: AC9, Q3: the time from an interrupted run (Ctrl-C, a `paused` event with cause `interrupted`) to the
    #             `resumed` event after it is a human wait, like the time after a failure; a pause for a question is
    #             not (its wait is the question's span).
    # Input: the new-format state with an interrupted pause of step 4 at 10:09:00 and its resume at 10:09:30 added
    #        after the question's resume
    # Expected output: two `stopped` spans: the interrupted one of step 4 from 10:09:00 to 10:09:30, human wait, then
    #                  the failure's
    state = _new_state()
    state["events"][3:3] = [
        {"event": "paused", "at": f"{DAY}10:09:00Z", "step": "4", "cause": "interrupted"},
        {"event": "resumed", "at": f"{DAY}10:09:30Z", "step": "4"},
    ]
    stopped = _by_kind(spans_of(state), "stopped")
    assert [(s.attrs["harness.cause"], s.attrs["harness.wait"], s.start_ns, s.end_ns) for s in stopped] == [
        ("interrupted", "human", _ns("10:09:00"), _ns("10:09:30")), ("failed", "human", _ns("11:15:01"), _ns("11:20:01"))]
    assert stopped[0].resource["step"] == "4"


def test_a_question_still_open_when_a_new_one_is_asked_ends_then_and_becomes_a_span():
    # Constraint: AC5: `questions` never holds two open waits; a question still open when a new one is asked ends at
    #             the new one's `asked`, so its wait is sent.
    # Input: two questions asked one after the other with no release in between
    # Expected output: the first released at the second's `asked`, the second open; one question span, from the
    #                  first's `asked` to the second's
    state = State(Path("unused.json"), {"run_id": "demo-feat_1", "started": f"{DAY}10:00:00Z", "executions": []})
    for asked in ("10:05:00", "10:20:00"):
        state.question_asked({"step": "2", "kind": "setup", "reason": "setup command failed: false",
                              "decision_file": "runs/demo-feat_1/decision_demo-feat_1_v1.md", "asked": f"{DAY}{asked}Z"})
    assert [q["released"] for q in state["questions"]] == [f"{DAY}10:20:00Z", None]
    [question] = _by_kind(spans_of(state.data), "question")
    assert (question.key, question.start_ns, question.end_ns) == ("question:0", _ns("10:05:00"), _ns("10:20:00"))


def test_a_run_has_the_same_ids_at_every_send_and_another_run_another_trace():
    # Constraint: AC13: a run sent twice is one trace with the same span ids, so it is never two traces.
    # Input: spans_of twice over the same state; a state with another run id
    # Expected output: the same trace id and the same body both times; another trace id for the other run
    first, second = _new_state(), _new_state()
    assert trace_of(first) == trace_of(second)
    assert otlp.body(trace_of(first), spans_of(first)) == otlp.body(trace_of(second), spans_of(second))
    assert trace_of({**first, "run_id": "demo-feat_2"}) != trace_of(first)


def test_a_failed_step_that_resume_can_continue_is_held_back_until_it_is_settled():
    # Constraint: plan P1: the execution `resume` would continue in its session is held back during the run (it will
    #             get a later end and a higher cost), and sent once it is settled; the command sends it as it stands.
    # Input: the run failed at step 9 with a session (a) as it stands, (b) with step 9 started over, (c) ended blocked
    # Expected output: (a) exe:9:1 not settled, every other span settled, and `send(settled_only)` leaves it out while a
    #                  plain `send` includes it; (b) and (c) settled
    state = _new_state()
    state.update(status="failed", ended=None)
    state["executions"] = state["executions"][:4]
    state["executions"][3].update(status="failed", outcome="claude exited 1")
    unsettled = [s.key for s in spans_of(state) if not s.settled]
    assert unsettled == ["exe:9:1"]
    with OtlpReceiver() as receiver:
        assert "exe:9:1" not in send(state, receiver.url, settled_only=True)
        assert "exe:9:1" in send(state, receiver.url)
    started_over = copy.deepcopy(state)
    started_over["executions"].append(_exe("9", 2, "11:31:00", None, status="running"))
    assert all(s.settled for s in spans_of(started_over))
    assert all(s.settled for s in spans_of({**state, "status": "blocked"}))


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_body_follows_the_otlp_json_rules_and_a_collector_that_does_not_take_it_raises():
    # Constraint: the request is the OTLP JSON a collector takes (checked by the receiver from the OTLP rules), posted
    #             to /v1/traces; a collector that refuses, fails or rejects spans raises SendError, with no retry.
    # Input: every span of the new-format state, posted to a receiver; then to one answering 503, one answering 200
    #        with rejected spans, and a closed port
    # Expected output: the receiver took one request with every span and no rule broken; the root has no parent, the
    #                  others a parent id; the three failures raise SendError
    state = _new_state()
    with OtlpReceiver() as receiver:
        keys = send(state, receiver.url)
        assert receiver.errors == []
        assert len(receiver.bodies) == 1 and len(receiver.spans()) == len(keys) == len(spans_of(state))
        root = [s for _, s in receiver.spans() if s["name"] == "run started"]
        assert len(root) == 1 and "parentSpanId" not in root[0]
        assert all(s.get("parentSpanId") for _, s in receiver.spans() if s["name"] != "run started")
    with OtlpReceiver(status=503) as receiver, pytest.raises(SendError, match="503"):
        send(state, receiver.url)
    with OtlpReceiver(reply={"partialSuccess": {"rejectedSpans": "2", "errorMessage": "too old"}}) as receiver:
        with pytest.raises(SendError, match="rejected 2 span"):
            send(state, receiver.url)
    with pytest.raises(SendError):
        send(state, f"http://127.0.0.1:{_closed_port()}/v1/traces", timeout=2)


# ------------------------------------------------------------ agenthub-harness obs send
def _roots(tmp_path: Path, monkeypatch, http_port: int, observability: str = "external") -> Path:
    """Code, private and data roots for the command; returns the data root's runs folder."""
    code, private, data = tmp_path / "code", tmp_path / "private", tmp_path / "data"
    for folder in (code, private, data / "runs"):
        folder.mkdir(parents=True)
    (private / "harness.yaml").write_text(f"observability: {observability}\nprojects: {{}}\n")
    (private / ".env").write_text(f"OTLP_HTTP_PORT={http_port}\n")
    for var, value in (("HARNESS_ROOT", code), ("HARNESS_PRIVATE_ROOT", private), ("HARNESS_DATA_ROOT", data)):
        monkeypatch.setenv(var, str(value))
    monkeypatch.delenv("HARNESS_NO_TELEMETRY", raising=False)
    return data / "runs"


def _write_run(runs: Path, state: dict) -> Path:
    path = runs / state["run_id"] / "state.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(state, indent=2))
    return path


def test_obs_send_sends_a_run_from_its_state_json_alone_and_the_same_ids_again(tmp_path, monkeypatch, capsys):
    # Constraint: AC11, AC13: the command sends a run from its state.json alone, with the spans spans_of gives, and a
    #             second send carries the same ids; it writes nothing.
    # Input: a run folder holding only state.json; `obs send demo-feat_1` twice against a receiver
    # Expected output: exit 0 and `sent demo-feat_1: <n> spans` each time; the receiver holds, from each send, the span
    #                  ids of every span spans_of gives; the state file is unchanged
    with OtlpReceiver() as receiver:
        runs = _roots(tmp_path, monkeypatch, receiver.port)
        state = _new_state()
        path = _write_run(runs, state)
        before = path.read_text()
        expected = sorted(otlp.span_id(trace_of(state), s.key) for s in spans_of(state))
        for _ in range(2):
            assert cli.main(["obs", "send", "demo-feat_1"]) == 0
        assert capsys.readouterr().out.splitlines() == [f"sent demo-feat_1: {len(expected)} spans"] * 2
        sent = [sorted(s["spanId"] for r in body["resourceSpans"] for s in r["scopeSpans"][0]["spans"]) for body in receiver.bodies]
        assert sent == [expected, expected]
        assert receiver.errors == []
        assert path.read_text() == before


def test_obs_send_all_sends_every_run_and_names_the_ones_it_could_not_send(tmp_path, monkeypatch, capsys):
    # Constraint: AC12: `--all` sends every run of the data root, prints how many it sent and names each one it could
    #             not send; one unreadable state does not stop the others.
    # Input: two run folders, one with a valid state.json and one whose state.json is not JSON; `obs send --all`
    # Expected output: exit 1; a `could not send broken-feat_1: …` line, then `sent 1 of 2 runs · not sent:
    #                  broken-feat_1`; the receiver holds the spans of the valid run only
    with OtlpReceiver() as receiver:
        runs = _roots(tmp_path, monkeypatch, receiver.port)
        state = _new_state()
        _write_run(runs, state)
        broken = runs / "broken-feat_1" / "state.json"
        broken.parent.mkdir()
        broken.write_text("{ not json")
        assert cli.main(["obs", "send", "--all"]) == 1
        out = capsys.readouterr().out.splitlines()
        assert out[0].startswith("could not send broken-feat_1: ")
        assert out[1:] == ["sent 1 of 2 runs · not sent: broken-feat_1"]
        assert len(receiver.spans()) == len(spans_of(state))


@pytest.mark.parametrize(
    "argv, setting, exit_code, said",
    [
        (["obs", "send"], None, 2, "obs send <run-id> | obs send --all"),
        (["obs", "send", "demo-feat_1", "--all"], None, 2, "obs send <run-id> | obs send --all"),
        (["obs", "status", "demo-feat_1"], None, 2, "takes no run id"),
        (["obs", "send", "demo-feat_1"], "no-telemetry", 1, "nothing sent: HARNESS_NO_TELEMETRY=1 is set"),
        (["obs", "send", "--all"], "off", 1, "nothing sent: observability is off in harness.yaml"),
    ],
)
def test_obs_send_refuses_a_wrong_call_and_sends_nothing_when_telemetry_is_off(tmp_path, monkeypatch, capsys, argv, setting, exit_code, said):
    # Constraint: the command takes exactly one of a run id and --all, and sends nothing when telemetry is off for the
    #             harness (`observability: off`) or for the process (HARNESS_NO_TELEMETRY=1).
    # Input: a run folder and a receiver; (a) no run id, (b) a run id and --all, (c) a run id given to `obs status`,
    #        (d) HARNESS_NO_TELEMETRY=1, (e) observability off
    # Expected output: the exit code and the message of each case; nothing reaches the receiver
    with OtlpReceiver() as receiver:
        runs = _roots(tmp_path, monkeypatch, receiver.port, observability="off" if setting == "off" else "external")
        _write_run(runs, _new_state())
        if setting == "no-telemetry":
            monkeypatch.setenv("HARNESS_NO_TELEMETRY", "1")
        assert cli.main(argv) == exit_code
        captured = capsys.readouterr()
        assert said in captured.out + captured.err
        assert receiver.bodies == []


@pytest.mark.parametrize(
    "break_it, problem",
    [
        (lambda s: s.update(traceId="q7o3XXl9Rk2bHvE0nYlq1A=="), "traceId"),
        (lambda s: s.update(startTimeUnixNano=int(s["startTimeUnixNano"])), "decimal strings"),
        (lambda s: s.update(kind="SPAN_KIND_INTERNAL"), "integer enum"),
        (lambda s: s["attributes"][0]["value"].update(intValue="1"), "exactly one"),
        (lambda s: s.update(parent_span_id="00"), "unknown keys"),
    ],
    ids=["base64 id", "integer time", "enum by name", "two values", "snake_case key"],
)
def test_the_receiver_rejects_a_body_that_breaks_a_wire_rule(break_it, problem):
    # Constraint: the receiver's check is the tests' stand-in for a real collector, so it must refuse what one refuses.
    # Input: a valid body of one span, broken in one way per case
    # Expected output: the valid body passes; each broken one gives a problem naming the rule
    from harness.tests.otlp_receiver import check

    body = otlp.body(trace_of(_old_state()), spans_of(_old_state())[:1])
    assert check(body) == []
    break_it(body["resourceSpans"][0]["scopeSpans"][0]["spans"][0])
    assert any(problem in p for p in check(body)), check(body)
