"""End-to-end runs of the orchestrator against a fake `claude` and a local git project.

No API calls, no Docker, no notifications. Each test builds a scratch harness root with the
real feature-v1 workflow copied in. Most tests answer gates and questions in the terminal chat
(`on_question: chat`, CHAT); the tests of the AgentHub flow pause, record the answer in the
decision file and release gates with HARNESS_GATE_RELEASE.
"""

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from harness import cli
from harness.config import load_workflow
from harness.mcp_processes import TAG_VAR
from harness.naming import highest_version, read_frontmatter
from harness.orchestrator import Orchestrator, pending_question
from harness.otlp import span_id
from harness.paths import Layout
from harness.render import render
from harness.run_telemetry import spans_of, trace_of
from harness.state import State, parse_iso
from harness.tests.otlp_receiver import OtlpReceiver

HARNESS_ROOT = Path(__file__).resolve().parents[2]
FAKE = Path(__file__).resolve().parent / "fake_claude.py"
FAKE_MCP = Path(__file__).resolve().parent / "fake_mcp.py"
CHAT = {"on_question": "chat"}  # gates and questions open the (fake) terminal chat instead of pausing
TOKENS_1000 = {"input": 5, "output": 145, "cache_creation": 250, "cache_read": 600}  # fake_claude.model_usage()


def _git(args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=cwd, check=True, capture_output=True)


def _remote(tmp_path: Path) -> Path:
    """A "remote" repo with a dev branch."""
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "README.md").write_text("demo\n")
    _git(["init", "-q", "-b", "dev"], seed)
    _git(["add", "."], seed)
    _git(["commit", "-q", "-m", "init"], seed)
    _git(["clone", "-q", "--bare", str(seed), str(remote)], tmp_path)
    return remote


@pytest.fixture
def root(tmp_path, monkeypatch):
    return _scratch_root(tmp_path, monkeypatch)


def _scratch_root(tmp_path: Path, monkeypatch) -> Path:
    remote = _remote(tmp_path)
    r = tmp_path / "harness"
    for d in ("tickets", "runs", "workflow_logs", "archived", "agentmds/demo", "skills/general", "skills/projects/demo", "observability"):
        (r / d).mkdir(parents=True)
    shutil.copytree(HARNESS_ROOT / "workflows" / "feature-v1", r / "workflows" / "feature-v1")
    (r / "harness.yaml").write_text(
        "observability: off\nprojects:\n  demo:\n"
        f"    repo: {remote}\n    default_base: dev\n    agentsmd: agentmds/demo/AGENTS.md\n"
        "    skills: skills/projects/demo\n    setup:\n      - echo ok > .setup_ok\n"
    )
    (r / "agentmds" / "demo" / "AGENTS.md").write_text("# demo\n\nRun tests with `true`.\n")
    (r / "tickets" / "demo-feat.md").write_text("---\nproject: demo\nbase_branch: dev\n---\n# Demo feature\n\nDo the thing.\n")
    _git(["init", "-q"], r)
    _git(["add", "."], r)
    _git(["commit", "-q", "-m", "scratch harness"], r)

    monkeypatch.setenv("HARNESS_CLAUDE_BIN", str(FAKE))
    monkeypatch.setenv("HARNESS_NO_NOTIFY", "1")
    monkeypatch.setenv("HARNESS_NO_TELEMETRY", "1")
    os.chmod(FAKE, 0o755)
    return r


def _scenario(root: Path, monkeypatch, data: dict) -> None:
    p = root / "scenario.json"
    p.write_text(json.dumps(data))
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", str(p))


def _run(root: Path, overrides=None) -> State:
    layout = Layout(root)
    orch = Orchestrator.start(layout, "feature-v1", "demo-feat", {**CHAT, **(overrides or {})}, quiet=True)
    orch.run()
    return State.load(layout.state_file("demo-feat_1"))


def _project_defaults(root: Path, values: dict) -> None:
    """Give the demo project a `defaults` block in the scratch harness.yaml."""
    manifest = root / "harness.yaml"
    block = "".join(f"      {key}: {value}\n" for key, value in values.items())
    manifest.write_text(manifest.read_text() + "    defaults:\n" + block)


def _commits(root: Path) -> int:
    wt = root / "worktrees" / "demo" / "demo-feat_1"
    out = subprocess.run(["git", "rev-list", "--count", "origin/dev..HEAD"], cwd=wt, capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def _head(root: Path) -> str:
    wt = root / "worktrees" / "demo" / "demo-feat_1"
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True, check=True).stdout.strip()


def _remote_sha(root: Path) -> str | None:
    """Commit of the run's branch on the remote, None when the branch was never pushed."""
    out = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "refs/heads/demo-feat_1"],
        cwd=root.parent / "remote.git", capture_output=True, text=True,
    )
    return out.stdout.strip() or None


def test_happy_path(root, monkeypatch):
    # Constraint: a run with no failures goes through every step once and ends done with a run log.
    # Input: triage decides done, gates change nothing
    # Expected output: status done, iteration 1, one execution per AI step, 3 commits, artifacts and log present
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root)
    assert st.status == "done", st.get("error")
    assert st["iteration"] == 1
    run_dir = root / "runs" / "demo-feat_1"
    for name in ["ticket", "context", "spec", "plan", "plan_short", "testing", "review", "readability", "reviews_applied", "testing_feedback", "testing_feedback_ui", "decision", "regression_report", "langsmith_cleanup", "final_report"]:
        matches = list(run_dir.glob(f"{name}_demo-feat_1*.md"))
        assert matches, f"missing {name}"
    assert (run_dir / "explain_diff_demo-feat_1.html").exists()
    assert (run_dir / "regression_demo-feat_1.csv").read_text().startswith("suite,cases,repetitions,acc_baseline")
    assert (run_dir / "decision_demo-feat_1_v1.md").exists()
    assert (run_dir / "log" / "04.jsonl").exists()
    assert (run_dir / "log" / "02-setup.txt").exists()
    assert (root / "worktrees" / "demo" / "demo-feat_1" / ".setup_ok").exists()
    assert (root / "worktrees" / "demo" / "demo-feat_1" / "CLAUDE.md").read_text().strip().endswith("agentmds/demo/AGENTS.md")
    assert _commits(root) == 3  # build-plan, apply-reviews, fix_ai_comments
    log = (root / "workflow_logs" / "demo-feat_1.log").read_text()
    assert "status     done" in log
    assert "final_report_demo-feat_1.md" in log
    assert "── 14  triage" in log
    assert st.step("10")["outcome"] == "1 high, 2 medium"
    assert st.step("13")["outcome"] == "10/10 pass"
    assert st.step("13b")["outcome"] == "no UI cases"
    assert (run_dir / "log" / "13b.jsonl").exists()
    # step 13b gets the Playwright MCP server, its output dir resolved to the evidence folder of the prompt
    # (the server refuses to write a screenshot anywhere else outside the worktree); no other step gets one
    mcp = json.loads((run_dir / "log" / "mcp_13b.json").read_text())["mcpServers"]["playwright"]
    assert mcp["args"][-1] == f"{run_dir}/ui_demo-feat_1_iter1"
    assert f"evidence folder for screenshots: {mcp['args'][-1]}/\n" in _step_prompt(root, "13b", 1)
    launch = json.loads((run_dir / "log" / "13b.jsonl").read_text().splitlines()[0])["argv"]
    assert launch[launch.index("--mcp-config") + 1] == str(run_dir / "log" / "mcp_13b.json")
    assert sorted(p.name for p in (run_dir / "log").glob("mcp_*.json")) == ["mcp_13b.json"]
    # the session's tag, by which the processes its MCP servers leave running are stopped
    assert mcp["env"][TAG_VAR].startswith("demo-feat_1:13b:1:")
    assert st.step("15b")["outcome"] == "no eval suites to compare"
    assert (run_dir / "log" / "15b.jsonl").exists()
    assert st.step("15c")["outcome"] == "0 scratch datasets deleted"
    assert "7" in st["gates"] and st["gates"]["7"][0]["released"]
    assert "19" in st["gates"]
    # every AI step execution keeps its session's tokens next to its cost
    assert st.executions_of("4")[0]["tokens"] == TOKENS_1000
    assert all(e["tokens"] == TOKENS_1000 for e in st["executions"] if e.get("transcript"))


def test_branch_is_pushed_before_gate2(root, monkeypatch):
    # Constraint: step 18b pushes the feature branch to origin before the run stops at GATE 2, and not earlier.
    # Input: on_question pause; one resume past GATE 1, so the run pauses again at GATE 2
    # Expected output: nothing on the remote at GATE 1; at GATE 2 (reached, not released) the remote branch is
    #                  at the worktree HEAD, the local branch tracks it, step 18b is done with the pushed commit
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"on_question": "pause"})
    assert st.current == "7"
    assert _remote_sha(root) is None
    layout = Layout(root)
    _record_answer(root, st)
    _release_gate(monkeypatch, st)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "paused" and st.current == "19", st.get("error")
    assert st["gates"]["19"][0]["released"] is None
    assert _remote_sha(root) == _head(root)
    upstream = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "demo-feat_1@{upstream}"],
        cwd=root / "worktrees" / "demo" / "demo-feat_1", capture_output=True, text=True, check=True,
    )
    assert upstream.stdout.strip() == "origin/demo-feat_1"
    assert st.step("18b")["status"] == "done"
    prefix, sha = st.step("18b")["outcome"].rsplit(" ", 1)
    assert prefix == "pushed origin/demo-feat_1 at"
    assert _head(root).startswith(sha)


def test_push_never_skips_step_18b(root, monkeypatch):
    # Constraint: defaults.push: never skips step 18b; the run still finishes and the remote gets no branch.
    # Input: triage decides done, override push=never
    # Expected output: status done, step 18b skipped, no demo-feat_1 branch on the remote
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"push": "never"})
    assert st.status == "done", st.get("error")
    assert st.step("18b")["status"] == "skipped"
    assert _remote_sha(root) is None


def test_failed_push_fails_run_then_resume_retries(root, monkeypatch):
    # Constraint: a push git rejects fails the run at step 18b, before GATE 2; resume retries the push.
    # Input: origin's push URL points at a missing repository during the run, then is restored
    # Expected output: status failed at 18b with git's message and no gate 19; after resume status done,
    #                  step 18b executed twice, the remote branch at the worktree HEAD
    _scenario(root, monkeypatch, {"triage": ["done"]})
    layout = Layout(root)
    orch = Orchestrator.start(layout, "feature-v1", "demo-feat", dict(CHAT), quiet=True)
    base = layout.base_clone("demo")
    _git(["remote", "set-url", "--push", "origin", str(root / "no-such-remote.git")], base)
    orch.run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "failed"
    assert st.current == "18b"
    assert "git push" in st["error"] and "no-such-remote.git" in st["error"]
    assert st.step("18b")["status"] == "failed"
    assert "19" not in st["gates"]
    assert _remote_sha(root) is None
    _git(["config", "--unset", "remote.origin.pushurl"], base)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    assert st.execution_count("18b") == 2
    assert _remote_sha(root) == _head(root)


def test_rejects_unknown_push_value(root):
    # Constraint: defaults.push accepts only always|never; anything else stops the run before it is created.
    # Input: override push=sometimes
    # Expected output: SystemExit naming defaults.push, no run folder
    with pytest.raises(SystemExit, match="defaults.push"):
        Orchestrator.start(Layout(root), "feature-v1", "demo-feat", {"push": "sometimes"}, quiet=True)
    assert not (root / "runs" / "demo-feat_1").exists()


def test_regression_never_skips_step_15b(root, monkeypatch):
    # Constraint: defaults.regression: never skips step 15b; the run still finishes and writes no regression files.
    # Input: triage decides done, override regression=never
    # Expected output: status done, step 15b skipped, no regression_* file, final report present
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"regression": "never"})
    assert st.status == "done", st.get("error")
    assert st.step("15b")["status"] == "skipped"
    run_dir = root / "runs" / "demo-feat_1"
    assert not list(run_dir.glob("regression_*"))
    assert list(run_dir.glob("final_report_demo-feat_1*.md"))


def test_project_defaults_skip_step_15c(root, monkeypatch):
    # Constraint: a tunable in the project's `defaults` block of harness.yaml applies to its runs;
    #             langsmith_cleanup: never skips step 15c and the run still finishes.
    # Input: triage decides done, the project has langsmith_cleanup: never, no per-run override
    # Expected output: status done, step 15c skipped, no langsmith_cleanup_* file, final report present
    _scenario(root, monkeypatch, {"triage": ["done"]})
    _project_defaults(root, {"langsmith_cleanup": "never"})
    st = _run(root)
    assert st.status == "done", st.get("error")
    assert st.step("15c")["status"] == "skipped"
    run_dir = root / "runs" / "demo-feat_1"
    assert not list(run_dir.glob("langsmith_cleanup_*"))
    assert list(run_dir.glob("final_report_demo-feat_1*.md"))


def test_run_override_wins_over_project_defaults(root, monkeypatch):
    # Constraint: a per-run override wins over the project's `defaults` block.
    # Input: triage decides done, the project has langsmith_cleanup: never, override langsmith_cleanup=always
    # Expected output: status done, step 15c executed once, its report present
    _scenario(root, monkeypatch, {"triage": ["done"]})
    _project_defaults(root, {"langsmith_cleanup": "never"})
    st = _run(root, {"langsmith_cleanup": "always"})
    assert st.status == "done", st.get("error")
    assert st.execution_count("15c") == 1
    assert list((root / "runs" / "demo-feat_1").glob("langsmith_cleanup_demo-feat_1*.md"))


def test_rejects_unknown_langsmith_cleanup_value(root):
    # Constraint: langsmith_cleanup accepts only always|never, also when the value comes from the project's
    #             `defaults` block; anything else stops the run before it is created.
    # Input: the project has langsmith_cleanup: sometimes
    # Expected output: SystemExit naming defaults.langsmith_cleanup, no run folder
    _project_defaults(root, {"langsmith_cleanup": "sometimes"})
    with pytest.raises(SystemExit, match="defaults.langsmith_cleanup"):
        Orchestrator.start(Layout(root), "feature-v1", "demo-feat", {}, quiet=True)
    assert not (root / "runs" / "demo-feat_1").exists()


def test_loop_then_cap_chat_writes_plan(root, monkeypatch):
    # Constraint: new_plan loops back to build with a new plan version; at the cap a chat opens and a plan
    #             written in the chat re-enters at build without resetting the iteration.
    # Input: max_iterations 2, triage new_plan, new_plan, done; cap chat writes a plan
    # Expected output: iteration 2, plan versions up to v4, build-plan executed 3 times, status done
    _scenario(root, monkeypatch, {"triage": ["new_plan", "new_plan", "done"], "chat": {"14": "write_plan"}})
    st = _run(root, {"max_iterations": 2})
    assert st.status == "done", st.get("error")
    assert st["iteration"] == 2
    run_dir = root / "runs" / "demo-feat_1"
    assert highest_version(run_dir / "plan_demo-feat_1.md") == 4  # v2, v3 by triage; v4 by the cap chat
    assert st.execution_count("9") == 3
    assert st.execution_count("14") == 3
    assert (run_dir / "review_demo-feat_1_v3.md").exists()
    assert (run_dir / "decision_demo-feat_1_v3.md").exists()
    # the cap chat's decision file is v3 (written by the chat, after triage's v2)
    log = (root / "workflow_logs" / "demo-feat_1.log").read_text()
    assert "(iter 2)" in log


def _step_prompt(root: Path, step: str, execution: int) -> str:
    """The prompt the fake claude received for one execution of a step."""
    return (root / "prompts" / f"{step}_{execution}.txt").read_text()


def test_repeated_review_covers_only_the_commits_since_the_last_one(root, monkeypatch):
    # Constraint: a code review repeated by the build loop is incremental: it compares against the commit the
    #             last finished review covered and gets that review's report as an input.
    # Input: triage new_plan then done; share limit 1.0, because the fake commits are one line each
    # Expected output: review 1 covers the whole branch; review 2 is incremental since review 1's commit, over the
    #                  2 commits (apply-reviews, second build) of 1 line each, with review v1 named in its prompt
    _scenario(root, monkeypatch, {"triage": ["new_plan", "done"]})
    st = _run(root, {"review_incremental_max_share": 1.0})
    assert st.status == "done", st.get("error")
    first, second = st.executions_of("10")
    assert first["scope"]["kind"] == "full"
    assert second["scope"]["kind"] == "incremental"
    assert second["scope"]["since"] == first["scope"]["head"]
    report_v1 = str(root / "runs" / "demo-feat_1" / "review_demo-feat_1.md")
    whole_branch_prompt = _step_prompt(root, "10", 1)
    assert "Comparison ref: `origin/dev`" in whole_branch_prompt
    assert "previous_report" not in whole_branch_prompt
    incremental_prompt = _step_prompt(root, "10", 2)
    assert f"Comparison ref: the commit `{first['scope']['head']}`" in incremental_prompt
    assert f"- previous_report: {report_v1}" in incremental_prompt
    assert "2 commit(s) changed 2 line(s)" in incremental_prompt
    assert "${" not in incremental_prompt
    assert report_v1.removeprefix(str(root) + "/") in second["in"]
    assert second["outcome"] == f"1 high, 2 medium · incremental since {first['scope']['head'][:8]}"


@pytest.mark.parametrize(
    "overrides, reason_start",
    [
        ({"review_incremental_max_lines": 1}, "2 lines changed since the last review"),
        ({"review_scope": "full"}, "defaults.review_scope: full"),
    ],
)
def test_repeated_review_covers_the_whole_branch_when_incremental_is_ruled_out(root, monkeypatch, overrides, reason_start):
    # Constraint: a repeated review goes back to the whole branch when more lines changed since the last review
    #             than the limit allows, and when the run sets review_scope to full.
    # Input: triage new_plan then done; share limit 1.0 with (a) a line limit of 1 against a 2-line change,
    #        (b) review_scope full
    # Expected output: review 2 has scope full with the reason recorded and gets the whole-branch prompt
    _scenario(root, monkeypatch, {"triage": ["new_plan", "done"]})
    st = _run(root, {"review_incremental_max_share": 1.0, **overrides})
    assert st.status == "done", st.get("error")
    second = st.executions_of("10")[1]
    assert second["scope"]["kind"] == "full"
    assert second["scope"]["reason"].startswith(reason_start)
    assert "Comparison ref: `origin/dev`" in _step_prompt(root, "10", 2)
    assert second["outcome"] == "1 high, 2 medium"


def test_review_after_a_new_spec_version_covers_the_whole_branch(root, monkeypatch):
    # Constraint: a new spec version changes the requirements checklist, so the next review covers the whole
    #             branch however small the change since the last one.
    # Input: triage spec_issue then done; the chat at 14 writes spec v2; share limit 1.0
    # Expected output: review 2 has scope full and its reason names both spec versions
    _scenario(root, monkeypatch, {"triage": ["spec_issue", "done"], "chat": {"14": "write_spec"}})
    st = _run(root, {"review_incremental_max_share": 1.0})
    assert st.status == "done", st.get("error")
    second = st.executions_of("10")[1]
    assert second["scope"]["kind"] == "full"
    assert second["scope"]["reason"] == "the spec changed since the last review: v1 → v2"


def test_rejects_unknown_review_scope_value(root):
    # Constraint: defaults.review_scope accepts only incremental|full; anything else stops the run before it is created.
    # Input: override review_scope=partial
    # Expected output: SystemExit naming defaults.review_scope, no run folder
    with pytest.raises(SystemExit, match="defaults.review_scope"):
        Orchestrator.start(Layout(root), "feature-v1", "demo-feat", {"review_scope": "partial"}, quiet=True)
    assert not (root / "runs" / "demo-feat_1").exists()


def test_spec_issue_chat_rewrites_spec(root, monkeypatch):
    # Constraint: a spec written in a question chat re-enters at plan, reaches GATE 1 again and resets the loop.
    # Input: triage spec_issue then done; chat at 14 writes a new spec version
    # Expected output: spec v2 exists, plan v2 exists, spec_revisions 1, gate 7 reached twice, status done
    _scenario(root, monkeypatch, {"triage": ["spec_issue", "done"], "chat": {"14": "write_spec"}})
    st = _run(root)
    assert st.status == "done", st.get("error")
    run_dir = root / "runs" / "demo-feat_1"
    assert (run_dir / "spec_demo-feat_1_v2.md").exists()
    assert (run_dir / "plan_demo-feat_1_v2.md").exists()
    assert (run_dir / "testing_demo-feat_1_v2.md").exists()  # test cases regenerated after a spec change
    assert st["spec_revisions"] == 1
    assert st["iteration"] == 1
    assert len(st["gates"]["7"]) == 2
    assert st.execution_count("6") == 2


def test_not_reproduced_answer_reruns_context(root, monkeypatch):
    # Constraint: build-context not_reproduced opens a chat; an answer without file changes re-runs the step
    #             with the answer injected, writing context v2.
    # Input: context_status not_reproduced then reproduced; chat at 4 answers
    # Expected output: context v2 exists, decision v1 answered, status done
    _scenario(root, monkeypatch, {"context_status": ["not_reproduced", "reproduced"], "chat": {"4": "answer"}, "triage": ["done"]})
    st = _run(root)
    assert st.status == "done", st.get("error")
    run_dir = root / "runs" / "demo-feat_1"
    assert (run_dir / "context_demo-feat_1_v2.md").exists()
    assert "answered: true" in (run_dir / "decision_demo-feat_1_v1.md").read_text()
    assert st.execution_count("4") == 2
    assert st["injected_answer"] is None


def _record_answer(root: Path, st: State, answer: str = "Approved, continue.") -> None:
    """What an AI user does with the human's answer: fill in the orchestrator's question file."""
    p = root / st["pending_chat"]["decision_file"]
    question, _ = p.read_text().split("## Answer")
    assert "answered: false" in question
    p.write_text(question.replace("answered: false", "answered: true") + f"## Answer\n\n{answer}\n\n## Approved edits\n\nnone\n")


def _release_gate(monkeypatch, st: State) -> None:
    """What AgentHub does once the human replied at a gate: name its decision file in HARNESS_GATE_RELEASE."""
    monkeypatch.setenv("HARNESS_GATE_RELEASE", Path(st["pending_chat"]["decision_file"]).name)


def test_pause_mode_records_the_question_and_resume_keeps_an_unanswered_one_paused(root, monkeypatch):
    # Constraint: with on_question: pause a question stops the run with the question recorded, and resume never
    #             opens a terminal chat: without a recorded answer the run stays paused on the same question.
    # Input: on_question pause; build-context not_reproduced; two resumes with the decision file left unanswered
    # Expected output: paused at step 4 with decision v1 holding the question, kind question, answered false;
    #                  after each resume still paused at 4, the same pending question, step 4 run once, no chat
    _scenario(root, monkeypatch, {"context_status": ["not_reproduced", "reproduced"], "triage": ["done"]})
    st = _run(root, {"on_question": "pause"})
    assert (st.status, st.current) == ("paused", "4")
    decision = root / "runs" / "demo-feat_1" / "decision_demo-feat_1_v1.md"
    assert st["pending_chat"]["decision_file"] == "runs/demo-feat_1/decision_demo-feat_1_v1.md"
    fm = read_frontmatter(decision)
    assert (fm["kind"], fm["answered"]) == ("question", False)
    assert "Which filter value reproduces the issue?" in decision.read_text()
    _forbid_chats(monkeypatch)
    layout = Layout(root)
    for _ in range(2):
        Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
        after = State.load(layout.state_file("demo-feat_1"))
        assert (after.status, after.current) == ("paused", "4"), after.get("error")
        assert after["pending_chat"] == st["pending_chat"]
        assert after.execution_count("4") == 1


def test_a_gate_continues_only_when_agenthub_releases_it(root, monkeypatch):
    # Constraint: a recorded answer is not enough at a gate: the run passes it only when HARNESS_GATE_RELEASE names
    #             the gate's decision file, which AgentHub sets once the human replied.
    # Input: on_question pause; at GATE 1 the answer is recorded; resume with no release variable, then with the name
    #        of another decision file, then with the right one
    # Expected output: still paused at 7 with the gate unreleased after the first two; after the third the gate is
    #                  released and the run pauses next at GATE 2
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"on_question": "pause"})
    assert (st.status, st.current) == ("paused", "7")
    _forbid_chats(monkeypatch)
    _record_answer(root, st)
    layout = Layout(root)
    monkeypatch.delenv("HARNESS_GATE_RELEASE", raising=False)
    for release in (None, "decision_demo-feat_1_v9.md"):
        if release:
            monkeypatch.setenv("HARNESS_GATE_RELEASE", release)
        Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
        after = State.load(layout.state_file("demo-feat_1"))
        assert (after.status, after.current) == ("paused", "7"), after.get("error")
        assert after["gates"]["7"][0]["released"] is None
        assert after["pending_chat"] == st["pending_chat"]
    _release_gate(monkeypatch, st)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    after = State.load(layout.state_file("demo-feat_1"))
    assert (after.status, after.current) == ("paused", "19"), after.get("error")
    assert after["gates"]["7"][0]["released"]


@pytest.mark.parametrize(
    "argv, instead",
    [
        (["run", "feature-v1", "demo-feat"], "agenthub harness start"),
        (["resume", "demo-feat_1"], "agenthub harness resume"),
    ],
)
def test_run_and_resume_refuse_inside_an_agenthub_task(root, monkeypatch, capsys, argv, instead):
    # Constraint: inside an AI user's session (AGENTHUB_TASK_TOKEN set) runs start and resume only through AgentHub,
    #             which checks the project rules and the human's reply at a gate.
    # Input: a run paused at GATE 1 with its answer recorded and released; the task token set; run, then resume
    # Expected output: exit 2, a message naming the AgentHub command; no second run and the paused run untouched
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"on_question": "pause"})
    _record_answer(root, st)
    _release_gate(monkeypatch, st)
    before = (root / "runs" / "demo-feat_1" / "state.json").read_text()
    monkeypatch.setenv("HARNESS_ROOT", str(root))
    monkeypatch.setenv("AGENTHUB_TASK_TOKEN", "task-token")
    assert cli.main(argv) == 2
    assert instead in capsys.readouterr().err
    assert not (root / "runs" / "demo-feat_2").exists()
    assert (root / "runs" / "demo-feat_1" / "state.json").read_text() == before


def _forbid_chats(monkeypatch) -> None:
    import harness.orchestrator as orch_mod

    def no_chat(**kwargs):
        raise AssertionError("a chat was opened although the answer was already recorded")

    monkeypatch.setattr(orch_mod, "run_chat", no_chat)


def test_resume_skips_the_chat_when_the_answer_is_recorded(root, monkeypatch):
    # Constraint: with the answer already in the decision file, resume opens no chat and routes the run from it.
    # Input: on_question pause; at GATE 1 and at GATE 2 the question file is filled in with answered: true
    # Expected output: no chat is launched; the first resume pauses at GATE 2, the second ends done;
    #                  both gates are released
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"on_question": "pause"})
    assert st.status == "paused" and st.current == "7"
    _forbid_chats(monkeypatch)
    layout = Layout(root)
    for expected_status, expected_step in (("paused", "19"), ("done", "19")):
        _record_answer(root, st)
        _release_gate(monkeypatch, st)
        Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
        st = State.load(layout.state_file("demo-feat_1"))
        assert (st.status, st.current) == (expected_status, expected_step), st.get("error")
    assert st["gates"]["7"][0]["released"] and st["gates"]["19"][0]["released"]
    assert st["pending_chat"] is None


def test_resume_with_a_recorded_answer_reruns_the_asking_step(root, monkeypatch):
    # Constraint: a question answered in the decision file, with no chat, re-runs the asking step with the answer.
    # Input: on_question pause; build-context not_reproduced then reproduced; the answer recorded in the question file
    # Expected output: no chat is launched; step 4 runs a second time and writes context v2; the answer is
    #                  consumed and kept in the question history; the run pauses next at GATE 1
    _scenario(root, monkeypatch, {"context_status": ["not_reproduced", "reproduced"], "triage": ["done"]})
    st = _run(root, {"on_question": "pause"})
    assert st.status == "paused" and st.current == "4"
    _forbid_chats(monkeypatch)
    _record_answer(root, st, "Use filter value 42.")
    layout = Layout(root)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "paused" and st.current == "7", st.get("error")
    assert (root / "runs" / "demo-feat_1" / "context_demo-feat_1_v2.md").exists()
    assert st.execution_count("4") == 2
    assert st["injected_answer"] is None
    assert [h["answered"] for h in st["question_history"]] == [True]


def test_chat_is_closed_once_the_answer_is_recorded(root, monkeypatch):
    # Constraint: a chat that recorded the human's answer is closed by the harness; nobody has to exit it.
    # Input: on_question chat; at GATE 1 the chat writes answered: true and then stays open for 60 s, as a
    #        real chat waits for the human
    # Expected output: the harness ends the chat before it ends by itself, removes the done marker, and the
    #                  run goes on to done
    _scenario(root, monkeypatch, {"triage": ["done"], "chat": {"7": "answer"}, "chat_stay_open": {"7": 60}})
    st = _run(root)
    assert st.status == "done", st.get("error")
    assert (root / "chat_7_open").exists()
    assert not (root / "chat_7_exited_by_itself").exists()
    assert not (root / "runs" / "demo-feat_1" / "log" / "chat_done").exists()
    assert st["gates"]["7"][0]["released"]


def test_chat_without_an_answer_is_left_for_the_human_to_end(root, monkeypatch):
    # Constraint: the harness closes a chat only on a recorded answer; without one the chat runs until it is exited.
    # Input: on_question chat; at GATE 1 the chat records nothing and ends by itself after 3 s (the human's /exit)
    # Expected output: the chat reached its own end; the gate is released and the run goes on to done
    _scenario(root, monkeypatch, {"triage": ["done"], "chat_stay_open": {"7": 3}})
    st = _run(root)
    assert st.status == "done", st.get("error")
    assert (root / "chat_7_exited_by_itself").exists()
    assert st["gates"]["7"][0]["released"]


def _resumed_prompt(root: Path, step: str, execution: int) -> str:
    """The message the fake claude received when a session of that execution was continued."""
    return (root / "prompts" / f"{step}_{execution}_resumed.txt").read_text()


def test_usage_limit_waits_then_continues_the_same_session(root, monkeypatch):
    # Constraint: a step stopped by the account's usage limit is not a failure: the run sleeps until the limit
    #             resets and then continues the step in its own session, as the same execution.
    # Input: step 8 hits the limit on its first attempt, reset one hour away; the sleep is replaced by a recorder
    # Expected output: status done; step 8 has one execution with 2 attempts and its output under the first name;
    #                  one sleep, until the reset plus the 60 s margin, during which status says the run is waiting;
    #                  the second attempt resumed session fake-8-1 with the reason and the output path
    import harness.orchestrator as orch_mod

    layout = Layout(root)
    sleeps, status_while_waiting = [], []

    def record_sleep(until):
        sleeps.append(until)
        status_while_waiting.append(render(State.load(layout.state_file("demo-feat_1")), load_workflow(layout, "feature-v1")))

    monkeypatch.setattr(orch_mod, "_sleep_until", record_sleep)
    _scenario(root, monkeypatch, {"triage": ["done"], "faults": {"8": ["rate_limit"]}})
    before = time.time()
    st = _run(root)
    assert st.status == "done", st.get("error")
    [exe] = st.executions_of("8")
    assert (exe["status"], exe["attempts"]) == ("done", 2)
    run_dir = root / "runs" / "demo-feat_1"
    assert (run_dir / "testing_demo-feat_1.md").exists()
    assert not (run_dir / "testing_demo-feat_1_v2.md").exists()
    [until] = sleeps
    assert before + 3600 + 59 <= until <= time.time() + 3600 + 61
    assert "waiting at 8: usage limit reached" in status_while_waiting[0]
    assert st.get("limit_wait") is None
    resumed = _resumed_prompt(root, "8", 1)
    assert resumed.startswith("[resume fake-8-1]\n")
    assert "the account's usage limit was reached" in resumed
    assert f"- testing: {run_dir / 'testing_demo-feat_1.md'}" in resumed
    assert "${" not in resumed
    # the stopped process reported 2,000 tokens, the continued one 1,000: a lower figure is added, not a running total
    assert exe["tokens"] == {kind: 3 * n for kind, n in TOKENS_1000.items()}
    # the rejection is also the account's 5-hour figure for AgentHub's header, reached until its reset
    [five_hour] = st["usage"]
    assert (five_hour["limit"], five_hour["reached"], five_hour["used"]) == ("five_hour", True, None)
    assert before + 3600 - 1 <= five_hour["resets_at"] <= time.time() + 3600


def test_steps_write_the_accounts_limits_into_the_state(root, monkeypatch):
    # Constraint: AgentHub's header shows the limits a run's steps report, read from state.json while the run
    #             lives (AC5); one figure per limit, a fable session's Week and Fable week together (AC14).
    # Input: every step's stream carries the two-window rate_limit_event of a fable session (0.22 and 0.37)
    # Expected output: the run ends done; state.json `usage` holds both limits with their shares, the event's
    #                  reset time, not reached, and a read_at in the state's time format
    resets_at = int(time.time()) + 4 * 86400
    windows = {"seven_day": {"utilization": 0.22, "resetsAt": resets_at, "status": "allowed"},
               "seven_day_overage_included": {"utilization": 0.37, "resetsAt": resets_at, "status": "allowed"}}
    info = {"status": "allowed", "resetsAt": resets_at, "rateLimitType": "seven_day", "unifiedWindows": windows}
    _scenario(root, monkeypatch, {"triage": ["done"], "rate_limit_info": info})
    st = _run(root)
    assert st.status == "done", st.get("error")
    usage = {f["limit"]: f for f in st["usage"]}
    assert {k: (f["used"], f["resets_at"], f["reached"]) for k, f in usage.items()} == {
        "seven_day": (0.22, resets_at, False), "seven_day_overage_included": (0.37, resets_at, False)}
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", f["read_at"]) for f in usage.values())


def test_usage_limit_in_pause_mode_ends_the_run_and_resume_continues_the_session(root, monkeypatch):
    # Constraint: with on_rate_limit pause the run ends at the usage limit, naming the limit and not a bare exit
    #             code, and `agenthub-harness resume` continues the step's session instead of starting the step over.
    # Input: step 8 hits the limit on its first attempt; on_rate_limit=pause; then one resume
    # Expected output: failed at step 8 with the limit and the resume command in the error; after resume done,
    #                  step 8 still one execution with 2 attempts, continued in session fake-8-1
    _scenario(root, monkeypatch, {"triage": ["done"], "faults": {"8": ["rate_limit"]}})
    st = _run(root, {"on_rate_limit": "pause"})
    assert (st.status, st.current) == ("failed", "8")
    assert st.step("8")["outcome"].startswith("usage limit reached, resets ")
    assert "usage limit reached" in st["error"] and "`agenthub-harness resume demo-feat_1`" in st["error"]
    layout = Layout(root)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    [exe] = st.executions_of("8")
    assert (exe["status"], exe["attempts"]) == ("done", 2)
    assert _resumed_prompt(root, "8", 1).startswith("[resume fake-8-1]\n")


def test_resume_continues_a_step_whose_process_died(root, monkeypatch):
    # Constraint: a step whose process died is continued in its session on resume: same execution, same output
    #             name. The session id comes from the start of the stream, because a dead process reports no result.
    # Input: the claude process of step 10 dies after its session started; then one resume
    # Expected output: failed at step 10; after resume done, step 10 has one execution with 2 attempts, the review
    #                  under its first name, and the second attempt resumed session fake-10-1
    _scenario(root, monkeypatch, {"triage": ["done"], "faults": {"10": ["die"]}})
    st = _run(root)
    assert (st.status, st.current) == ("failed", "10")
    assert st.executions_of("10")[0]["session_id"] == "fake-10-1"
    layout = Layout(root)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    [exe] = st.executions_of("10")
    assert (exe["status"], exe["attempts"]) == ("done", 2)
    run_dir = root / "runs" / "demo-feat_1"
    assert (run_dir / "review_demo-feat_1.md").exists()
    assert not (run_dir / "review_demo-feat_1_v2.md").exists()
    resumed = _resumed_prompt(root, "10", 1)
    assert resumed.startswith("[resume fake-10-1]\n")
    assert "the process ended with an error (claude exited 1)" in resumed


def test_step_that_ends_without_its_output_is_asked_for_it_once(root, monkeypatch):
    # Constraint: a session that ends normally without the step's output is asked for it in the same session,
    #             once. A second time the run fails, and resume starts the step over as the next _v<k>.
    # Input: step 5 ends without its spec twice, then works; one resume after the failure
    # Expected output: failed at step 5 after 2 attempts in one execution, the second one asked for the missing
    #                  file; after resume done with a second execution that wrote spec v2 in a new session
    _scenario(root, monkeypatch, {"triage": ["done"], "faults": {"5": ["no_output", "no_output"]}})
    st = _run(root)
    assert (st.status, st.current) == ("failed", "5")
    [exe] = st.executions_of("5")
    assert (exe["status"], exe["attempts"]) == ("failed", 2)
    assert "it ended without writing runs/demo-feat_1/spec_demo-feat_1.md" in _resumed_prompt(root, "5", 1)
    layout = Layout(root)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    assert [e["status"] for e in st.executions_of("5")] == ["failed", "done"]
    assert (root / "runs" / "demo-feat_1" / "spec_demo-feat_1_v2.md").exists()
    assert not (root / "prompts" / "5_2_resumed.txt").exists()


@pytest.mark.parametrize(
    "faults, overrides, continuation_tried",
    [
        (["die", "session_gone"], {}, True),
        (["die"], {"step_continuations": 0}, False),
    ],
)
def test_resume_starts_the_step_over_when_its_session_is_not_continued(root, monkeypatch, faults, overrides, continuation_tried):
    # Constraint: resume falls back to a new execution in a new session, in the same resume, when the stopped
    #             session cannot be continued, and goes there directly when step_continuations is 0.
    # Input: the process of step 10 dies; (a) the continuation then fails because the session cannot be opened,
    #        (b) step_continuations=0; one resume
    # Expected output: after the one resume the run is done; step 10 has a failed and a done execution, the review
    #                  is v2, and a continuation was attempted only in (a)
    _scenario(root, monkeypatch, {"triage": ["done"], "faults": {"10": faults}})
    st = _run(root, overrides)
    assert (st.status, st.current) == ("failed", "10")
    layout = Layout(root)
    Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    assert [e["status"] for e in st.executions_of("10")] == ["failed", "done"]
    assert (root / "runs" / "demo-feat_1" / "review_demo-feat_1_v2.md").exists()
    assert (root / "prompts" / "10_1_resumed.txt").exists() is continuation_tried


def _launch_effort(root: Path, step: str) -> str | None:
    """The effort level the fake claude was launched at for the first execution of a step; None when none was set."""
    return (root / "prompts" / f"{step}_1.effort").read_text() or None


AI_STEPS = ["4", "5", "6", "8", "9", "10", "11", "12", "13", "13b", "14", "15", "15b", "15c", "16", "17"]


def test_each_step_is_launched_at_the_effort_the_workflow_gives_it(root, monkeypatch):
    # Constraint: a step's reasoning effort comes from defaults.effort, not from the human's own Claude Code
    #             settings: the level of the step when it is listed, the workflow default otherwise.
    # Input: the feature-v1 defaults, triage decides done
    # Expected output: plan and build launched at xhigh; build-context, spec, test cases, code review and triage
    #                  at high; every other AI step at medium, whatever level the launching shell had set
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root)
    assert st.status == "done", st.get("error")
    expected = {step: "medium" for step in AI_STEPS}
    expected.update({"6": "xhigh", "9": "xhigh", "4": "high", "5": "high", "8": "high", "10": "high", "14": "high"})
    assert {step: _launch_effort(root, step) for step in AI_STEPS} == expected


@pytest.mark.parametrize("effort, launched_with", [("low", "low"), ({}, None)])
def test_effort_override_applies_to_every_step_and_an_empty_one_sets_no_level(root, monkeypatch, effort, launched_with):
    # Constraint: `effort` given as one level applies to every step; an empty `effort` sets no level, so steps
    #             run at the level of the human's own settings, as before the workflow set one.
    # Input: override effort=low, then effort={}; no level in the launching shell; triage decides done
    # Expected output: every AI step launched at low, respectively with no level set
    monkeypatch.delenv("CLAUDE_CODE_EFFORT_LEVEL", raising=False)
    _scenario(root, monkeypatch, {"triage": ["done"]})
    st = _run(root, {"effort": effort})
    assert st.status == "done", st.get("error")
    assert {_launch_effort(root, step) for step in AI_STEPS} == {launched_with}


def test_rejects_unknown_effort_level(root):
    # Constraint: every level in defaults.effort must be one Claude Code accepts; a typo stops the run before
    #             it is created, not at the step that would use it.
    # Input: override effort with step 10 at "hgih"
    # Expected output: SystemExit naming defaults.effort and the value, no run folder
    with pytest.raises(SystemExit, match="defaults.effort.*hgih"):
        Orchestrator.start(Layout(root), "feature-v1", "demo-feat", {"effort": {"default": "medium", "steps": {"10": "hgih"}}}, quiet=True)
    assert not (root / "runs" / "demo-feat_1").exists()


def test_rejects_unknown_on_rate_limit_value(root):
    # Constraint: defaults.on_rate_limit accepts only wait|pause; anything else stops the run before it is created.
    # Input: override on_rate_limit=retry
    # Expected output: SystemExit naming defaults.on_rate_limit, no run folder
    with pytest.raises(SystemExit, match="defaults.on_rate_limit"):
        Orchestrator.start(Layout(root), "feature-v1", "demo-feat", {"on_rate_limit": "retry"}, quiet=True)
    assert not (root / "runs" / "demo-feat_1").exists()


def test_every_step_and_chat_gets_the_instruction_files_in_its_system_prompt(root, monkeypatch):
    # Constraint: the worktree's CLAUDE.md imports files outside the worktree, and Claude Code loads such an
    #             import only after a person approved it in a dialog. A step has nobody to ask, so it saw three
    #             paths and no text: in bridge-test-debug-flag_1 only 1 of 14 steps opened GENERAL.md. A step
    #             may add to the project's AGENTS.md, and the next step works by the new text.
    # Input: GENERAL.md, the project's AGENTS.md and the private agents.md; a run to done in which AGENTS.md
    #        gets one more line while step 5 runs
    # Expected output: every AI step was launched with --append-system-prompt-file naming
    #                  <its transcript>.instructions.md, which holds the three files in the order of the imports;
    #                  the files of steps 4 and 5 lack the new line, step 6's has it; both gate chats got the
    #                  text, new line included, with --append-system-prompt
    general, agentsmd, private = root / "agentmds" / "GENERAL.md", root / "agentmds" / "demo" / "AGENTS.md", root / "agents.md"
    general.write_text("# general\n\nNever edit the spec.\n")
    private.write_text("# private\n\nCommit and push the private folder.\n")
    _scenario(root, monkeypatch, {"triage": ["done"]})
    import harness.orchestrator as orch_mod

    real_run_step, real_run_chat = orch_mod.run_step, orch_mod.run_chat
    chats: list[list[str]] = []

    def run_step(**kwargs):
        if kwargs["transcript"].name == "05.jsonl":
            agentsmd.write_text(agentsmd.read_text() + "Lint with `ruff`.\n")
        return real_run_step(**kwargs)

    def run_chat(**kwargs):
        chats.append(kwargs["extra_args"])
        return real_run_chat(**kwargs)

    monkeypatch.setattr(orch_mod, "run_step", run_step)
    monkeypatch.setattr(orch_mod, "run_chat", run_chat)
    st = _run(root)
    assert st.status == "done", st.get("error")
    transcripts = [root / e["transcript"] for e in st["executions"] if e.get("transcript")]
    assert len(transcripts) >= 14
    for transcript in transcripts:
        argv = json.loads(transcript.read_text().splitlines()[0])["argv"]
        given = transcript.with_suffix(".instructions.md")
        assert argv[argv.index("--append-system-prompt-file") + 1] == str(given), transcript.name
        text = given.read_text()
        parts = [f"Contents of {general}:\n\n# general", f"Contents of {agentsmd}:\n\n# demo", f"Contents of {private}:\n\n# private"]
        assert [text.count(p) for p in parts] == [1, 1, 1], transcript.name
        assert sorted(parts, key=text.index) == parts, transcript.name
    log = root / "runs" / "demo-feat_1" / "log"
    assert "Lint with `ruff`." not in (log / "04.instructions.md").read_text()
    assert "Lint with `ruff`." not in (log / "05.instructions.md").read_text()
    assert "Lint with `ruff`." in (log / "06.instructions.md").read_text()
    assert len(chats) == 2
    for flag, text in chats:
        assert flag == "--append-system-prompt"
        assert "Never edit the spec." in text and "Lint with `ruff`." in text and "Commit and push the private folder." in text


def test_interrupted_step_then_resume(root, monkeypatch):
    # Constraint: an interrupted step that never reported a session has nothing to continue: it is re-run from
    #             scratch on resume as the next _v<k>, never over the old output. The stop is recorded as a pause
    #             with cause `interrupted`, and the interrupted execution ends when the run stopped.
    # Input: the claude launch for step 4 is interrupted (Ctrl-C) on its first execution
    # Expected output: status paused at step 4, the last event `paused` with cause interrupted; then done after
    #                  resume with the context written as v2 (execution count 2) and no v1 on disk; that `paused`
    #                  event followed by `resumed`, and the interrupted execution ended at the pause's time
    _scenario(root, monkeypatch, {"triage": ["done"]})
    import harness.orchestrator as orch_mod

    real_run_step = orch_mod.run_step
    calls = {"n": 0}

    def interrupting(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        return real_run_step(**kwargs)

    monkeypatch.setattr(orch_mod, "run_step", interrupting)
    layout = Layout(root)
    orch = Orchestrator.start(layout, "feature-v1", "demo-feat", dict(CHAT), quiet=True)
    orch.run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "paused"
    assert st.current == "4"
    stop = len(st["events"]) - 1
    assert (st["events"][stop]["event"], st["events"][stop]["cause"]) == ("paused", "interrupted")
    orch2 = Orchestrator.resume(layout, "demo-feat_1", quiet=True)
    orch2.run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    run_dir = root / "runs" / "demo-feat_1"
    assert (run_dir / "context_demo-feat_1_v2.md").exists()
    assert not (run_dir / "context_demo-feat_1.md").exists()
    assert st["executions"][1]["status"] == "interrupted"  # [0] is step 2
    assert st.execution_count("4") == 2
    paused, after = st["events"][stop], st["events"][stop + 1]
    assert (paused["event"], paused["cause"], after["event"]) == ("paused", "interrupted", "resumed")
    assert st["executions"][1]["ended"] == paused["at"]


def test_refuses_placeholder_agentsmd(root, monkeypatch):
    # Constraint: a project whose AGENTS.md still has TODO(onboard) placeholders cannot start a run.
    # Input: AGENTS.md with a placeholder
    # Expected output: SystemExit mentioning the placeholder
    (root / "agentmds" / "demo" / "AGENTS.md").write_text("# demo\n\nTODO(onboard): fill me\n")
    with pytest.raises(SystemExit, match="TODO\\(onboard\\)"):
        Orchestrator.start(Layout(root), "feature-v1", "demo-feat", {}, quiet=True)


def _skill(folder: Path) -> None:
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {folder.name}\n---\n")


def test_agenthub_run_keeps_to_its_three_roots_and_waits_for_agenthub(tmp_path, monkeypatch):
    # Constraint: as AgentHub runs it: code, private and data roots apart, the manifest and project files read from
    #             the private root, every record under the data root; questions pause with a decision file that
    #             pending_question describes without writing anything; gates pass only once released; telemetry
    #             goes to an external collector, never through Docker; nothing is written under the home folder.
    # Input: code root with the feature-v1 workflow and a general skill; private root with harness.yaml
    #        (observability external, the collector's two ports in its .env), the project AGENTS.md, a project skill
    #        and agents.md; the ticket in the data root; HOME a temp folder; a failing fake `docker` first on PATH; a
    #        listening local socket as the collector's gRPC port and a receiver on its HTTP port; AgentHub's task and
    #        AI user in the environment; both gates answered in their decision file and released
    # Expected output: paused at GATE 1, pending_question gives kind gate, step 7, the decision file and the gate
    #                  prompt with AgentHub's resume command, and recreates no settings file; done after the two
    #                  releases; records, logs and worktree under the data root and nothing new in the code root;
    #                  both skills and three imports in the worktree; resource attributes app, task_id, ai_user;
    #                  tokens per execution; every span of the run at the receiver; no <home>/.claude; docker never
    #                  called
    code = tmp_path / "agenthub"
    private, data = code / "private", code / "data" / "orchestrator"
    shutil.copytree(HARNESS_ROOT / "workflows" / "feature-v1", code / "workflows" / "feature-v1")
    shutil.copytree(HARNESS_ROOT / "observability", code / "observability")
    (code / "agentmds").mkdir()
    (code / "agentmds" / "GENERAL.md").write_text("# general\n")
    _skill(code / "skills" / "general" / "plan")
    _skill(private / "skills" / "projects" / "demo" / "deploy")
    (private / "agentmds" / "demo").mkdir(parents=True)
    (private / "agentmds" / "demo" / "AGENTS.md").write_text("# demo\n\nRun tests with `true`.\n")
    (private / "agents.md").write_text("# private rules\n")
    (private / "harness.yaml").write_text(
        "observability: external\nprojects:\n  demo:\n"
        f"    repo: {_remote(tmp_path)}\n    default_base: dev\n    agentsmd: agentmds/demo/AGENTS.md\n"
        "    skills: skills/projects/demo\n    setup:\n      - echo ok > .setup_ok\n"
    )
    (data / "tickets").mkdir(parents=True)
    (data / "tickets" / "demo-feat.md").write_text("---\nproject: demo\nbase_branch: dev\n---\n# Demo feature\n\nDo the thing.\n")
    code_root_before = sorted(p.name for p in code.iterdir())

    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_called = tmp_path / "docker_called"
    (bin_dir / "docker").write_text(f"#!/bin/sh\necho \"$@\" >> {docker_called}\nexit 1\n")
    (bin_dir / "docker").chmod(0o755)
    collector = socket.socket()
    collector.bind(("127.0.0.1", 0))
    collector.listen()
    # the orchestrator posts the run's spans to the HTTP port; without it they would go to 4318 of this machine
    receiver = OtlpReceiver().start()
    (private / ".env").write_text(f"OTLP_GRPC_PORT={collector.getsockname()[1]}\nOTLP_HTTP_PORT={receiver.port}\n")
    for var, value in {
        "HOME": str(home), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HARNESS_CLAUDE_BIN": str(FAKE),
        "HARNESS_NO_NOTIFY": "1", "AGENTHUB_TASK_ID": "task-7", "AGENTHUB_AI_USER": "Engineer",
    }.items():
        monkeypatch.setenv(var, value)
    for var in ("HARNESS_NO_TELEMETRY", "HARNESS_GATE_RELEASE", "AGENTHUB_TASK_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    _scenario(tmp_path, monkeypatch, {"triage": ["done"]})

    layout = Layout(code, private_root=private, data_root=data)
    try:
        Orchestrator.start(layout, "feature-v1", "demo-feat", {}, quiet=True).run()
        st = State.load(layout.state_file("demo-feat_1"))
        assert (st.status, st.current) == ("paused", "7"), st.get("error")
        run_dir = data / "runs" / "demo-feat_1"
        settings = run_dir / "log" / "step_settings.json"
        settings.unlink()
        question = pending_question(layout, "demo-feat_1")
        assert not settings.exists()
        assert (question["kind"], question["step"], question["reason"]) == ("gate", "7", "GATE 1")
        assert question["decision_file"] == str(run_dir / "decision_demo-feat_1_v1.md")
        assert question["question"].startswith("Review spec_demo-feat_1.md")
        prompt = question["chat_prompt"]
        assert "at GATE 1" in prompt and question["decision_file"] in prompt
        assert "agenthub harness resume demo-feat_1" in prompt and "${" not in prompt
        _forbid_chats(monkeypatch)
        for gate in ("7", "19"):
            st = State.load(layout.state_file("demo-feat_1"))
            assert (st.status, st.current) == ("paused", gate), st.get("error")
            _record_answer(code, st)
            _release_gate(monkeypatch, st)
            Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    finally:
        collector.close()
        receiver.close()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    assert receiver.errors == []
    assert {res["run_id"] for res, _ in receiver.spans()} == {"demo-feat_1"}
    assert len(receiver.spans()) == len(st["telemetry"]["sent"]) == len(spans_of(st.data))
    assert pending_question(layout, "demo-feat_1") is None
    assert (run_dir / "final_report_demo-feat_1.md").exists()
    assert (data / "workflow_logs" / "demo-feat_1.log").exists()
    worktree = data / "worktrees" / "demo" / "demo-feat_1"
    assert (worktree / ".setup_ok").exists()
    assert sorted(p.name for p in code.iterdir()) == code_root_before
    assert sorted(p.name for p in (worktree / ".claude" / "skills").iterdir()) == ["deploy", "plan"]
    assert (worktree / "CLAUDE.md").read_text().splitlines() == [
        f"@{code / 'agentmds' / 'GENERAL.md'}", f"@{private / 'agentmds' / 'demo' / 'AGENTS.md'}", f"@{private / 'agents.md'}",
    ]
    assert st["telemetry"]["active"] is True
    attrs = dict(a.split("=", 1) for a in (tmp_path / "prompts" / "4_1.attrs").read_text().split(","))
    assert (attrs["app"], attrs["task_id"], attrs["ai_user"], attrs["run_id"]) == ("agenthub", "task-7", "Engineer", "demo-feat_1")
    assert st.executions_of("4")[0]["tokens"] == TOKENS_1000
    assert not (home / ".claude").exists()
    assert not docker_called.exists()


# ------------------------------------------------------------ what step 13b's MCP servers leave running
needs_proc = pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="needs /proc (Linux)")


def _use_fake_mcp(root: Path, pid_file: Path) -> None:
    """Point step 13b of the scratch workflow at fake_mcp.py, which appends its pids to `pid_file`."""
    workflow = root / "workflows" / "feature-v1" / "workflow.yaml"
    text = workflow.read_text()
    # replaces, under step 13b's mcp_servers.playwright:
    #         command: npx
    #         args: ["-y", "@playwright/mcp@…", "--headless", …]
    # with the same eight-space indentation; json.dumps quotes the strings, which YAML reads as-is
    entry = re.search(r"^        command: npx\n        args: \[[^\]]*\]\n", text, re.M)
    assert entry, "the mcp_servers entry of step 13b was not found"
    fake = f"        command: {json.dumps(sys.executable)}\n        args: [{json.dumps(str(FAKE_MCP))}, {json.dumps(str(pid_file))}]\n"
    workflow.write_text(text[: entry.start()] + fake + text[entry.end() :])


def _pids(pid_file: Path) -> list[int]:
    return [int(line.split()[1]) for line in pid_file.read_text().splitlines()] if pid_file.exists() else []


def _alive(pid: int) -> bool:
    """The process runs: it exists and is not a zombie."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state not in ("Z", "X")


def _kill(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _other_session(tmp_path: Path) -> tuple[subprocess.Popen, Path]:
    """A fake MCP server and its browser of another session (another tag), started by hand."""
    pid_file = tmp_path / "other_session.pids"
    proc = subprocess.Popen(
        [sys.executable, str(FAKE_MCP), str(pid_file)],
        env={**os.environ, TAG_VAR: "other-feat_1:13b:1:0badc0de"},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    proc.stdout.readline()
    return proc, pid_file


@needs_proc
@pytest.mark.parametrize(
    "scenario, overrides, ending",
    [
        ({}, {}, ("done", None)),
        ({"hold_s": {"13b": 60}}, {"timeouts": {"default": 90, "13b": 0.05}}, ("failed", "step 13b timed out")),
        ({"faults": {"13b": ["die"]}}, {}, ("failed", "step 13b failed (exit 1)")),
    ],
    ids=["normal end", "timeout", "the Claude session dies"],
)
def test_step_13b_leaves_no_process_of_its_mcp_servers(root, monkeypatch, tmp_path, capsys, scenario, overrides, ending):
    # Constraint: AC16, AC17: however a step 13b session ends, the harness stops every process its MCP servers left
    #             running, even when they ignore SIGTERM, and nothing of another session.
    # Input: step 13b's MCP server is fake_mcp.py (a server and a browser in a session of its own, both ignoring
    #        SIGTERM, neither reacting to the session's end), started by the fake claude; the session (a) ends
    #        normally, (b) runs past its 3 s time limit, (c) dies; another session's fake MCP started by hand
    # Expected output: the run ends done (a) or failed at step 13b with the step's error (b, c); the server and the
    #                  browser of step 13b do not run, and the console says 2 were stopped; both processes of the
    #                  other session still run
    pid_file = tmp_path / "step_13b.pids"
    _use_fake_mcp(root, pid_file)
    _scenario(root, monkeypatch, {"triage": ["done"], "mcp_steps": ["13b"], **scenario})
    other, other_pids = _other_session(tmp_path)
    try:
        st = _run(root, overrides)
        status, error = ending
        assert st.status == status, st.get("error")
        if error:
            assert st.current == "13b" and st.get("error").startswith(error)
        assert len(_pids(pid_file)) == 2
        assert not any(_alive(pid) for pid in _pids(pid_file))
        assert "step 13b: stopped 2 process(es) its MCP servers had left running" in capsys.readouterr().out
        assert len(_pids(other_pids)) == 2 and all(_alive(pid) for pid in _pids(other_pids))
    finally:
        _kill(_pids(pid_file) + _pids(other_pids))
        other.wait(timeout=5)


@needs_proc
def test_a_stopped_run_leaves_no_process_of_its_mcp_servers(root, monkeypatch, tmp_path):
    # Constraint: AC16, a run stopped as AgentHub stops it (SIGTERM to its process group) while step 13b runs still
    #             stops the processes of the step's MCP servers, including the browser outside that group, and the
    #             orchestrator still ends by SIGTERM.
    # Input: the run started as the bridge starts it (`python -m harness.cli run`, a process group of its own);
    #        step 13b's fake MCP started and the session held open; SIGTERM to the run's process group
    # Expected output: the orchestrator ends by SIGTERM within 5 s; within 10 s neither the server nor the browser runs
    pid_file = tmp_path / "step_13b.pids"
    _use_fake_mcp(root, pid_file)
    _scenario(root, monkeypatch, {"triage": ["done"], "mcp_steps": ["13b"], "hold_s": {"13b": 120}})
    env = {**os.environ, "HARNESS_ROOT": str(root), "HARNESS_PRIVATE_ROOT": str(root), "HARNESS_DATA_ROOT": str(root)}
    console = tmp_path / "console.log"
    with open(console, "w") as out:
        run = subprocess.Popen(
            [sys.executable, "-m", "harness.cli", "run", "feature-v1", "demo-feat", "--quiet", "--set", "on_question=chat"],
            cwd=HARNESS_ROOT, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + 120
        while len(_pids(pid_file)) < 2:
            assert run.poll() is None, console.read_text()
            assert time.monotonic() < deadline, console.read_text()
            time.sleep(0.1)
        os.killpg(run.pid, signal.SIGTERM)
        assert run.wait(timeout=5) == -signal.SIGTERM, console.read_text()
        deadline = time.monotonic() + 10
        while any(_alive(pid) for pid in _pids(pid_file)) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not any(_alive(pid) for pid in _pids(pid_file))
    finally:
        if run.poll() is None:
            os.killpg(run.pid, signal.SIGKILL)
            run.wait()
        _kill(_pids(pid_file))


# ------------------------------------------------------------ the run's trace, sent by the orchestrator
def _send_spans_to(root: Path, monkeypatch, port: int) -> None:
    """Turn the scratch harness's telemetry on, with both of the collector's ports at `port`."""
    manifest = root / "harness.yaml"
    manifest.write_text(manifest.read_text().replace("observability: off", "observability: external"))
    (root / ".env").write_text(f"OTLP_GRPC_PORT={port}\nOTLP_HTTP_PORT={port}\n")
    monkeypatch.delenv("HARNESS_NO_TELEMETRY", raising=False)


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _through_a_question_and_both_gates(root: Path, monkeypatch) -> State:
    """A run in pause mode to done: step 4 asks a question, then GATE 1 and GATE 2; each answered (and released)."""
    _scenario(root, monkeypatch, {"context_status": ["not_reproduced", "reproduced"], "triage": ["done"]})
    layout = Layout(root)
    st = _run(root, {"on_question": "pause"})
    for expected in ("4", "7", "19"):
        assert (st.status, st.current) == ("paused", expected), st.get("error")
        _record_answer(root, st)
        if st["pending_chat"]["kind"] == "gate":
            _release_gate(monkeypatch, st)
        Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
        st = State.load(layout.state_file("demo-feat_1"))
    return st


def _ns(iso: str) -> int:
    return int(parse_iso(iso).timestamp()) * 1_000_000_000


def _received_by_key(receiver: OtlpReceiver, state: dict, keys) -> dict[str, tuple[dict, dict]]:
    """The spans the receiver took, by their key in the run (the span id is a hash of the key)."""
    by_id = {s["spanId"]: (res, s) for res, s in receiver.spans()}
    trace = trace_of(state)
    return {key: by_id[span_id(trace, key)] for key in keys if span_id(trace, key) in by_id}


def test_a_run_sends_its_trace_as_it_goes_and_obs_send_gives_the_same_after_a_run_without_collector(tmp_path, monkeypatch):
    # Constraint: AC1 to AC5, AC7, AC9, AC10, AC11, AC15: the orchestrator sends every execution (steps 2, 18, 18b
    #             included), gate visit, question wait, setup command and run event of the run, each once and with
    #             the times of state.json; a collector that is down changes nothing in the run; `obs send` then
    #             delivers the same spans; the steps' resource attributes carry the execution number.
    # Input: two scratch harnesses with observability external, on_question pause, step 4 asking a question, both
    #        gates answered and released; (a) both collector ports at a receiver, (b) at a closed port, then
    #        `obs send demo-feat_1` of (b) to a receiver
    # Expected output: (a) done; the receiver took one span per key of telemetry.sent, which holds every key
    #                  spans_of gives, each span id once and no rule broken; one span per execution but the k 0
    #                  executions of the gates, with their start and end; GATE 1 and GATE 2 as human waits; the
    #                  question from asked to released, both in state.json; the events started, paused, resumed (×3)
    #                  and done at their times; the setup command under step 2 with exit code 0; the cost sum of
    #                  state.json; prompts 4_1 and 4_2 with execution 1 and 2 in iteration 1. (b) done with the same
    #                  (step, k, status) list and telemetry.sent empty; `obs send` delivers the keys (a) sent
    with OtlpReceiver() as receiver:
        live_root = _scratch_root(tmp_path, monkeypatch)
        _send_spans_to(live_root, monkeypatch, receiver.port)
        st = _through_a_question_and_both_gates(live_root, monkeypatch)
    assert st.status == "done", st.get("error")
    assert receiver.errors == []
    sent = st["telemetry"]["sent"]
    assert sorted(sent) == sorted(s.key for s in spans_of(st.data))
    ids = [s["spanId"] for _, s in receiver.spans()]
    assert len(ids) == len(set(ids)) == len(sent)
    spans = _received_by_key(receiver, st.data, sent)
    assert len(spans) == len(sent)

    executions = [e for e in st["executions"] if not (e["k"] == 0 and e["step"] in st["gates"])]
    assert {"2", "18", "18b"} <= {e["step"] for e in executions}
    for exe in executions:
        res, span = spans[f"exe:{exe['step']}:{exe['k']}"]
        assert (int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])) == (_ns(exe["started"]), _ns(exe["ended"]))
        assert (res["step"], res["execution"], res["iteration"], span["attrs"]["harness.status"]) == (
            exe["step"], str(exe["k"]), str(exe["iteration"]), exe["status"])
        if exe.get("session_id"):
            assert span["attrs"]["session.id"] == exe["session_id"]
            assert span["attrs"]["harness.cost_usd"] == pytest.approx(exe["cost_usd"])
    assert sorted(k for k in sent if k.startswith("gate:")) == ["gate:19:0", "gate:7:0"]
    assert all(spans[k][1]["attrs"]["harness.wait"] == "human" for k in ("gate:7:0", "gate:19:0"))
    [question] = st["questions"]
    assert (question["step"], question["kind"]) == ("4", "question") and question["asked"] and question["released"]
    _, q_span = spans["question:0"]
    assert (int(q_span["startTimeUnixNano"]), int(q_span["endTimeUnixNano"])) == (_ns(question["asked"]), _ns(question["released"]))
    assert q_span["attrs"]["harness.wait"] == "human"
    assert [e["event"] for e in st["events"]] == ["started", "paused", "resumed", "paused", "resumed", "paused", "resumed", "done"]
    for i, event in enumerate(st["events"]):
        _, e_span = spans["run" if i == 0 else f"event:{i}"]
        assert (e_span["attrs"]["harness.event"], int(e_span["startTimeUnixNano"])) == (event["event"], _ns(event["at"]))
    [command] = st.executions_of("2")[0]["setup"]
    assert (command["command"], command["exit_code"]) == ("echo ok > .setup_ok", 0)
    _, setup_span = spans["setup:2:1:0"]
    assert (setup_span["attrs"]["harness.command"], setup_span["attrs"]["harness.exit_code"]) == ("echo ok > .setup_ok", 0)
    assert setup_span["parentSpanId"] == span_id(trace_of(st.data), "exe:2:1")
    cost = sum(s["attrs"].get("harness.cost_usd", 0) for _, s in receiver.spans())
    assert cost == pytest.approx(sum(e.get("cost_usd") or 0 for e in st["executions"]))
    for k in (1, 2):
        attrs = dict(a.split("=", 1) for a in (live_root / "prompts" / f"4_{k}.attrs").read_text().split(","))
        assert (attrs["execution"], attrs["iteration"]) == (str(k), "1")
    assert [e["k"] for e in st.executions_of("4")] == [1, 2]

    (tmp_path / "down").mkdir()
    down_root = _scratch_root(tmp_path / "down", monkeypatch)
    _send_spans_to(down_root, monkeypatch, _closed_port())
    down = _through_a_question_and_both_gates(down_root, monkeypatch)
    assert down.status == "done", down.get("error")
    assert [(e["step"], e["k"], e["status"]) for e in down["executions"]] == [(e["step"], e["k"], e["status"]) for e in st["executions"]]
    assert down["telemetry"].get("sent", []) == []
    with OtlpReceiver() as later:
        (down_root / ".env").write_text(f"OTLP_HTTP_PORT={later.port}\n")
        for var in ("HARNESS_ROOT", "HARNESS_PRIVATE_ROOT", "HARNESS_DATA_ROOT"):
            monkeypatch.setenv(var, str(down_root))
        assert cli.main(["obs", "send", "demo-feat_1"]) == 0
    assert later.errors == []
    assert sorted(s["spanId"] for _, s in later.spans()) == sorted(span_id(trace_of(down.data), key) for key in sent)


def test_a_failed_step_is_sent_once_resume_has_finished_it_and_a_usage_limit_wait_under_its_execution(root, monkeypatch):
    # Constraint: AC6, AC9, plan P1: a usage-limit wait is recorded on its execution with its start and end and sent
    #             under it with no cost; a step that failed with a session is not sent at the failure, the `failed`
    #             event is, and the step is sent once after `resume` finished it; the stop until the resume is a
    #             human wait.
    # Input: step 8 hits the usage limit once (the sleep replaced), the process of step 10 dies; telemetry to a
    #        receiver; then one resume
    # Expected output: after the failure no span of step 10's execution and one `failed` event naming step 10; after
    #                  the resume done and exactly one span of exe:10:1, status done, with the state's times; one
    #                  `stopped` span from the failed event to the resumed one; step 8's execution holds one wait with
    #                  both times, and its span is under exe:8:1 with no cost attribute
    import harness.orchestrator as orch_mod

    monkeypatch.setattr(orch_mod, "_sleep_until", lambda until: None)
    _scenario(root, monkeypatch, {"triage": ["done"], "faults": {"8": ["rate_limit"], "10": ["die"]}})
    layout = Layout(root)
    with OtlpReceiver() as receiver:
        _send_spans_to(root, monkeypatch, receiver.port)
        st = _run(root)
        assert (st.status, st.current) == ("failed", "10"), st.get("error")
        at_failure = receiver.spans()
        Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
    st = State.load(layout.state_file("demo-feat_1"))
    assert st.status == "done", st.get("error")
    assert receiver.errors == []

    def step_10(spans):
        return [s for res, s in spans if res.get("step") == "10" and s["attrs"]["harness.kind"] == "execution"]

    assert step_10(at_failure) == []
    [failed] = [s for _, s in at_failure if s["attrs"].get("harness.event") == "failed"]
    assert failed["attrs"]["harness.error"].startswith("step 10 failed")
    [exe10] = st.executions_of("10")
    [span10] = step_10(receiver.spans())
    assert span10["attrs"]["harness.status"] == "done"
    assert (int(span10["startTimeUnixNano"]), int(span10["endTimeUnixNano"])) == (_ns(exe10["started"]), _ns(exe10["ended"]))
    [stopped] = [s for _, s in receiver.spans() if s["attrs"]["harness.kind"] == "stopped"]
    resumed = next(e for e in st["events"] if e["event"] == "resumed")
    assert (stopped["startTimeUnixNano"], int(stopped["endTimeUnixNano"])) == (failed["startTimeUnixNano"], _ns(resumed["at"]))
    [exe8] = st.executions_of("8")
    [wait] = exe8["limit_waits"]
    assert wait["started"] and wait["ended"] and wait["until"]
    [limit] = [s for _, s in receiver.spans() if s["attrs"]["harness.kind"] == "limit_wait"]
    assert limit["parentSpanId"] == span_id(trace_of(st.data), "exe:8:1")
    assert (int(limit["startTimeUnixNano"]), int(limit["endTimeUnixNano"])) == (_ns(wait["started"]), _ns(wait["ended"]))
    assert "harness.cost_usd" not in limit["attrs"] and limit["attrs"]["harness.wait"] == "limit"


def test_a_failed_setup_command_is_recorded_and_sent_with_its_exit_code_and_nothing_after_it(root, monkeypatch):
    # Constraint: AC7, AC8: step 2 records each setup command that ran with its start, duration and exit code, and
    #             sends one span per command under its execution; a failed command carries its exit code and the
    #             commands after it, which did not run, have no record and no span.
    # Input: the setup list `echo ok > .setup_ok`, `exit 3`, `echo never > .never`; on_question pause; telemetry to a
    #        receiver; the run started (step 2 only)
    # Expected output: paused at step 2; its execution holds two commands, exit 0 and 3; two setup spans under
    #                  exe:2:1, the second marked as an error; no `.never`; an open setup question and the events
    #                  started and paused (cause setup), both sent
    manifest = root / "harness.yaml"
    manifest.write_text(manifest.read_text().replace(
        "      - echo ok > .setup_ok\n", "      - echo ok > .setup_ok\n      - exit 3\n      - echo never > .never\n"))
    layout = Layout(root)
    with OtlpReceiver() as receiver:
        _send_spans_to(root, monkeypatch, receiver.port)
        Orchestrator.start(layout, "feature-v1", "demo-feat", {"on_question": "pause"}, quiet=True)
    st = State.load(layout.state_file("demo-feat_1"))
    assert (st.status, st.current) == ("paused", "2"), st.get("error")
    [exe] = st.executions_of("2")
    assert [(c["command"], c["exit_code"]) for c in exe["setup"]] == [("echo ok > .setup_ok", 0), ("exit 3", 3)]
    assert all(c["started"] and c["duration_s"] >= 0 for c in exe["setup"])
    assert not (root / "worktrees" / "demo" / "demo-feat_1" / ".never").exists()
    assert receiver.errors == []
    setup = [s for _, s in receiver.spans() if s["attrs"]["harness.kind"] == "setup_command"]
    assert [(s["attrs"]["harness.command"], s["attrs"]["harness.exit_code"], s["status"]["code"]) for s in setup] == [
        ("echo ok > .setup_ok", 0, 1), ("exit 3", 3, 2)]
    assert {s["parentSpanId"] for s in setup} == {span_id(trace_of(st.data), "exe:2:1")}
    [question] = st["questions"]
    assert (question["kind"], question["step"], question["released"]) == ("setup", "2", None)
    assert [(e["event"], e.get("cause")) for e in st["events"]] == [("started", None), ("paused", "setup")]
    assert sorted(s["attrs"]["harness.event"] for _, s in receiver.spans() if s["attrs"]["harness.kind"] == "run_event") == ["paused", "started"]


def test_a_setup_question_is_resumed_once_its_answer_is_recorded_and_each_question_wait_ends(root, monkeypatch):
    # Constraint: AC5, AC7, AC9: a step-2 setup question is resumed like every other question: without a recorded
    #             answer the run stays paused and the setup list does not run; with one, the `resumed` event and the
    #             question's release are recorded and the setup list runs once. A setup that fails again asks a new
    #             question after the first one ended, and every wait is sent.
    # Input: on_question pause; telemetry to a receiver; a setup list that counts its passes in a file, then fails
    #        while a marker file exists; the run started; resume with no answer; resume with the answer and the marker
    #        still there; resume with the answer to the second question and the marker removed
    # Expected output:
    #   phase 1 (no answer): still paused at step 2, one step-2 execution, its two setup records, one pass, the
    #     question open.
    #   phase 2 (first answer, setup still broken): paused at step 2 again, two questions, the first released and
    #     sent as `question:0`, the second open, events started, paused, resumed, paused (setup), two passes.
    #   phase 3 (second answer, setup fixed): paused at GATE 1, both questions released, three step-2 executions and
    #     three passes, the setup spans keyed `setup:2:<k>:<i>`, every span id once and telemetry.sent holding every
    #     settled key of spans_of
    passes, marker = root.parent / "setup_passes", root.parent / "setup_broken"
    marker.touch()
    manifest = root / "harness.yaml"
    manifest.write_text(manifest.read_text().replace(
        "      - echo ok > .setup_ok\n", f"      - echo pass >> {passes}\n      - test ! -e {marker}\n"))
    _scenario(root, monkeypatch, {"triage": ["done"]})
    _forbid_chats(monkeypatch)
    layout = Layout(root)

    def resume() -> State:
        Orchestrator.resume(layout, "demo-feat_1", quiet=True).run()
        return State.load(layout.state_file("demo-feat_1"))

    with OtlpReceiver() as receiver:
        _send_spans_to(root, monkeypatch, receiver.port)
        Orchestrator.start(layout, "feature-v1", "demo-feat", {"on_question": "pause"}, quiet=True)
        st = State.load(layout.state_file("demo-feat_1"))
        assert (st.status, st.current, st["pending_chat"]["kind"]) == ("paused", "2", "setup"), st.get("error")

        # phase 1: no answer recorded: still paused, setup not re-run
        st = resume()
        assert (st.status, st.current) == ("paused", "2"), st.get("error")
        [exe] = st.executions_of("2")
        assert [c["exit_code"] for c in exe["setup"]] == [0, 1]
        assert len(passes.read_text().splitlines()) == 1
        assert [q["released"] for q in st["questions"]] == [None]

        # phase 2: answer recorded, setup still broken: a second question, the first released
        _record_answer(root, st)
        st = resume()
        assert (st.status, st.current) == ("paused", "2"), st.get("error")
        first, second = st["questions"]
        assert first["released"] is not None and second["released"] is None
        assert [(e["event"], e.get("cause")) for e in st["events"]] == [
            ("started", None), ("paused", "setup"), ("resumed", None), ("paused", "setup")]
        assert len(passes.read_text().splitlines()) == 2
        [(_, question)] = _received_by_key(receiver, st.data, ["question:0"]).values()
        assert (int(question["startTimeUnixNano"]), int(question["endTimeUnixNano"])) == (_ns(first["asked"]), _ns(first["released"]))

        # phase 3: answer recorded, setup fixed: through to GATE 1, every wait sent
        marker.unlink()
        _record_answer(root, st)
        st = resume()
    assert (st.status, st.current) == ("paused", "7"), st.get("error")
    assert all(q["released"] for q in st["questions"]) and len(st["questions"]) == 2
    assert [e["k"] for e in st.executions_of("2")] == [1, 2, 3]
    assert len(passes.read_text().splitlines()) == 3
    assert receiver.errors == []
    sent = st["telemetry"]["sent"]
    assert sorted(k for k in sent if k.startswith("setup:")) == [f"setup:2:{k}:{i}" for k in (1, 2, 3) for i in (0, 1)]
    assert {"question:0", "question:1"} <= set(sent)
    assert sorted(sent) == sorted(s.key for s in spans_of(st.data) if s.settled)
    ids = [s["spanId"] for _, s in receiver.spans()]
    assert len(ids) == len(set(ids)) == len(sent)
