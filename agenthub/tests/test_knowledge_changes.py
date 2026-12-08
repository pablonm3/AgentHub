"""What Pablo sees of a knowledge base change: the five line texts, a `knowledge` line on the task and one comment by
AgentHub on its ticket; and the changes a turn's session made, found by comparing the files with what AgentHub last
saw (fake `claude`; sessions write files with scripted commands)."""

import shlex
import subprocess

from agenthub.knowledge import FileChange
from agenthub.knowledge_notes import (
    announce, handed_line, not_saved_line, removed_line, saved_line, updated_line,
)


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _lines(app, task_id: int) -> list[str]:
    return [e["text"] for e in app.task(task_id)["events"] if e["kind"] == "knowledge"]


def _knowledge_comments(app, ticket_id: int) -> list[dict]:
    return [c for c in app.get(f"/api/tickets/{ticket_id}")["comments"] if c["kind"] == "knowledge"]


def _write(path, text: str) -> str:
    """A shell command that writes `text` to `path`, creating its folder."""
    return f"mkdir -p {shlex.quote(str(path.parent))} && printf %s {shlex.quote(text)} > {shlex.quote(str(path))}"


def _turn(app, env, task_id: int, text: str = "go on", commands: list[str] | None = None) -> None:
    env.scenario(commands=commands or [])
    app.post(f"/api/tasks/{task_id}/messages", {"text": text})
    app.wait_task(task_id)


def _ticket_task(app, env, commands: list[str] | None = None) -> tuple[dict, int]:
    env.scenario(commands=commands or [])
    ticket = app.ticket("Keep notes", "Write down what you learn.", assignee="engineer")
    task_id = ticket["tasks"][0]["id"]
    app.wait_task(task_id)
    return ticket, task_id


# ---------------------------------------------------------------- the texts and announce
def test_the_five_texts_are_written_as_the_spec_says():
    # Constraint: AC12, AC17, AC21, AC25 — the line texts, word for word; a sentence on one line, cut at 300 characters.
    # Input: each function with a base, a file, an AI user's name, a task id and a sentence (one with line breaks, one
    #        of 400 characters, one with a contradicted file).
    # Expected output: the exact texts below.
    assert saved_line("engineer", "learned_reports.md", "Reports\nin  HTML.") == (
        "Saved to knowledge base: engineer/learned_reports.md: Reports in HTML.")
    assert saved_line("shared", "learned_x.md", "A rule.", "engineer/notes.md") == (
        "Saved to knowledge base: shared/learned_x.md: A rule. It contradicts `engineer/notes.md`, which the flush does not change.")
    assert removed_line("shared", "learned_language.md", "Pablo took it back.") == (
        "Removed from knowledge base: shared/learned_language.md: Pablo took it back.")
    assert handed_line("DevOps", 57, "Ask before restarting nginx.") == "Handed to DevOps (task 57): Ask before restarting nginx."
    assert not_saved_line("DevOps", "Ask before restarting nginx.") == (
        "Not saved, concerns DevOps, and no task was created for it: Ask before restarting nginx.")
    assert updated_line("Engineer", FileChange("engineer", "notes [v2].md", "deleted")) == (
        "Knowledge base updated by Engineer: engineer/notes [v2].md (deleted)")
    long = removed_line("shared", "learned_x.md", "y" * 400)
    assert long.endswith("y" * 299 + "…") and len(long.split(": ", 2)[2]) == 300


def test_announce_adds_the_lines_and_one_comment_by_agenthub(app, env):
    # Constraint: AC23, AC24 — the lines go on the task; one comment of kind `knowledge` holding them goes on its ticket
    #             and into Activity; no turn starts; the comment never reaches an AI user later (hand-over, search).
    # Input: an Engineer task on a ticket and a task without one; announce two lines on each with comment=True, then
    #        one more line with comment=False; the ticket then handed to DevOps; a search for a word of the comment.
    # Expected output: three lines on each task; exactly one comment on the ticket, by the Engineer's id, of kind
    #                  `knowledge`, holding both lines, listed in Activity and unseen; no new turn; DevOps's first input
    #                  and the search hold no word of it; the task without a ticket adds no comment anywhere.
    ticket, task_id = _ticket_task(app, env)
    lone = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
    app.wait_task(lone["id"])
    turns = len(env.calls())
    seen_before = app.get("/api/activity")["unseen"]
    lines = ["Saved to knowledge base: engineer/learned_zebra.md: Zebra rule.",
             "Removed from knowledge base: shared/learned_old.md: Gone."]
    for tid in (task_id, lone["id"]):
        task = app.hub.tasks.get(tid)
        announce(app.hub, task, lines, comment=True)
        announce(app.hub, task, ["Not saved, concerns DevOps, and no task was created for it: x."], comment=False)
        assert _lines(app, tid) == [*lines, "Not saved, concerns DevOps, and no task was created for it: x."]
    posted = _knowledge_comments(app, ticket["id"])
    assert len(posted) == 1
    assert posted[0]["body"] == "\n".join(lines) and posted[0]["author_id"] == "engineer" and posted[0]["task_id"] == task_id
    activity = app.get("/api/activity")
    assert posted[0]["id"] in [i["comment"]["id"] for i in activity["items"]]
    assert activity["unseen"] == seen_before + 1
    assert len(env.calls()) == turns
    assert app.task(task_id)["status"] == "waiting_on_user"
    app.patch(f"/api/tickets/{ticket['id']}", {"assignee_id": "devops"})
    devops_task = app.get(f"/api/tickets/{ticket['id']}")["tasks"][-1]
    app.wait_task(devops_task["id"])
    first = app.task(devops_task["id"])["events"][0]["text"]
    assert "Zebra" not in first and "learned_zebra" not in first
    assert [h for h in app.hub.tickets.search("Zebra")["hits"] if h["where"].startswith("comment")] == []


# ---------------------------------------------------------------- a turn's own changes
def test_a_turns_knowledge_changes_are_shown_on_the_task_and_its_ticket(app, env):
    # Constraint: AC25, AC24 — every knowledge file a turn created, changed or deleted, in its own knowledge base or the
    #             shared one, is one line on the task and is listed in one comment by AgentHub on its ticket.
    # Input: an Engineer turn on a ticket creates engineer/notes.md and shared/all.md; the next turn rewrites
    #        notes.md and deletes all.md.
    # Expected output: two "(created)" lines, then a "(changed)" and a "(deleted)" line; one comment per turn holding its
    #                  lines, in Activity; one turn per message only; the status is the turn's own.
    own, shared = env.private / "knowledge" / "engineer" / "notes.md", env.private / "knowledge" / "shared" / "all.md"
    ticket, task_id = _ticket_task(app, env, [_write(own, "own note\n"), _write(shared, "for everybody\n")])
    assert _lines(app, task_id) == [
        "Knowledge base updated by Engineer: engineer/notes.md (created)",
        "Knowledge base updated by Engineer: shared/all.md (created)",
    ]
    posted = _knowledge_comments(app, ticket["id"])
    assert len(posted) == 1 and posted[0]["body"] == "\n".join(_lines(app, task_id))
    assert posted[0]["id"] in [i["comment"]["id"] for i in app.get("/api/activity")["items"]]
    assert len(env.calls()) == 1 and app.task(task_id)["status"] == "waiting_on_user"
    _turn(app, env, task_id, "tidy up", [_write(own, "second text\n"), f"rm {shlex.quote(str(shared))}"])
    assert _lines(app, task_id)[2:] == [
        "Knowledge base updated by Engineer: engineer/notes.md (changed)",
        "Knowledge base updated by Engineer: shared/all.md (deleted)",
    ]
    assert len(_knowledge_comments(app, ticket["id"])) == 2
    assert len(env.calls()) == 2


def test_a_file_of_another_ai_users_knowledge_base_waits_for_a_turn_of_that_ai_user(app, env):
    # Constraint: spec Q1 — a change under knowledge/<X>/ is shown only at the end of a turn of X's task.
    # Input: an Engineer turn writes knowledge/devops/x.md; then a DevOps task's turn ends.
    # Expected output: no line on the Engineer task; one line on the DevOps task, attributed to DevOps.
    path = env.private / "knowledge" / "devops" / "x.md"
    env.scenario(commands=[_write(path, "note\n")])
    eng = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
    app.wait_task(eng["id"])
    assert _lines(app, eng["id"]) == []
    env.scenario()
    ops = app.post("/api/tasks", {"ai_user_id": "devops", "message": "work", "model": "opus"})
    app.wait_task(ops["id"])
    assert _lines(app, ops["id"]) == ["Knowledge base updated by DevOps: devops/x.md (created)"]


def test_pablos_own_changes_and_the_flushs_files_are_not_a_turns_change(app, env):
    # Constraint: AC26 — a change Pablo makes in Settings, a turn that changes no knowledge file, and a file the memory
    #             flush wrote are shown as no "updated by" line and no comment.
    # Input: Pablo creates, saves and deletes files through /api/knowledge; a turn of a ticket's task that writes no
    #        knowledge file ends done and its flush saves a file; the next turn writes nothing.
    # Expected output: the only lines on the task are the flush's "Saved" line; the only comment is the flush's.
    app.post("/api/knowledge/engineer", {"name": "pablo.md", "content": "mine\n"})
    app.patch("/api/knowledge/engineer/pablo.md", {"content": "mine, changed\n"})
    app.post("/api/knowledge/shared", {"name": "gone.md", "content": "x\n"})
    app.delete("/api/knowledge/shared/gone.md")
    env.scenario(status="done", flush={"changes": [{
        "action": "save", "knowledge_base": "engineer", "file": "learned_tests.md", "content": "Write tests first.",
        "sentence": "Tests come first.", "contradicts": ""}]})
    ticket = app.ticket("Notes", "From now on write tests first.", assignee="engineer")
    task_id = ticket["tasks"][0]["id"]
    app.wait_task(task_id)
    app.wait_idle()
    env.scenario(status="done")
    _turn(app, env, task_id, "anything else?")
    app.wait_idle()
    assert _lines(app, task_id) == ["Saved to knowledge base: engineer/learned_tests.md: Tests come first."]
    assert [c["body"] for c in _knowledge_comments(app, ticket["id"])] == _lines(app, task_id)


def test_a_file_written_while_the_app_was_down_is_not_a_turns_change(app, env):
    # Constraint: restart — the known state is taken from the disk at start, so a file that changed while the app was
    #             down is not shown as the next turn's change.
    # Input: a file written by hand to knowledge/engineer/; a new app object on the same data; an Engineer turn.
    # Expected output: no line on the task.
    path = env.private / "knowledge" / "engineer" / "by_hand.md"
    path.parent.mkdir(parents=True)
    path.write_text("written while the app was down\n")
    again = app.rebuild()
    try:
        task = again.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
        again.wait_task(task["id"])
        assert _lines(again, task["id"]) == []
    finally:
        again.wait_idle()
        again.hub.shutdown()


def test_a_knowledge_file_a_pull_brings_is_not_a_turns_change(app, env, tmp_path):
    # Constraint: AC26 (spec Q4) — a knowledge file that arrives through a pull of AgentHub's own sync (the other
    #             installed copy pushed it) is not shown as the change of the next turn.
    # Input: another clone pushes knowledge/engineer/remote.md; an Engineer turn writes a file outside knowledge/, so its
    #        sync is refused and pulls; then a second turn that writes nothing.
    # Expected output: remote.md is on the disk after the first turn; neither turn shows a line.
    other = tmp_path / "other-copy"
    _git(tmp_path, "clone", "-q", str(env.private_remote), str(other))
    (other / "knowledge" / "engineer").mkdir(parents=True)
    (other / "knowledge" / "engineer" / "remote.md").write_text("from the other copy\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "the other copy")
    _git(other, "push", "-q", "origin", "HEAD:main")
    env.scenario(commands=[f"echo note > {shlex.quote(str(env.private / 'note_from_turn.md'))}"])
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
    app.wait_task(task["id"])
    assert (env.private / "knowledge" / "engineer" / "remote.md").exists()
    _turn(app, env, task["id"])
    assert _lines(app, task["id"]) == []
