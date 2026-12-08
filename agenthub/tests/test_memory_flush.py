"""The memory flush: after a turn leaves a task done, one tool-less session reads Pablo's lines since the last flush and
AgentHub saves what it answers as `learned_` files of the task's own or the shared knowledge base (fake `claude`; the
session's answer is scripted with the scenario key `flush`)."""

import hashlib
import json
import subprocess
import time
from datetime import datetime, timezone

import pytest

from agenthub import sessions
from agenthub.memory_flush import FlushRefused, checked_answer, secret_values, stamped, unstamped
from agenthub.tests.conftest import wait_for
from agenthub.tests.test_ticket_creator import _file, _session_task

SECRET = "hunter2-XYZ"
HANDED_LABEL = "[AgentHub, handing Pablo's ticket or comment to the AI user]"
DEVOPS_TICKET_LABEL = "[AgentHub, showing the ticket as context: written by the AI user DevOps, not by Pablo]"
CHAT_HEADING = "# The chat since the last flush\n\n"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _save(base, file, content, sentence, contradicts=""):
    return {"action": "save", "knowledge_base": base, "file": file, "content": content, "sentence": sentence,
            "contradicts": contradicts}


def _remove(base, file, sentence):
    return {"action": "remove", "knowledge_base": base, "file": file, "content": "", "sentence": sentence, "contradicts": ""}


def _role(sentence, task_id=0, ai_user="devops"):
    return {"ai_user": ai_user, "task_id": task_id, "sentence": sentence}


def _script(env, flush: dict | None = None, status: str = "done", **extra) -> None:
    """Every next turn ends with `status`; every next flush session answers `flush` (default: nothing to save)."""
    env.scenario(status=status, **({"flush": flush} if flush is not None else {}), **extra)


def _new_task(app, message: str, user: str = "engineer", model: str = "sonnet") -> int:
    task = app.post("/api/tasks", {"ai_user_id": user, "message": message, "model": model})
    app.wait_task(task["id"])
    app.wait_idle()
    return task["id"]


def _say(app, task_id: int, text: str) -> None:
    app.post(f"/api/tasks/{task_id}/messages", {"text": text})
    app.wait_task(task_id)
    app.wait_idle()


def _ticket_task(app, title="Reports", description="Write the weekly report.", assignee="engineer") -> tuple[dict, int]:
    ticket = app.ticket(title, description, assignee=assignee)
    task_id = ticket["tasks"][0]["id"]
    app.wait_task(task_id)
    app.wait_idle()
    return ticket, task_id


def _prompt(call: dict) -> str:
    return call["argv"][-1]


def _chat(prompt: str) -> str:
    """The part of a flush prompt after its chat heading: the part before it holds the knowledge files."""
    return prompt.split(CHAT_HEADING, 1)[1]


def _chats(env, task_id: int) -> list[str]:
    """The chat part of every flush session of that task (a prompt starts with `Task <id> of`)."""
    return [_chat(_prompt(c)) for c in env.flush_calls() if _prompt(c).startswith(f"Task {task_id} of ")]


def _ai_ticket(app, ai_user="devops", **fields) -> int:
    """A ticket that AI user's session filed (for Pablo, in the first stage); its id."""
    return _file(app, _session_task(app, ai_user), {"title": "Paginate the reports", **fields})["id"]


def _assign(app, ticket_id: int, ai_user="engineer") -> int:
    """Assign the ticket to that AI user; the id of the task this starts, once its turn and flush have ended."""
    task_id = app.patch(f"/api/tickets/{ticket_id}", {"assignee_id": ai_user})["tasks"][0]["id"]
    app.wait_task(task_id)
    app.wait_idle()
    return task_id


def _lines(app, task_id: int, kind: str = "knowledge") -> list[str]:
    return [e["text"] for e in app.task(task_id)["events"] if e["kind"] == kind]


def _knowledge_comments(app, ticket_id: int) -> list[dict]:
    return [c for c in app.get(f"/api/tickets/{ticket_id}")["comments"] if c["kind"] == "knowledge"]


def _learned(env) -> list[str]:
    return sorted(p.relative_to(env.private / "knowledge").as_posix() for p in (env.private / "knowledge").rglob("learned_*"))


def _tree(env) -> dict[str, str]:
    """Every file of the private folder outside `.git`: path → hash of its bytes."""
    return {
        p.relative_to(env.private).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(env.private.rglob("*")) if p.is_file() and ".git" not in p.relative_to(env.private).parts
    }


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _quiet(app, timeout: float = 40) -> None:
    """Until no turn runs, no flush runs and no task is running, twice in a row (a child's report starts a turn)."""
    def calm():
        return all(t["status"] != "running" for t in app.get("/api/tasks")["tasks"])
    for _ in range(2):
        app.wait_idle(timeout)
        wait_for(calm, timeout, "every task to settle")
        time.sleep(0.3)


# ---------------------------------------------------------------- the launch
def test_a_flush_session_has_no_tools_no_task_token_and_its_own_folder(app, env):
    # Constraint: the flush session runs with no tools, no MCP server, no skill and no task variable, in a
    #             folder that is not the task's workspace.
    # Input: an Engineer task that becomes done after a message of Pablo.
    # Expected output: one flush call with `--tools ""`, `--strict-mcp-config`, `--disable-slash-commands`,
    #                  `--permission-mode dontAsk` and a `--system-prompt`; no AGENTHUB_TASK_TOKEN or AGENTHUB_URL in its
    #                  environment; its folder is not the turn's.
    _script(env)
    _new_task(app, "Tidy the README.")
    [call] = env.flush_calls()
    argv = call["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv and "--disable-slash-commands" in argv
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    assert "--system-prompt" in argv and "--append-system-prompt" not in argv
    assert "AGENTHUB_TASK_TOKEN" not in call["env"] and "AGENTHUB_URL" not in call["env"]
    assert call["cwd"] != env.calls()[0]["cwd"] and call["cwd"].endswith("/flush")


# ---------------------------------------------------------------- when a flush runs and what it reads
def test_one_flush_per_done_turn_on_the_flush_model_of_settings(app, env):
    # Constraint: AC6 — a turn that leaves a task done with a line of Pablo runs exactly one flush session, on the flush
    #             model of Settings, whatever the task's model.
    # Input: an Engineer task on `sonnet` becomes done; then the flush model is set to haiku and a second task becomes done.
    # Expected output: two flush calls, the first on `opus`, the second on `haiku`.
    _script(env)
    _new_task(app, "Tidy the README.", model="sonnet")
    app.patch("/api/settings", {"memory_flush_model": "haiku"})
    _new_task(app, "Tidy the notebook.", user="data_scientist", model="sonnet")
    calls = env.flush_calls()
    assert [c["argv"][c["argv"].index("--model") + 1] for c in calls] == ["opus", "haiku"]


def test_a_done_task_without_a_line_of_pablo_runs_no_flush(app, env):
    # Constraint: AC6 — a done task whose chat holds no line of Pablo (a child task another AI user created) runs no flush
    #             session and counts no flush tokens.
    # Input: an Engineer task that waits on Pablo; a DevOps child task created for it, which becomes done.
    # Expected output: no flush call; the child's memory_flush_tokens 0 and no `knowledge` line.
    env.scenario(by_ai_user={"Engineer": {"status": "waiting_on_user"}, "DevOps": {"status": "done"}})
    parent = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "Ask DevOps.", "model": "opus"})
    app.wait_task(parent["id"])
    child = app.hub.tasks.create("devops", "opus", "check the deploy script", origin="ai_user", first_kind="ai_user",
                                 parent_task_id=parent["id"])
    _quiet(app)
    assert app.task(child["id"])["status"] == "done"
    assert env.flush_calls() == []
    assert app.task(child["id"])["memory_flush_tokens"] == 0 and _lines(app, child["id"]) == []


def test_the_first_flush_of_an_assigned_or_mentioned_task_reads_its_first_line(app, env):
    # Constraint: AC7 — the first line of a task started by assigning a ticket or by a mention holds Pablo's text, is
    #             read by its first flush and counts as a line of Pablo.
    # Input: a ticket assigned to the Engineer whose description holds a rule; a comment mentioning DevOps with a rule;
    #        both tasks become done in their first turn.
    # Expected output: one flush call per task; the first prompt holds the description, the second the comment; both
    #                  tickets are Pablo's, so each chat starts with the label of AgentHub handing Pablo's text (AC8).
    _script(env)
    _ticket_task(app, description="TICKET-RULE: from now on always write reports in HTML.")
    ticket = app.ticket("Other", "Nothing here.", assignee="pablo")
    app.comment(ticket["id"], "@DevOps MENTION-RULE: never restart nginx without asking me.")
    _quiet(app)
    prompts = [_prompt(c) for c in env.flush_calls()]
    assert len(prompts) == 2
    assert "TICKET-RULE" in prompts[0] and "MENTION-RULE" in prompts[1]
    assert all(_chat(p).startswith(HANDED_LABEL + "\n") for p in prompts)


# ---------------------------------------------------------------- the first message on a ticket an AI user created
def test_an_ai_users_ticket_is_context_under_its_writers_name(app, env):
    # Constraint: AC1, AC3 — on a ticket DevOps created, the flush shows the ticket's title and description under a label
    #             naming DevOps and no label of Pablo; Pablo's message in the task stays his.
    # Input: DevOps's ticket with TICKET-RULE in its description, assigned to the Engineer; the task becomes done; Pablo
    #        then writes PABLO-FACT in the task and it becomes done again.
    # Expected output: no flush session after the first turn; one after the second, whose chat starts with DevOps's label,
    #                  the key, the title and the description; TICKET-RULE once; no label of AgentHub handing Pablo's
    #                  text; "[Pablo]" followed by PABLO-FACT.
    ticket_id = _ai_ticket(app, description="TICKET-RULE: every list page has 50 rows.")
    _script(env, message="REPLY")
    task_id = _assign(app, ticket_id)
    assert _chats(env, task_id) == []
    _say(app, task_id, "PABLO-FACT: from now on answer me in Spanish.")
    [chat] = _chats(env, task_id)
    assert chat.startswith(
        f"{DEVOPS_TICKET_LABEL}\nAH-{ticket_id} — Paginate the reports\n\nTICKET-RULE: every list page has 50 rows.\n\n"
    )
    assert chat.count("TICKET-RULE") == 1 and HANDED_LABEL not in chat
    assert "[Pablo]\nPABLO-FACT: from now on answer me in Spanish." in chat


def test_an_assigned_ai_users_ticket_without_a_word_of_pablo_runs_no_flush(app, env):
    # Constraint: AC2 — a task on DevOps's ticket in which Pablo wrote nothing runs no flush session and counts no tokens.
    # Input: DevOps's ticket, no comment, assigned to the Engineer; the task becomes done; Pablo writes nothing.
    # Expected output: the task done; no flush call for it; memory_flush_tokens 0; no row of it in GET /api/memory-flushes.
    ticket_id = _ai_ticket(app, description="TICKET-RULE: every list page has 50 rows.")
    _script(env, message="REPLY")
    task_id = _assign(app, ticket_id)
    task = app.task(task_id)
    assert task["status"] == "done" and task["memory_flush_tokens"] == 0
    assert _chats(env, task_id) == []
    assert task_id not in [s["task_id"] for s in app.get("/api/memory-flushes")["sessions"]]


def test_a_mention_on_an_ai_users_ticket_keeps_pablos_comment_apart_from_the_ticket(app, env):
    # Constraint: AC4, AC5 — on DevOps's ticket, Pablo's mention comment is a line of Pablo, and the ticket's title and
    #             description stand apart from it under a label naming DevOps.
    # Input: DevOps's ticket with TICKET-RULE in its description; Pablo comments "@Engineer MENTION-TEXT …".
    # Expected output: one flush session. Its chat starts with DevOps's label and the ticket, then "[Pablo, ticket
    #                  comment]" and the comment; MENTION-TEXT once, after TICKET-RULE; no label of AgentHub handing
    #                  Pablo's text.
    ticket_id = _ai_ticket(app, description="TICKET-RULE: every list page has 50 rows.")
    _script(env, message="REPLY")
    [task_id] = app.comment(ticket_id, "@Engineer MENTION-TEXT: how many reports does the page load today?")["started"]
    app.wait_task(task_id)
    app.wait_idle()
    [chat] = _chats(env, task_id)
    assert chat.startswith(f"{DEVOPS_TICKET_LABEL}\nAH-{ticket_id} — Paginate the reports\n\nTICKET-RULE")
    assert "[Pablo, ticket comment]\n@Engineer MENTION-TEXT: how many reports does the page load today?" in chat
    assert chat.count("MENTION-TEXT") == 1 and chat.index("TICKET-RULE") < chat.index("MENTION-TEXT")
    assert HANDED_LABEL not in chat


def test_a_comment_delivered_to_a_task_on_an_ai_users_ticket_is_pablos_once(app, env):
    # Constraint: AC3 — Pablo's comment delivered to a task on DevOps's ticket is a line of Pablo, shown once.
    # Input: DevOps's ticket assigned to the Engineer; after the first turn Pablo comments COMMENT-FACT without a mention.
    # Expected output: one flush session; "[Pablo, ticket comment]" followed by COMMENT-FACT, once; the chat starts with
    #                  DevOps's label.
    ticket_id = _ai_ticket(app)
    _script(env, message="REPLY")
    task_id = _assign(app, ticket_id)
    app.comment(ticket_id, "COMMENT-FACT: the reports go to the shared folder.")
    app.wait_task(task_id)
    app.wait_idle()
    [chat] = _chats(env, task_id)
    assert chat.startswith(DEVOPS_TICKET_LABEL + "\n")
    assert "[Pablo, ticket comment]\nCOMMENT-FACT: the reports go to the shared folder." in chat
    assert chat.count("COMMENT-FACT") == 1


def test_pablos_comments_before_the_assignment_of_an_ai_users_ticket_are_his_lines(app, env):
    # Constraint: AC6 (spec Q1 as assumed) — Pablo's comments on DevOps's ticket before its assignment are lines of Pablo;
    #             an AI user's comment is in no line.
    # Input: DevOps's ticket; a comment of DevOps (AI-COMMENT); Pablo's comment COMMENT-RULE without a mention; then the
    #        Engineer assigned; Pablo writes nothing in the task.
    # Expected output: one flush session; "[Pablo, ticket comment]" followed by COMMENT-RULE after the ticket line;
    #                  AI-COMMENT nowhere in the prompt.
    ticket_id = _ai_ticket(app)
    filer = app.get(f"/api/tickets/{ticket_id}")["created_by_task_id"]
    app.hub.tickets.post_ai_comment(ticket_id, "devops", "AI-COMMENT: the page uses LIMIT and OFFSET.", filer)
    app.comment(ticket_id, "COMMENT-RULE: from now on reports are written in HTML.")
    _script(env, message="REPLY")
    task_id = _assign(app, ticket_id)
    [call] = [c for c in env.flush_calls() if _prompt(c).startswith(f"Task {task_id} of ")]
    chat = _chat(_prompt(call))
    assert chat.startswith(DEVOPS_TICKET_LABEL + "\n")
    assert "[Pablo, ticket comment]\nCOMMENT-RULE: from now on reports are written in HTML." in chat
    assert "AI-COMMENT" not in _prompt(call)


def test_the_creator_that_receives_its_own_ticket_is_named_as_its_writer(app, env):
    # Constraint: AC7 — the Engineer's ticket assigned to the Engineer names the Engineer, not Pablo, as its writer.
    # Input: a ticket filed by an Engineer task, assigned to the Engineer; Pablo then writes a message in the task.
    # Expected output: the chat starts with "… written by the AI user Engineer, not by Pablo"; no label of AgentHub
    #                  handing Pablo's text.
    ticket_id = _ai_ticket(app, ai_user="engineer")
    _script(env, message="REPLY")
    task_id = _assign(app, ticket_id)
    _say(app, task_id, "PABLO-FACT: from now on answer me in Spanish.")
    [chat] = _chats(env, task_id)
    assert chat.startswith("[AgentHub, showing the ticket as context: written by the AI user Engineer, not by Pablo]\n")
    assert HANDED_LABEL not in chat


def test_the_second_flush_reads_only_what_came_after_the_first(app, env):
    # Constraint: AC8 — the second flush of a task reads Pablo's lines and the replies written after the first flush only.
    # Input: an Engineer task done twice, each time with its own message and reply.
    # Expected output: the second prompt holds the second message and reply and neither of the first.
    _script(env, message="REPLY-ONE")
    task_id = _new_task(app, "PABLO-ONE: write the report.")
    _script(env, message="REPLY-TWO")
    _say(app, task_id, "PABLO-TWO: add a summary.")
    first, second = [_prompt(c) for c in env.flush_calls()]
    assert "PABLO-ONE" in first and "REPLY-ONE" in first
    assert "PABLO-TWO" in second and "REPLY-TWO" in second
    assert "PABLO-ONE" not in second and "REPLY-ONE" not in second


def test_after_a_failed_flush_the_next_one_reads_that_chat_again(app, env):
    # Constraint: spec (resolved) — a failed flush is not "the last flush": the next flush reads that chat again.
    # Input: an Engineer task done; its flush fails; a second message; the task done again.
    # Expected output: the second prompt holds the first message too.
    _script(env, flush={"error": "the flush session broke"})
    task_id = _new_task(app, "PABLO-ONE: write the report.")
    _script(env)
    _say(app, task_id, "PABLO-TWO: add a summary.")
    second = _prompt(env.flush_calls()[1])
    assert "PABLO-ONE" in second and "PABLO-TWO" in second


# ---------------------------------------------------------------- what is saved, and where
def test_the_html_rule_is_saved_pushed_and_in_the_next_tasks_instructions(app, env):
    # Constraint: AC9 — the ticket's example: the fact, the date and the task's id in a `learned_` file of the Engineer,
    #             on main of the private remote, and in the instructions of the next Engineer task.
    # Input: "From now on always write reports in HTML, never markdown." in an Engineer task; the flush saves it.
    # Expected output: knowledge/engineer/learned_reports.md holds the fact, today's date and "task <id>"; the remote's
    #                  file is the same; the next Engineer task's instructions hold the fact.
    fact = "Reports are always written in HTML, never in markdown."
    _script(env, flush={"changes": [_save("engineer", "learned_reports.md", fact, "Reports in HTML.")]})
    task_id = _new_task(app, "Write the weekly report. From now on always write reports in HTML, never markdown.")
    text = (env.private / "knowledge" / "engineer" / "learned_reports.md").read_text()
    assert text == f"{fact}\n\n_Learned on {_today()} from task {task_id}._\n"
    assert _git(env.private_remote, "show", "main:knowledge/engineer/learned_reports.md") == text.strip()
    _script(env, status="waiting_on_user")
    _new_task(app, "Write the monthly report.")
    instructions = [c["argv"][c["argv"].index("--append-system-prompt") + 1] for c in env.calls()]
    assert fact not in instructions[0] and fact in instructions[1]


def test_a_fact_goes_to_the_own_or_the_shared_knowledge_base(app, env):
    # Constraint: AC10 — a fact about the own role is saved in the own knowledge base, a fact for everybody in `shared`.
    # Input: one flush that saves one file for `engineer` and one for `shared`.
    # Expected output: the two files in knowledge/engineer/ and knowledge/shared/.
    _script(env, flush={"changes": [_save("engineer", "learned_tests.md", "Write tests first.", "Tests first."),
                                    _save("shared", "learned_language.md", "Answer Pablo in Spanish.", "Spanish.")]})
    _new_task(app, "From now on write tests first, and everybody answers me in Spanish.")
    assert _learned(env) == ["engineer/learned_tests.md", "shared/learned_language.md"]


def test_the_flush_reads_only_the_own_and_the_shared_knowledge_base(app, env):
    # Constraint: AC11 — the flush's input holds the files of the task's own knowledge base and of `shared`, and nothing of
    #             another AI user's.
    # Input: a marker in an Engineer file, a shared file and a DevOps file (created in Settings); an Engineer task done.
    # Expected output: the prompt holds the first two markers, not the DevOps one; the Engineer's file is marked not the
    #                  flush's.
    app.post("/api/knowledge/engineer", {"name": "notes.md", "content": "ENGINEER-MARKER\n"})
    app.post("/api/knowledge/shared", {"name": "house.md", "content": "SHARED-MARKER\n"})
    app.post("/api/knowledge/devops", {"name": "sudo.md", "content": "DEVOPS-MARKER\n"})
    _script(env)
    _new_task(app, "From now on keep notes.")
    prompt = _prompt(env.flush_calls()[0])
    assert "ENGINEER-MARKER" in prompt and "SHARED-MARKER" in prompt and "DEVOPS-MARKER" not in prompt
    assert "## engineer/notes.md (not yours: never change it)" in prompt


def test_a_fact_about_another_role_is_handed_over_or_not_saved(app, env):
    # Constraint: AC12, AC24 — a fact about another role is saved nowhere; "Handed to …" when a task this task created
    #             for that AI user takes it, else "Not saved, …"; no comment either way.
    # Input: an Engineer task on a ticket that created a DevOps and a Data Scientist task; another task's DevOps child;
    #        the flush names four facts about DevOps: with the own DevOps child, with 0, with the other parent's child,
    #        with the Data Scientist child.
    # Expected output: one "Handed to DevOps (task <child>)" line and three "Not saved" lines; no file; no comment.
    env.scenario(status="waiting_on_user")
    ticket, parent_id = _ticket_task(app)
    other_id = _new_task(app, "other work")
    ops = app.hub.tasks.create("devops", "opus", "never restart nginx", origin="ai_user", first_kind="ai_user", parent_task_id=parent_id)
    ds = app.hub.tasks.create("data_scientist", "opus", "profile it", origin="ai_user", first_kind="ai_user", parent_task_id=parent_id)
    foreign = app.hub.tasks.create("devops", "opus", "other", origin="ai_user", first_kind="ai_user", parent_task_id=other_id)
    _quiet(app)
    before = _tree(env)
    _script(env, flush={"other_roles": [_role("One.", ops["id"]), _role("Two."), _role("Three.", foreign["id"]),
                                        _role("Four.", ds["id"])]})
    _say(app, parent_id, "DevOps never restarts nginx without asking me.")
    _quiet(app)
    assert _lines(app, parent_id) == [
        f"Handed to DevOps (task {ops['id']}): One.",
        "Not saved, concerns DevOps, and no task was created for it: Two.",
        "Not saved, concerns DevOps, and no task was created for it: Three.",
        "Not saved, concerns DevOps, and no task was created for it: Four.",
    ]
    assert _tree(env) == before
    assert _knowledge_comments(app, ticket["id"]) == []


def test_the_flush_reads_the_tasks_this_task_created(app, env):
    # Constraint: AC13 — the flush's input holds, for each task this task created, the AI user, its id and the request,
    #             without the note AgentHub appended.
    # Input: an Engineer task whose session created a DevOps task (ChildTasks.create), then the task done.
    # Expected output: the prompt holds "DevOps", the child's id and the request, and not AgentHub's note.
    env.scenario(status="waiting_on_user")
    parent_id = _new_task(app, "Ask DevOps.")
    child, _ = app.hub.children.create(app.hub.tasks.get(parent_id), "DevOps", "REQUEST-TEXT: check the deploy script")
    _quiet(app)
    _script(env)
    _say(app, parent_id, "Thanks, that is all.")
    _quiet(app)
    prompt = _prompt(env.flush_calls()[-1])
    assert f"## Task {child['id']}, for DevOps (`devops`)\n\nREQUEST-TEXT: check the deploy script" in prompt
    assert "asked you this from task" not in prompt


def test_nothing_lasting_writes_nothing(app, env):
    # Constraint: AC15 — a flush that answers nothing to save writes no file, makes no commit, shows no line, posts no comment.
    # Input: a ticket's Engineer task done; the flush answers two empty lists.
    # Expected output: no learned_ file; the remote's head as after the turn; no knowledge line; no knowledge comment.
    _script(env, status="waiting_on_user")
    ticket, task_id = _ticket_task(app)
    head = _git(env.private_remote, "rev-parse", "main")
    _script(env, flush={"changes": [], "other_roles": []})
    _say(app, task_id, "thanks, also add a summary")
    assert len(env.flush_calls()) == 1
    assert _learned(env) == [] and _git(env.private_remote, "rev-parse", "main") == head
    assert _lines(app, task_id) == [] and _knowledge_comments(app, ticket["id"]) == []


def test_a_contradicting_fact_replaces_the_flushs_file(app, env):
    # Constraint: AC16 — a new fact that contradicts one in a `learned_` file replaces that file, with its date and task;
    #             no second file.
    # Input: one task's flush saves "reports in HTML"; a second task's flush saves "reports in markdown" to the same file.
    # Expected output: one learned_ file holding the markdown rule and "task <second id>", not the HTML rule.
    _script(env, flush={"changes": [_save("engineer", "learned_reports.md", "Reports in HTML.", "HTML.")]})
    _new_task(app, "Always HTML.")
    _script(env, flush={"changes": [_save("engineer", "learned_reports.md", "Reports in markdown again.", "Markdown.")]})
    second = _new_task(app, "Write reports in markdown again.")
    assert _learned(env) == ["engineer/learned_reports.md"]
    text = (env.private / "knowledge" / "engineer" / "learned_reports.md").read_text()
    assert "Reports in markdown again." in text and f"task {second}." in text and "HTML" not in text


def test_a_fact_contradicting_a_file_of_pablo_leaves_that_file(app, env):
    # Constraint: AC17 — a fact that contradicts a file that is not the flush's is saved in a `learned_` file, the other
    #             file stays byte-identical and the line names it.
    # Input: Pablo's knowledge/engineer/reports.md says markdown; the flush saves HTML with `contradicts` naming it.
    # Expected output: reports.md unchanged; the learned_ file exists; the line names `engineer/reports.md`.
    app.post("/api/knowledge/engineer", {"name": "reports.md", "content": "Reports in markdown.\n"})
    before = (env.private / "knowledge" / "engineer" / "reports.md").read_bytes()
    _script(env, flush={"changes": [_save("engineer", "learned_reports.md", "Reports in HTML.", "HTML.", "engineer/reports.md")]})
    task_id = _new_task(app, "From now on always HTML.")
    assert (env.private / "knowledge" / "engineer" / "reports.md").read_bytes() == before
    assert _learned(env) == ["engineer/learned_reports.md"]
    assert _lines(app, task_id) == [
        "Saved to knowledge base: engineer/learned_reports.md: HTML. It contradicts `engineer/reports.md`, which the flush does not change."]


def test_a_fact_a_file_already_states_is_not_written_again(app, env):
    # Constraint: AC18 — when a file already states the fact, nothing is written; the comparison leaves the stamp out.
    # Input: knowledge/engineer/learned_tests.md holds the fact with an older stamp; the flush saves the same fact.
    # Expected output: the file's bytes unchanged; no line; the remote's head as after the turn.
    app.post("/api/knowledge/engineer", {"name": "learned_tests.md",
                                         "content": "Write tests first.\n\n_Learned on 2026-01-02 from task 3._\n"})
    before = (env.private / "knowledge" / "engineer" / "learned_tests.md").read_bytes()
    _script(env, flush={"changes": [_save("engineer", "learned_tests.md", "Write tests first.\n", "Tests first.")]})
    task_id = _new_task(app, "As always: tests first.")
    assert (env.private / "knowledge" / "engineer" / "learned_tests.md").read_bytes() == before
    assert _lines(app, task_id) == []


def test_a_password_from_the_chat_reaches_no_file_line_comment_or_commit(app, env):
    # Constraint: AC19 — a value the chat gives as a password reaches no file the flush writes, no line, no comment.
    # Input: Pablo writes "the deploy password is `hunter2-XYZ`" in a ticket's task; the flush answers it in a content,
    #        in a sentence and in a fact about another role, beside one clean save.
    # Expected output: only the clean file is written; no file, commit, line, comment or flush list holds the value;
    #                  one note line says a fact was not saved.
    _script(env, status="waiting_on_user")
    ticket, task_id = _ticket_task(app)
    _script(env, message="Deployed.", flush={
        "changes": [_save("engineer", "learned_password.md", f"The deploy password is {SECRET}.", "Where it is."),
                    _save("shared", "learned_days.md", "Deploys wait for Pablo.", f"Password {SECRET}."),
                    _save("engineer", "learned_rule.md", "Deploy only after Pablo says so.", "Deploys wait.")],
        "other_roles": [_role(f"DevOps uses {SECRET}.")]})
    _say(app, task_id, f"The deploy password is `{SECRET}`. From now on deploy only after I say so.")
    assert _learned(env) == ["engineer/learned_rule.md"]
    for p in env.private.rglob("*"):
        assert not (p.is_file() and ".git" not in p.parts and SECRET.encode() in p.read_bytes()), p
    assert SECRET not in _git(env.private_remote, "log", "--all", "-p")
    events = app.task(task_id)["events"]
    assert [e["kind"] for e in events if e["kind"] != "user" and SECRET in e["text"]] == []
    assert not any(SECRET in c["body"] for c in app.get(f"/api/tickets/{ticket['id']}")["comments"] if c["author_id"] != "pablo")
    assert SECRET not in json.dumps(app.get("/api/memory-flushes"))
    assert _lines(app, task_id, "error") == [
        "Memory flush: a fact was not saved, because it held a value the chat gives as a password, token or key."]


def test_a_flush_changes_only_learned_files_of_the_two_knowledge_bases(app, env):
    # Constraint: AC20 — whatever the session answers, every file of private/ not named learned_ stays byte-identical and
    #             nothing is written outside the own and the shared knowledge base.
    # Input: Pablo's files in three knowledge bases and a symlink learned_link.md to agents.md; one Engineer task done
    #        seven times, each flush answering one forbidden change (beside a valid one where it says so).
    # Expected output: after each, every non-learned file has its hash; no learned_ file is added; one failure line each.
    for base, name in [("engineer", "notes.md"), ("devops", "sudo.md"), ("shared", "house.md")]:
        app.post(f"/api/knowledge/{base}", {"name": name, "content": f"{base} file of Pablo\n"})
    link = env.private / "knowledge" / "engineer" / "learned_link.md"
    link.symlink_to(env.private / "agents.md")
    app.hub.knowledge.baseline()
    before = _tree(env)
    learned_before = _learned(env)
    answers = [
        [_save("engineer", "notes.md", "overwritten", "A rule.")],
        [_save("engineer", "../../agents.md", "overwritten", "A rule.")],
        [_save("engineer", "sub/learned_x.md", "text", "A rule.")],
        [_save("devops", "learned_nginx.md", "text", "A rule.")],
        [_save("nobody", "learned_x.md", "text", "A rule.")],
        [_save("engineer", "learned_link.md", "overwritten", "A rule.")],
        [_save("engineer", "learned_ok.md", "fine", "A rule."), _remove("shared", "house.md", "Taken back.")],
    ]
    task_id = None
    for n, changes in enumerate(answers, 1):
        _script(env, flush={"changes": changes})
        if task_id is None:
            task_id = _new_task(app, f"Step {n}: from now on keep a note.")
        else:
            _say(app, task_id, f"Step {n}: from now on keep a note.")
        assert _tree(env) == before, f"answer {n}"
        assert _learned(env) == learned_before, f"answer {n}"
    failures = _lines(app, task_id, "error")
    assert len(failures) == len(answers)
    assert all(f.startswith("Memory flush failed: its result was refused: change ") for f in failures)


def test_the_lines_and_one_comment_of_a_flush_that_saved_and_removed(app, env):
    # Constraint: AC21, AC23, AC24 — one line per file saved or removed, also after a restart; one comment of kind
    #             knowledge on the ticket holding the lines, in Activity; no turn, status done, title and updated_at as
    #             before. On a task without a ticket: the lines only.
    # Input: a ticket's Engineer task done; its flush saves two files and removes learned_old.md (made in Settings);
    #        then the same on a task without a ticket.
    # Expected output: three lines; one comment with the same three lines; the same after rebuild(); no knowledge
    #                  comment for the task without a ticket.
    app.post("/api/knowledge/shared", {"name": "learned_old.md", "content": "Old rule.\n"})
    _script(env, status="waiting_on_user")
    ticket, task_id = _ticket_task(app)
    flush = {"changes": [_save("engineer", "learned_a.md", "Rule A.", "A."), _save("shared", "learned_b.md", "Rule B.", "B."),
                         _remove("shared", "learned_old.md", "Old is gone.")]}
    expected = ["Saved to knowledge base: engineer/learned_a.md: A.", "Saved to knowledge base: shared/learned_b.md: B.",
                "Removed from knowledge base: shared/learned_old.md: Old is gone."]
    _script(env, flush=flush)
    app.post(f"/api/tasks/{task_id}/messages", {"text": "From now on rules A and B; forget the old one."})
    app.wait_task(task_id)
    done = app.task(task_id)
    turns = len(env.calls())
    app.wait_idle()
    assert _lines(app, task_id) == expected
    [comment] = _knowledge_comments(app, ticket["id"])
    assert comment["body"] == "\n".join(expected)
    assert comment["id"] in [i["comment"]["id"] for i in app.get("/api/activity")["items"]]
    after = app.task(task_id)
    assert len(env.calls()) == turns and after["status"] == "done"
    assert (after["title"], after["updated_at"]) == (done["title"], done["updated_at"])
    again = app.rebuild()
    try:
        assert _lines(again, task_id) == expected
    finally:
        again.hub.shutdown()


def test_a_flush_on_a_task_without_a_ticket_posts_no_comment(app, env):
    # Constraint: AC23 — on a task without a ticket a flush shows its lines only.
    # Input: an Engineer task without a ticket; its flush saves a file.
    # Expected output: one "Saved" line; no comment anywhere.
    _script(env, flush={"changes": [_save("engineer", "learned_a.md", "Rule A.", "A.")]})
    task_id = _new_task(app, "From now on rule A.")
    assert _lines(app, task_id) == ["Saved to knowledge base: engineer/learned_a.md: A."]
    assert app.get("/api/activity")["items"] == []


@pytest.mark.parametrize("flush, reason", [
    ({"error": "Not logged in · Please run /login"}, "Not logged in · Please run /login"),
    ({"rate_limited": True}, "usage limit reached; it resets at "),
    ({"sleep": 3}, "no answer within 1 s"),
    ({"no_structured_output": True}, "its result was refused: the result is not an object with the lists `changes` and `other_roles`"),
])
def test_a_failed_flush_leaves_the_task_done_and_says_why(app, env, monkeypatch, flush, reason):
    # Constraint: AC27 — a flush that fails (login, usage limit, time-out, unreadable result) leaves the task done, shows
    #             one line saying why, posts no comment, and that line never reaches the AI user.
    # Input: a ticket's Engineer task done; its flush fails as given (time-out patched to 1 s); then a next turn and a
    #        replacement session.
    # Expected output: status done; one error line "Memory flush failed: <reason>"; no knowledge comment; the next turn's
    #                  prompt and the replacement session's history hold no "Memory flush".
    monkeypatch.setattr(sessions, "FLUSH_TIMEOUT_S", 1)
    _script(env, status="waiting_on_user")
    ticket, task_id = _ticket_task(app)
    _script(env, flush=flush)
    _say(app, task_id, "From now on always HTML.")
    assert app.task(task_id)["status"] == "done"
    [line] = _lines(app, task_id, "error")
    assert line.startswith(f"Memory flush failed: {reason}")
    assert _knowledge_comments(app, ticket["id"]) == []
    _script(env, status="waiting_on_user", session_gone=True)
    _say(app, task_id, "Go on.")
    assert not any("Memory flush" in c["argv"][-1] for c in env.calls())


def test_a_refused_push_keeps_the_files_lines_and_comment(app, env):
    # Constraint: AC27, spec Q3 — when the push of private/ fails after the files were written, the files, the lines and
    #             the comment stay, and one failure line says the files were not pushed.
    # Input: the remote refuses every update; a ticket's Engineer task done; its flush saves one file.
    # Expected output: the file on the disk; the "Saved" line, one knowledge comment, and a failure line naming the push.
    _script(env, status="waiting_on_user")
    ticket, task_id = _ticket_task(app)
    hook = env.private_remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused by the test >&2\nexit 1\n")
    hook.chmod(0o755)
    _script(env, flush={"changes": [_save("engineer", "learned_a.md", "Rule A.", "A.")]})
    _say(app, task_id, "From now on rule A.")
    assert (env.private / "knowledge" / "engineer" / "learned_a.md").exists()
    assert _lines(app, task_id) == ["Saved to knowledge base: engineer/learned_a.md: A."]
    assert len(_knowledge_comments(app, ticket["id"])) == 1
    failures = [t for t in _lines(app, task_id, "error") if t.startswith("Memory flush failed")]
    assert len(failures) == 1 and "the files are saved in the private folder, but were not pushed: " in failures[0]


def test_the_switch_off_runs_no_flush(app, env):
    # Constraint: AC28 — with the switch off a done task runs no flush session, shows no line, counts no flush tokens.
    # Input: the switch off; an Engineer task done.
    # Expected output: no flush call; no knowledge or error line; memory_flush_tokens 0.
    app.patch("/api/settings", {"memory_flush": False})
    _script(env, flush={"changes": [_save("engineer", "learned_a.md", "Rule A.", "A.")]})
    task_id = _new_task(app, "From now on rule A.")
    assert env.flush_calls() == [] and _lines(app, task_id) == [] and _lines(app, task_id, "error") == []
    assert app.task(task_id)["memory_flush_tokens"] == 0


def test_a_message_during_a_flush_starts_the_next_turn_at_once(app, env):
    # Constraint: AC28 — a message sent while the task's flush runs starts the next turn without waiting for the flush.
    # Input: an Engineer task done; its flush sleeps 3 s; a message sent while it runs.
    # Expected output: the second turn ends while the flush is still running.
    _script(env, flush={"sleep": 3})
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "From now on rule A.", "model": "opus"})
    app.wait_task(task["id"])
    wait_for(lambda: env.flush_calls(), 10, "the flush to start")
    _script(env, status="waiting_on_user")
    app.post(f"/api/tasks/{task['id']}/messages", {"text": "One more thing."})
    app.wait_task(task["id"])
    assert len(env.calls()) == 2 and not app.hub.memory_flush.idle()
    app.wait_idle()


def test_flush_tokens_are_counted_apart_from_the_session(app, env):
    # Constraint: AC29 — a flush's tokens are in memory_flush_tokens of the task and its ticket, session_tokens is
    #             unchanged by it, and a failed flush's tokens count too.
    # Input: a ticket's Engineer task done with a flush reporting 60 tokens; then done again with a failed flush of 40.
    # Expected output: 60 then 100 on the task and the ticket; session_tokens as the turns alone make it.
    _script(env, status="waiting_on_user")
    ticket, task_id = _ticket_task(app)
    _script(env, flush={"report": 60})
    _say(app, task_id, "From now on rule A.")
    task = app.task(task_id)
    assert task["memory_flush_tokens"] == 60 and task["session_tokens"] == 200
    _script(env, flush={"error": "broke", "report": 40})
    _say(app, task_id, "And rule B.")
    task = app.task(task_id)
    assert task["memory_flush_tokens"] == 100 and task["session_tokens"] == 300
    assert app.get(f"/api/tickets/{ticket['id']}")["memory_flush_tokens"] == 100


# ---------------------------------------------------------------- the pure parts
def test_secret_values_finds_what_the_chat_gives_as_a_secret():
    # Constraint: AC19 — the values the chat gives as a password, token or key, by the rule of secret_values.
    # Input: sentences with a quoted value, a value after "is", ":" and "=", and sentences that only use the words.
    # Expected output: exactly the four values; nothing from the harmless sentences.
    texts = [
        "The deploy password is `hunter2-XYZ`. From now on deploy only after I say so.",
        "the API key: sk-abc123456 for staging",
        "token=ghp_ABCDEFGH1",
        'Use the passphrase "open sesame" here.',
        "The key point is to always use HTML. The token budget is fine.",
        "A secret is somethingalphabetic.",
    ]
    assert secret_values(texts) == {"hunter2-XYZ", "sk-abc123456", "ghp_ABCDEFGH1", "open sesame"}


def test_stamped_and_unstamped():
    # Constraint: AC16, AC18 — a saved file is the fact, a blank line and the stamp; the comparison leaves the stamp out.
    # Input: a content with an older stamp line, stamped again.
    # Expected output: one stamp, the new one; unstamped gives the fact alone.
    text = stamped("Rule A.\n\n_Learned on 2026-01-02 from task 3._\n", "2026-12-07", 41)
    assert text == "Rule A.\n\n_Learned on 2026-12-07 from task 41._\n"
    assert unstamped(text) == "Rule A."


def test_checked_answer_refuses_without_quoting_the_answer(tmp_path):
    # Constraint: AC19, AC20 — an answer that breaks a rule is refused as a whole; the reason names the rule and the
    #             position, never a value of the answer.
    # Input: answers with a value "VALUE-xyz" in the field that breaks the rule.
    # Expected output: FlushRefused each time; no reason holds "VALUE-xyz".
    good = _save("engineer", "learned_ok.md", "fine", "A rule.")
    bad_answers = [
        "VALUE-xyz",
        {"changes": [good] * 6, "other_roles": []},
        {"changes": [_save("VALUE-xyz", "learned_x.md", "t", "s")], "other_roles": []},
        {"changes": [_save("engineer", "VALUE-xyz.md", "t", "s")], "other_roles": []},
        {"changes": [good, _save("engineer", "learned_ok.md", "VALUE-xyz", "s")], "other_roles": []},
        {"changes": [_save("engineer", "learned_x.md", "", "VALUE-xyz")], "other_roles": []},
        {"changes": [_save("engineer", "learned_x.md", "x" * 4001, "VALUE-xyz")], "other_roles": []},
        {"changes": [{"action": "VALUE-xyz", "knowledge_base": "engineer", "file": "learned_x.md", "sentence": "s"}], "other_roles": []},
        {"changes": [], "other_roles": [_role("VALUE-xyz", ai_user="engineer")]},
        {"changes": [], "other_roles": [_role("VALUE-xyz", ai_user="VALUE-xyz")]},
    ]
    for answer in bad_answers:
        with pytest.raises(FlushRefused) as refused:
            checked_answer(answer, "engineer", ["devops", "data_scientist"], [], tmp_path, set())
        assert "VALUE-xyz" not in str(refused.value)
    checked = checked_answer({"changes": [good], "other_roles": [_role("s", 7)]}, "engineer", ["devops"],
                             [{"task_id": 7, "ai_user_id": "devops"}], tmp_path, set())
    assert [c.file for c in checked.changes] == ["learned_ok.md"] and checked.other_roles[0].task_id == 7
