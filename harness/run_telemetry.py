"""A run's trace, built from its state.json alone (spec 5.6).

`spans_of` is the only place that decides what a span is; the orchestrator (during a run) and
`agenthub-harness obs send` (afterwards) both go through it, so a run sent twice gives the same
spans with the same ids. Reads the state dict only, never writes it.

One trace per run. Its root is the zero-length `started` event; every other span is a child of it,
except the setup commands and usage-limit waits, which are children of their execution. No span
covers the whole run: it would end only when the run does, and change after every `resume`.

A state written before the run events, the question waits, the usage-limit waits and the setup
timings were recorded gives its executions, its gate visits, the `started` event and its final
event, and nothing else.
"""

from __future__ import annotations

import calendar
from collections.abc import Collection

from . import otlp
from .otlp import Span
from .state import parse_iso

SERVICE = "agenthub-harness"

SPAN_ATTRIBUTES = frozenset(
    {
        "harness.kind", "harness.duration_s",
        # execution
        "harness.status", "harness.outcome", "harness.cost_usd", "harness.num_turns", "harness.commits",
        "session.id", "harness.waited_s", "harness.active_s", "harness.stopped_s",
        # setup command
        "harness.command", "harness.exit_code",
        # waits
        "harness.wait", "harness.question_kind", "harness.reason",
        # run event
        "harness.event", "harness.error", "harness.cause",
    }
)


def trace_of(state: dict) -> str:
    return otlp.trace_id(state["run_id"], state["started"])


def _ns(iso: str) -> int:
    """Unix time in nanoseconds, exact: a float timestamp would round the last digits."""
    t = parse_iso(iso)
    return calendar.timegm(t.utctimetuple()) * 1_000_000_000 + t.microsecond * 1000


def _run_resource(state: dict) -> dict[str, str]:
    return {
        "service.name": SERVICE,
        "app": "agenthub",
        "run_id": state["run_id"],
        "feature": str(state.get("feature", "")),
        "run_n": str(state.get("n", "")),
        "workflow": str(state.get("workflow", "")),
        "project": str(state.get("project", "")),
    }


def _execution_resource(run: dict[str, str], exe: dict) -> dict[str, str]:
    res = {**run, "step": str(exe["step"])}
    if exe.get("skill"):
        res["skill"] = str(exe["skill"])
    res["iteration"] = str(exe.get("iteration", ""))
    res["execution"] = str(exe.get("k", ""))
    return res


def _timed(key: str, name: str, start: str, end: str, resource: dict, attrs: dict, **kw) -> Span:
    start_ns, end_ns = _ns(start), _ns(end)
    return Span(
        key=key,
        name=name,
        start_ns=start_ns,
        end_ns=end_ns,
        resource=resource,
        attrs={"harness.duration_s": (end_ns - start_ns) / 1e9, **{k: v for k, v in attrs.items() if v is not None}},
        **kw,
    )


def _settled(state: dict, exe: dict) -> bool:
    """False while `resume` may still continue this execution in its own session, with a later end and a higher cost.

    True once that cannot happen: the execution did not stop unfinished, it cannot be continued, the step
    started over (it is then no longer the step's last execution), or the run ended for good.
    """
    if exe.get("status") not in ("failed", "interrupted") or not exe.get("session_id"):
        return True
    if exe.get("continuable") is False or state.get("status") in ("done", "blocked"):
        return True
    last = [e for e in state.get("executions") or [] if e.get("step") == exe.get("step")][-1]
    return last is not exe


def _final_event_of_old_state(state: dict, run: dict[str, str]) -> list[Span]:
    """A state written before run events were recorded: its final status is all there is."""
    status, ended = state.get("status"), state.get("ended")
    if status not in ("done", "failed", "blocked") or not ended:
        return []
    event = "done" if status == "done" else "failed"
    attrs = {"harness.kind": "run_event", "harness.event": event, "harness.status": status, "harness.error": state.get("error")}
    return [_timed("event:final", f"run {event}", ended, ended, run, attrs, parent="run", error=event == "failed")]


def _run_events(state: dict, run: dict[str, str]) -> list[Span]:
    started = state["started"]
    started_span = _timed("run", "run started", started, started, run, {"harness.kind": "run_event", "harness.event": "started"})
    events = state.get("events")
    if events is None:
        return [started_span, *_final_event_of_old_state(state, run)]
    spans = [started_span]
    for i, ev in enumerate(events):
        if ev.get("event") == "started" or not ev.get("at"):
            continue
        attrs = {
            "harness.kind": "run_event",
            "harness.event": ev["event"],
            "harness.status": ev.get("status"),
            "harness.error": ev.get("error"),
            "harness.cause": ev.get("cause"),
        }
        resource = {**run, "step": str(ev["step"])} if ev.get("step") else run
        spans.append(_timed(f"event:{i}", f"run {ev['event']}", ev["at"], ev["at"], resource, attrs, parent="run", error=ev["event"] == "failed"))
    return spans


def _stop_cause(event: dict) -> str | None:
    if event.get("event") == "failed":
        return "failed"
    if event.get("event") == "paused" and event.get("cause") == "interrupted":
        return "interrupted"
    return None


def _stops(state: dict, run: dict[str, str]) -> list[Span]:
    """From a failed or interrupted run to the `resumed` event right after it: counted as human wait."""
    events = state.get("events") or []
    spans = []
    for i, (ev, nxt) in enumerate(zip(events, events[1:])):
        cause = _stop_cause(ev)
        if cause is None or nxt.get("event") != "resumed":
            continue
        resource = {**run, "step": str(ev["step"])} if ev.get("step") else run
        attrs = {"harness.kind": "stopped", "harness.wait": "human", "harness.cause": cause}
        spans.append(_timed(f"stopped:{i}", "run stopped", ev["at"], nxt["at"], resource, attrs, parent="run"))
    return spans


def _execution(state: dict, run: dict[str, str], exe: dict, has_events: bool) -> list[Span]:
    resource = _execution_resource(run, exe)
    key = f"exe:{exe['step']}:{exe.get('k')}"
    duration = (_ns(exe["ended"]) - _ns(exe["started"])) / 1e9
    waited = float(exe.get("waited_s") or 0)
    attrs = {
        "harness.kind": "execution",
        "harness.status": exe.get("status"),
        "harness.outcome": exe.get("outcome"),
        # always a double, also when state.json holds a whole number, so the dashboards sum one type
        "harness.cost_usd": None if exe.get("cost_usd") is None else float(exe["cost_usd"]),
        "harness.num_turns": exe.get("num_turns"),
        "harness.commits": exe.get("commits"),
        "session.id": exe.get("session_id"),
        "harness.waited_s": waited,
        "harness.active_s": max(duration - waited, 0.0),
        # without run events a stop for a usage limit and a stop before `resume` cannot be told apart
        "harness.stopped_s": None if has_events else waited,
    }
    name = f"step {exe['step']}" + (f" {exe['skill']}" if exe.get("skill") else "")
    execution_span = _timed(
        key, name, exe["started"], exe["ended"], resource, attrs,
        parent="run", error=exe.get("status") in ("failed", "interrupted"), settled=_settled(state, exe),
    )
    return [execution_span, *_setup_spans(exe, resource, key), *_limit_wait_spans(exe, resource, key)]


def _setup_spans(exe: dict, resource: dict[str, str], parent_key: str) -> list[Span]:
    # state.json keeps a start and a duration for a setup command, not an end
    spans = []
    for i, cmd in enumerate(exe.get("setup") or []):
        start_ns = _ns(cmd["started"])
        exit_code = int(cmd.get("exit_code", 0))
        spans.append(
            Span(
                key=f"setup:{exe['step']}:{exe.get('k')}:{i}",
                name=f"setup {cmd.get('command', '')}",
                start_ns=start_ns,
                end_ns=start_ns + int(float(cmd.get("duration_s") or 0) * 1e9),
                resource=resource,
                attrs={
                    "harness.kind": "setup_command",
                    "harness.duration_s": float(cmd.get("duration_s") or 0),
                    "harness.command": str(cmd.get("command", "")),
                    "harness.exit_code": exit_code,
                },
                parent=parent_key,
                error=exit_code != 0,
            )
        )
    return spans


def _limit_wait_spans(exe: dict, resource: dict[str, str], parent_key: str) -> list[Span]:
    spans = []
    for i, wait in enumerate(exe.get("limit_waits") or []):
        if wait.get("started") and wait.get("ended"):
            spans.append(
                _timed(
                    f"limit:{exe['step']}:{exe.get('k')}:{i}",
                    "usage limit wait",
                    wait["started"],
                    wait["ended"],
                    resource,
                    {"harness.kind": "limit_wait", "harness.wait": "limit"},
                    parent=parent_key,
                )
            )
    return spans


def _gate_waits(state: dict, run: dict[str, str]) -> list[Span]:
    spans = []
    for step, visits in (state.get("gates") or {}).items():
        for i, visit in enumerate(visits):
            if visit.get("reached") and visit.get("released"):
                spans.append(
                    _timed(
                        f"gate:{step}:{i}",
                        f"gate {step}",
                        visit["reached"],
                        visit["released"],
                        {**run, "step": str(step)},
                        {"harness.kind": "gate", "harness.wait": "human"},
                        parent="run",
                    )
                )
    return spans


def _question_waits(state: dict, run: dict[str, str]) -> list[Span]:
    spans = []
    for i, q in enumerate(state.get("questions") or []):
        if q.get("asked") and q.get("released"):
            attrs = {"harness.kind": "question", "harness.wait": "human", "harness.question_kind": q.get("kind"), "harness.reason": q.get("reason")}
            spans.append(
                _timed(
                    f"question:{i}",
                    f"question at step {q.get('step')}",
                    q["asked"],
                    q["released"],
                    {**run, "step": str(q.get("step"))},
                    attrs,
                    parent="run",
                )
            )
    return spans


def spans_of(state: dict) -> list[Span]:
    """Every span the state can prove: whatever has ended. A missing record of the newer kinds gives no span."""
    run = _run_resource(state)
    gates = state.get("gates") or {}
    has_events = state.get("events") is not None
    spans = _run_events(state, run)
    for exe in state.get("executions") or []:
        if not exe.get("ended") or not exe.get("started"):
            continue
        if exe.get("k") == 0 and str(exe.get("step")) in gates:
            continue  # repeats the first visit of its gate, which `gates` already holds
        spans.extend(_execution(state, run, exe, has_events))
    spans.extend(_gate_waits(state, run))
    spans.extend(_question_waits(state, run))
    spans.extend(_stops(state, run))
    return spans


def send(state: dict, url: str, *, skip: Collection[str] = (), settled_only: bool = False, timeout: float = 10.0) -> list[str]:
    """Post the run's spans in one request; returns the keys sent, [] without a request when none is left.

    Raises otlp.SendError when the collector does not take them.
    """
    spans = [s for s in spans_of(state) if s.key not in skip and (s.settled or not settled_only)]
    if not spans:
        return []
    otlp.post(url, otlp.body(trace_of(state), spans), timeout)
    return [s.key for s in spans]
