"""Who created a ticket: Pablo, or an AI user and the task whose session filed it with `agenthub ticket create`;
what the AI user that is given the ticket is told; the create-ticket skill and the rules (fakes, HTTP)."""

import shlex

import pytest

from agenthub import cli


def _session_task(app, ai_user="data_scientist") -> dict:
    """A task of that AI user with no ticket, its first turn ended; the row holds its token."""
    task = app.post("/api/tasks", {"ai_user_id": ai_user, "message": "look into the cache", "model": "opus"})
    app.wait_task(task["id"])
    return app.hub.tasks.get(task["id"])


def _file(app, task: dict, body: dict, status: int = 200) -> dict:
    """POST /internal/tickets with the task's token, as `agenthub ticket create` sends it."""
    r = app.client.post("/internal/tickets", json=body, headers={"Authorization": f"Bearer {task['token']}"})
    assert r.status_code == status, r.text
    return r.json()


def _row(app, ticket_id: int) -> dict:
    return app.hub.db.one("SELECT created_by_id, created_by_task_id FROM tickets WHERE id = ?", (ticket_id,))


def _counts(app) -> tuple:
    db = app.hub.db
    return (db.value("SELECT COUNT(*) FROM tickets"), db.value("SELECT COUNT(*) FROM tasks"),
            [p["name"] for p in app.hub.projects.list_projects()])


def _reply(task: dict) -> str:
    return [e["text"] for e in task["events"] if e["kind"] == "reply"][-1]


def _run_in_session(live, env, *commands: str) -> str:
    """A Data Scientist task with no ticket runs the commands in its turn; the turn's reply holds their output."""
    env.scenario(commands=list(commands))
    task = live.post("/api/tasks", {"ai_user_id": "data_scientist", "message": "file it", "model": "opus"})
    return _reply(live.wait_task(task["id"]))


def _first_input(app, task_id: int) -> str:
    return app.wait_task(task_id)["events"][0]["text"]


# ---------------------------------------------------------------- the session's route (AC1 to AC7)
def test_a_session_files_a_ticket_for_pablo_in_the_first_stage(app):
    # Constraint: AC1 to AC4 — the ticket is Pablo's, in backlog, with the default model; its creator is the calling
    #             task's AI user and that task; no task starts; the board hears of it.
    # Input: default model set to sonnet; a Data Scientist task files title T, description D, project demo, labels a, b.
    # Expected output: the answer gives id, key and title; the API (single and list) and the row give the creator;
    #                  the task count is unchanged; a `tickets` event names the new ticket.
    app.patch("/api/settings", {"default_model": "sonnet"})
    task = _session_task(app)
    before = _counts(app)
    events = app.hub.events.subscribe()
    out = _file(app, task, {"title": "T", "description": "D", "project": "demo", "labels": ["a", "b"]})
    assert out == {"id": out["id"], "key": f"AH-{out['id']}", "title": "T"}
    t = app.get(f"/api/tickets/{out['id']}")
    assert {k: t[k] for k in ("title", "description", "project", "labels", "assignee_id", "stage", "model")} == {
        "title": "T", "description": "D", "project": "demo", "labels": ["a", "b"], "assignee_id": "pablo",
        "stage": "backlog", "model": "sonnet"}
    assert (t["created_by_id"], t["created_by_task_id"]) == ("data_scientist", task["id"]) and t["tasks"] == []
    listed = next(x for x in app.get("/api/tickets")["tickets"] if x["id"] == out["id"])
    assert (listed["created_by_id"], listed["created_by_task_id"]) == ("data_scientist", task["id"])
    assert _row(app, out["id"]) == {"created_by_id": "data_scientist", "created_by_task_id": task["id"]}
    assert _counts(app)[1] == before[1]
    seen = []
    while {"topic": "tickets", "id": out["id"]} not in seen:
        seen.append(events.get(timeout=5))
    app.hub.events.unsubscribe(events)


def test_without_a_project_the_ticket_has_none(app):
    # Constraint: AC5a — no project named: the ticket has no project, and none is registered.
    # Input: a body with title and description only.
    # Expected output: project null; the registered projects as before.
    task = _session_task(app)
    before = _counts(app)[2]
    out = _file(app, task, {"title": "No project here", "description": ""})
    assert app.get(f"/api/tickets/{out['id']}")["project"] is None and _counts(app)[2] == before


def test_a_bad_title_project_or_labels_creates_nothing(app):
    # Constraint: AC5 — an unknown project or an empty title is refused with a message, and nothing is created.
    # Input: project "nope", project "", title "", title of spaces, labels that are not a list of non-empty texts.
    # Expected output: 422 with the message each; no ticket, no task, no project.
    task = _session_task(app)
    before = _counts(app)
    assert _file(app, task, {"title": "x", "project": "nope"}, 422)["message"] == "no project named 'nope' is registered"
    assert "no project named ''" in _file(app, task, {"title": "x", "project": ""}, 422)["message"]
    for title in ("", "   "):
        assert _file(app, task, {"title": title, "description": "d"}, 422)["message"] == "a ticket needs a title"
    for labels in ("bug", [""], [1]):
        assert "labels" in _file(app, task, {"title": "x", "labels": labels}, 422)["message"]
    assert _counts(app) == before


def test_no_token_or_a_wrong_one_is_refused(app):
    # Constraint: AC6 — only a task's session can file a ticket.
    # Input: the route without an Authorization header, and with a token that belongs to no task.
    # Expected output: 401 "unknown task token" both times; no ticket.
    _session_task(app)
    before = _counts(app)
    r = app.client.post("/internal/tickets", json={"title": "x"})
    assert r.status_code == 401 and r.json()["message"] == "unknown task token"
    assert _file(app, {"token": "wrong"}, {"title": "x"}, 401)["message"] == "unknown task token"
    assert _counts(app) == before


def test_an_assignee_stage_model_or_new_project_is_refused(app, env):
    # Constraint: AC7 — a request with a task's token that names an assignee, a stage, a model or a new project
    #             is refused, and creates no ticket and registers no project.
    # Input: four bodies, each with one of assignee_id, stage, model, new_project.
    # Expected output: 422 naming the field each time; no ticket, task or project; no repository created.
    task = _session_task(app)
    before = _counts(app)
    for field, value in (("assignee_id", "engineer"), ("stage", "todo"), ("model", "haiku"),
                         ("new_project", {"name": "fresh"})):
        message = _file(app, task, {"title": "x", "description": "y", field: value}, 422)["message"]
        assert f"not {field}" in message and "goes to Pablo" in message
    assert _counts(app) == before
    assert not [c for c in env.gh_log() if c["argv"][:2] == ["repo", "create"]]


def test_a_child_task_and_a_task_without_a_ticket_can_file_a_ticket(app):
    # Constraint: settled in the spec — any task's session may file a ticket, a child task included.
    # Input: a Data Scientist task with no ticket, and a DevOps child task of it, each file a ticket.
    # Expected output: each ticket names its own AI user and task as the creator.
    parent = _session_task(app)
    child = app.hub.tasks.create("devops", "opus", "check the deploy", origin="ai_user", first_kind="ai_user",
                                 parent_task_id=parent["id"])
    app.wait_task(child["id"])
    by_parent = _file(app, parent, {"title": "From the parent"})
    by_child = _file(app, app.hub.tasks.get(child["id"]), {"title": "From the child"})
    assert _row(app, by_parent["id"]) == {"created_by_id": "data_scientist", "created_by_task_id": parent["id"]}
    assert _row(app, by_child["id"]) == {"created_by_id": "devops", "created_by_task_id": child["id"]}


# ---------------------------------------------------------------- Pablo's tickets and changes (AC10, AC11, AC13)
def test_a_ticket_from_the_ui_is_pablos_whatever_the_body_says(app):
    # Constraint: AC10 — the server sets the creator; a request cannot name one.
    # Input: POST /api/tickets with created_by_id engineer and created_by_task_id of an existing task.
    # Expected output: the answer, the list and the row say pablo and no task.
    task = _session_task(app, "engineer")
    t = app.ticket("From the form", created_by_id="engineer", created_by_task_id=task["id"])
    assert (t["created_by_id"], t["created_by_task_id"]) == ("pablo", None)
    listed = next(x for x in app.get("/api/tickets")["tickets"] if x["id"] == t["id"])
    assert (listed["created_by_id"], listed["created_by_task_id"]) == ("pablo", None)
    assert _row(app, t["id"]) == {"created_by_id": "pablo", "created_by_task_id": None}


def test_changing_a_ticket_keeps_its_creator(app):
    # Constraint: AC11 — a change of title, stage, assignee or model, and a refused change of project, keep the creator.
    # Input: a Data Scientist's ticket patched four times, each body also naming created_by_id pablo and no task;
    #        then a patch of its project.
    # Expected output: each change applied, the creator unchanged; the project patch refused with 422.
    task = _session_task(app)
    ticket_id = _file(app, task, {"title": "Filed", "project": "demo"})["id"]
    creator = {"created_by_id": "pablo", "created_by_task_id": None}
    for change in ({"title": "Renamed"}, {"stage": "todo"}, {"model": "haiku"}, {"assignee_id": "engineer"}):
        after = app.patch(f"/api/tickets/{ticket_id}", {**change, **creator})
        assert {k: after[k] for k in change} == change
        assert (after["created_by_id"], after["created_by_task_id"]) == ("data_scientist", task["id"])
    app.patch(f"/api/tickets/{ticket_id}", {"project": None, **creator}, status=422)
    assert _row(app, ticket_id) == {"created_by_id": "data_scientist", "created_by_task_id": task["id"]}
    app.wait_task(app.get(f"/api/tickets/{ticket_id}")["tasks"][0]["id"])


def test_a_ticket_written_by_the_previous_version_reads_as_pablos(app):
    # Constraint: AC13 — a ticket inserted with only the columns the version before this change wrote is accepted.
    # Input: the previous version's 10-column INSERT on the app's database.
    # Expected output: the API lists it as created by pablo with no task.
    ticket_id = app.hub.db.run(
        "INSERT INTO tickets (title, description, stage, position, assignee_id, model, project, labels, created_at, updated_at)"
        " VALUES ('old code', '', 'backlog', 1, 'pablo', 'opus', NULL, '[]', 'c', 'u')"
    )
    listed = next(x for x in app.get("/api/tickets")["tickets"] if x["id"] == ticket_id)
    assert (listed["created_by_id"], listed["created_by_task_id"]) == ("pablo", None)


# ---------------------------------------------------------------- the command (AC1, AC5 to AC9)
def test_the_command_files_a_ticket_that_search_finds(live, env):
    # Constraint: AC1 to AC3, AC9 — the command prints the key; the ticket is as on the route; search lists it.
    # Input: a Data Scientist task runs `agenthub ticket create … --project demo --label a --label b`, then
    #        `agenthub search "heliotrope-77"`.
    # Expected output: the reply holds "AH-1 created" and a search hit with the key and title; one task only.
    reply = _run_in_session(
        live, env,
        'agenthub ticket create --title "Cache finding heliotrope-77" --description "Found while checking."'
        " --project demo --label a --label b",
        'agenthub search "heliotrope-77"',
    )
    task_id = live.hub.db.value("SELECT id FROM tasks")
    assert 'AH-1 created: "Cache finding heliotrope-77"' in reply and "starts no work" in reply
    assert '- ticket title · ticket AH-1 "Cache finding heliotrope-77"' in reply
    t = live.get("/api/tickets/1")
    assert {k: t[k] for k in ("description", "project", "labels", "assignee_id", "stage", "model")} == {
        "description": "Found while checking.", "project": "demo", "labels": ["a", "b"], "assignee_id": "pablo",
        "stage": "backlog", "model": "opus"}
    assert (t["created_by_id"], t["created_by_task_id"]) == ("data_scientist", task_id)
    assert live.hub.db.value("SELECT COUNT(*) FROM tasks") == 1


def test_the_command_keeps_a_description_file_as_written(live, env, tmp_path):
    # Constraint: AC8, AC5a — the way the skill describes (`--description-file`) stores the text character for
    #             character; without --project the ticket has no project.
    # Input: a file of several lines with backticks, $HOME, $(date), a non-ASCII letter, trailing spaces and a
    #        final newline; the command names it, with no --project.
    # Expected output: the stored description equals the file's text; the project is null.
    text = ("## Goal\n\nRetry `cache.get($KEY)` when it fails; see $HOME and $(date).  \n\n"
            "## Acceptance criteria\n\n- WHEN the cache is down THEN the café page still loads\n")
    path = tmp_path / "ticket.md"
    path.write_bytes(text.encode("utf-8"))
    reply = _run_in_session(live, env, f"agenthub ticket create --title 'Exact text' --description-file {shlex.quote(str(path))}")
    assert "AH-1 created" in reply
    t = live.get("/api/tickets/1")
    assert t["description"] == text and t["project"] is None


def test_the_command_refuses_bad_input_and_creates_nothing(live, env, monkeypatch):
    # Constraint: AC5, AC6, AC7 — each refusal says what is wrong, exits non-zero and creates nothing.
    # Input: in a session, an unknown project, an empty title, a missing description file, a wrong token, and the
    #        options --assignee, --stage, --model and --new-project; outside a session, cli.main with and without --title.
    # Expected output: the server's 422 or 401 message, or argparse's "unrecognized arguments"; SystemExit 2 without
    #                  --title, SystemExit with the "not set" message outside a session; no ticket, no new project.
    projects = [p["name"] for p in live.hub.projects.list_projects()]
    base = "agenthub ticket create --title x --description y"
    reply = _run_in_session(
        live, env,
        f"{base} --project nope; echo exit=$?",
        'agenthub ticket create --title "" --description y; echo exit=$?',
        "agenthub ticket create --title x --description-file /no/such/file.md; echo exit=$?",
        f"AGENTHUB_TASK_TOKEN=wrong {base}; echo exit=$?",
        *(f"{base} {option}; echo exit=$?" for option in
          ("--assignee engineer", "--stage todo", "--model haiku", "--new-project fresh")),
    )
    assert "agenthub: refused (422): no project named 'nope' is registered" in reply
    assert "agenthub: refused (422): a ticket needs a title" in reply
    assert "cannot read the description file /no/such/file.md" in reply
    assert "agenthub: refused (401): unknown task token" in reply
    assert reply.count("unrecognized arguments") == 4
    assert reply.count("exit=1") == 4 and reply.count("exit=2") == 4
    with pytest.raises(SystemExit) as no_title:
        cli.main(["ticket", "create", "--description", "y"])
    assert no_title.value.code == 2
    monkeypatch.delenv("AGENTHUB_URL", raising=False)
    monkeypatch.delenv("AGENTHUB_TASK_TOKEN", raising=False)
    with pytest.raises(SystemExit) as outside:
        cli.main(["ticket", "create", "--title", "x", "--description", "y"])
    assert "AGENTHUB_URL and AGENTHUB_TASK_TOKEN are not set" in str(outside.value.code)
    assert live.hub.db.value("SELECT COUNT(*) FROM tickets") == 0
    assert [p["name"] for p in live.hub.projects.list_projects()] == projects


# ---------------------------------------------------------------- what the receiving AI user is told (AC20 to AC22)
CREATED_BY_PABLO = "The ticket was created by the human user, Pablo."


def test_an_assigned_ai_users_input_names_the_ai_user_that_created_the_ticket(app):
    # Constraint: AC20 — the first input of the assigned AI user's task names the creator and its task.
    # Input: a ticket filed by a Data Scientist task, assigned to the Engineer.
    # Expected output: "created by the AI user Data Scientist from task <id>." without "that is you".
    task = _session_task(app)
    ticket_id = _file(app, task, {"title": "Filed by DS"})["id"]
    after = app.patch(f"/api/tickets/{ticket_id}", {"assignee_id": "engineer"})
    first = _first_input(app, after["tasks"][0]["id"])
    assert f"The ticket was created by the AI user Data Scientist from task {task['id']}." in first
    assert "that is you" not in first


def test_an_assigned_ai_users_input_names_pablo_as_the_creator(app):
    # Constraint: AC21 — a ticket Pablo created says so, assigned at creation or later.
    # Input: a ticket created with the Engineer as assignee; one created for Pablo and assigned to DevOps later.
    # Expected output: both first inputs hold "The ticket was created by the human user, Pablo."
    at_once = app.ticket("Assigned at once", assignee="engineer")
    assert CREATED_BY_PABLO in _first_input(app, at_once["tasks"][0]["id"])
    later = app.ticket("Assigned later")
    after = app.patch(f"/api/tickets/{later['id']}", {"assignee_id": "devops"})
    assert CREATED_BY_PABLO in _first_input(app, after["tasks"][0]["id"])


def test_a_hand_over_names_the_creator(app):
    # Constraint: AC22 — handing a whole ticket to a task that had one comment of it says who created the ticket.
    # Input: on a Data Scientist's ticket and on one of Pablo's, @Engineer in a comment, then the Engineer assigned.
    # Expected output: the hand-over notice of each mention task holds the creator sentence of AC20 or AC21.
    task = _session_task(app)
    filed = _file(app, task, {"title": "Filed by DS"})["id"]
    own = app.ticket("Pablo's own")["id"]
    expected = {filed: f"The ticket was created by the AI user Data Scientist from task {task['id']}.", own: CREATED_BY_PABLO}
    for ticket_id, sentence in expected.items():
        started = app.comment(ticket_id, "@Engineer please look")["started"]
        app.wait_task(started[0])
        app.patch(f"/api/tickets/{ticket_id}", {"assignee_id": "engineer"})
        notices = [e["text"] for e in app.wait_task(started[0])["events"] if e["kind"] == "notice"]
        assert "whole ticket" in notices[-1] and sentence in notices[-1]


def test_the_creator_that_receives_its_own_ticket_is_told_so(app):
    # Constraint: change 7 — an AI user cannot ask itself, so the input says the creator is this AI user.
    # Input: a ticket filed by a Data Scientist task, assigned to the Data Scientist.
    # Expected output: "… from task <id>: that is you, in another task."
    task = _session_task(app)
    ticket_id = _file(app, task, {"title": "Mine to do"})["id"]
    after = app.patch(f"/api/tickets/{ticket_id}", {"assignee_id": "data_scientist"})
    first = _first_input(app, after["tasks"][0]["id"])
    assert (f"The ticket was created by the AI user Data Scientist from task {task['id']}: that is you, in another task."
            in first)


# ---------------------------------------------------------------- the skill and the rules (AC18, AC19, AC23)
def test_new_and_open_tasks_learn_how_to_create_a_ticket_and_whom_to_ask(app, env):
    # Constraint: AC19, AC23 — a new task's instructions name the command and whom to ask about a ticket;
    #             AC18 — a task opened before the change gets the create-ticket skill at its next turn.
    # Input: a new task; its stored system prompt then replaced by a text without the rules; one more turn.
    # Expected output: the phrases in the first system prompt (whitespace collapsed: the rules file wraps its
    #                  lines); the skill linked into the workspace, naming when, how and the key in the message.
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "x", "model": "opus"})
    app.wait_task(task["id"])
    argv = next(c for c in env.calls() if "--json-schema" in c["argv"])["argv"]
    system = " ".join(argv[argv.index("--append-system-prompt") + 1].split())
    for phrase in ("agenthub ticket create", "goes to Pablo", "starts no work", "create-ticket",
                   "the ticket's creator included", "as a child task", "in the ticket's comments", "very important",
                   "his to decide"):
        assert phrase in system, phrase
    app.hub.db.run("UPDATE tasks SET system_prompt = 'You are an AI user of AgentHub.' WHERE id = ?", (task["id"],))
    app.post(f"/api/tasks/{task['id']}/messages", {"text": "again"})
    app.wait_task(task["id"])
    skill = app.config.tasks_dir / str(task["id"]) / "workspace" / ".claude" / "skills" / "create-ticket" / "SKILL.md"
    text = " ".join(skill.read_text().split()).lower()
    for phrase in ("name: create-ticket", "agenthub ticket create", "--description-file", "pablo asked", "separate work",
                   "goal", "what to build", "acceptance criteria", "key", "in your turn's `message`", "starts no work"):
        assert phrase in text, phrase
