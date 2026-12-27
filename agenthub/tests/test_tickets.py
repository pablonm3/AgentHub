"""Tickets, assignment hand-over, comment routing, a ticket's tasks and totals, Activity (HTTP, fakes)."""

import threading

import pytest

from agenthub.tests.conftest import wait_for


def _events(app, task_id):
    return app.task(task_id)["events"]


def _tasks_of(app, ticket_id):
    return app.get(f"/api/tickets/{ticket_id}")["tasks"]


def _mention_task(app, ticket_id, handle, text="please look"):
    out = app.comment(ticket_id, f"@{handle} {text}")
    assert len(out["started"]) == 1
    return app.wait_task(out["started"][0])


# ---------------------------------------------------------------- creation and projects
def test_bootstrap_lists_users_projects_and_choices(app):
    b = app.get("/api/bootstrap")
    assert [u["name"] for u in b["users"]] == ["Pablo", "Data Scientist", "Engineer", "DevOps"]
    assert [s["name"] for s in b["stages"]] == ["Backlog", "To do", "In progress", "In review", "Done"]
    assert b["models"] == ["fable", "opus", "sonnet", "haiku"] and b["default_model"] == "opus"
    assert {p["name"]: p["ready"] for p in b["projects"]} == {"demo": True, "draft": False}
    assert app.get("/api/tickets")["tickets"] == []


def test_create_keeps_the_project_and_refuses_bad_choices(app):
    t = app.ticket("With project", project="demo")
    assert t["project"] == "demo" and t["project_info"]["repo"]
    assert app.ticket("No project")["project"] is None
    body = {"title": "x", "description": "", "stage": "backlog", "assignee_id": "pablo", "model": "opus"}
    assert "exactly one" in app.post("/api/tickets", body, status=422)["message"]
    app.post("/api/tickets", {**body, "project": "nope"}, status=422)
    app.patch(f"/api/tickets/{t['id']}", {"project": None}, status=422)
    assert app.get(f"/api/tickets/{t['id']}")["project"] == "demo"


def test_new_project_without_url_exists_before_the_task_starts(app, env, monkeypatch):
    seen = {}
    original = app.hub.tasks.create

    def spy(*args, **kwargs):
        seen["projects"] = [p["name"] for p in app.hub.projects.list_projects()]
        seen["gh"] = [c["argv"][:3] for c in env.gh_log()]
        return original(*args, **kwargs)

    monkeypatch.setattr(app.hub.tasks, "create", spy)
    t = app.ticket("New one", assignee="engineer", new_project={"name": "fresh"})
    assert t["project"] == "fresh" and len(t["tasks"]) == 1
    assert "fresh" in seen["projects"] and ["repo", "create", "fresh"] in seen["gh"]
    first = app.wait_task(t["tasks"][0]["id"])
    assert "TODO" not in first["events"][0]["text"] and "template" in first["events"][0]["text"]


def test_new_project_with_url_exists_before_the_task_starts(app, env, monkeypatch, tmp_path):
    from agenthub import projects as projects_module
    from agenthub.tests.serve_fake import make_bare_repo

    remote = make_bare_repo(tmp_path / "given.git", {"README.md": "x"}, branch="trunk")
    monkeypatch.setattr(projects_module, "check_repo_url", lambda url: url)
    seen = {}
    original = app.hub.tasks.create

    def spy(*args, **kwargs):
        seen["projects"] = {p["name"]: p["default_base"] for p in app.hub.projects.list_projects()}
        return original(*args, **kwargs)

    monkeypatch.setattr(app.hub.tasks, "create", spy)
    t = app.ticket("Given", assignee="engineer", new_project={"name": "given", "repo_url": str(remote)})
    assert seen["projects"]["given"] == "trunk"
    assert env.gh_log() == []
    app.wait_task(t["tasks"][0]["id"])


def test_failed_registration_creates_no_ticket_and_no_task(app, env):
    env.gh_scenario(name_taken=True)
    out = app.post("/api/tickets", {"title": "x", "description": "", "stage": "backlog", "assignee_id": "engineer",
                                    "model": "opus", "new_project": {"name": "taken"}}, status=502)
    assert "already exists" in out["message"]
    assert app.get("/api/tickets")["tickets"] == [] and app.get("/api/tasks")["tasks"] == []
    assert "taken" not in [p["name"] for p in app.hub.projects.list_projects()]


def _new_project_body(name, repo_url=None):
    new_project = {"name": name, **({"repo_url": repo_url} if repo_url else {})}
    return {"title": "x", "description": "", "stage": "backlog", "assignee_id": "engineer", "model": "opus",
            "new_project": new_project}


def _nothing_created(app, name):
    return (app.get("/api/tickets")["tickets"] == [] and app.get("/api/tasks")["tasks"] == []
            and name not in [p["name"] for p in app.get("/api/bootstrap")["projects"]])


def _without_gh(app, tmp_path):
    app.config.gh_bin = str(tmp_path / "no-gh" / "gh")


def test_new_project_with_an_empty_repo_is_registered_on_main(app, monkeypatch, tmp_path):
    from agenthub import projects as projects_module
    from agenthub.tests.serve_fake import make_empty_repo

    remote = make_empty_repo(tmp_path / "empty.git")
    monkeypatch.setattr(projects_module, "check_repo_url", lambda url: url)
    t = app.ticket("Empty", new_project={"name": "empty", "repo_url": str(remote)})
    assert t["project"] == "empty"
    listed = {p["name"]: p["default_base"] for p in app.get("/api/bootstrap")["projects"]}
    assert listed["empty"] == "main"


def test_a_failed_first_push_creates_no_ticket_and_no_task(app, monkeypatch, tmp_path):
    from agenthub import projects as projects_module
    from agenthub.tests.serve_fake import make_empty_repo

    remote = make_empty_repo(tmp_path / "declined.git")
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    monkeypatch.setattr(projects_module, "check_repo_url", lambda url: url)
    out = app.post("/api/tickets", _new_project_body("declined", str(remote)), status=422)
    assert "first commit could not be pushed" in out["message"] and str(remote) in out["message"]
    assert _nothing_created(app, "declined")


@pytest.mark.parametrize("setup, expected", [
    ("ok", {"can_create": True, "reason": None}),
    ("missing", {"can_create": False, "reason": "not_installed"}),
    ("not_logged_in", {"can_create": False, "reason": "not_logged_in"}),
    ("auth_broken", {"can_create": False, "reason": "unknown"}),
])
def test_bootstrap_says_whether_this_machine_can_create_a_github_repo(app, env, tmp_path, setup, expected):
    if setup == "missing":
        _without_gh(app, tmp_path)
    elif setup != "ok":
        env.gh_scenario(**{setup: True})
    b = app.get("/api/bootstrap")
    assert b["github"] == expected
    assert {"users", "stages", "models", "default_model", "projects", "login", "server_time"} <= set(b)


@pytest.mark.parametrize("setup, text", [("missing", "not installed"), ("not_logged_in", "not logged in")])
def test_new_project_without_url_is_refused_when_gh_cannot_create(app, env, tmp_path, setup, text):
    if setup == "missing":
        _without_gh(app, tmp_path)
    else:
        env.gh_scenario(not_logged_in=True)
    out = app.post("/api/tickets", _new_project_body("nogh"), status=502)
    assert text in out["message"] and "enter a repo URL" in out["message"]
    assert not [c for c in env.gh_log() if c["argv"][:2] == ["repo", "create"]]
    assert _nothing_created(app, "nogh")


def test_first_prompt_states_the_project_or_its_absence(app, env):
    none = app.ticket("Free", assignee="engineer")
    with_project = app.ticket("On demo", assignee="devops", project="demo")
    free_input = app.wait_task(none["tasks"][0]["id"])["events"][0]["text"]
    demo_input = app.wait_task(with_project["tasks"][0]["id"])["events"][0]["text"]
    assert "no project" in free_input.lower() and "no harness run can be started" in free_input
    assert "project is demo" in demo_input


# ---------------------------------------------------------------- assignment (AC4, AC5, AC45)
def test_assignee_pablo_starts_nothing_and_a_later_ai_assignee_starts_a_task(app):
    t = app.ticket("Later", "Ticket body text")
    assert t["tasks"] == []
    after = app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
    assert len(after["tasks"]) == 1
    task = app.wait_task(after["tasks"][0]["id"])
    assert task["origin"] == "assignment" and "Ticket body text" in task["events"][0]["text"]


def test_assigning_an_ai_user_with_an_open_task_hands_the_ticket_over(app, env):
    for final in ("waiting_on_user", "done"):
        env.scenario(status=final)
        t = app.ticket(f"Hand-over {final}", "Describe the zebra-lantern plan.")
        mention = _mention_task(app, t["id"], "Engineer")
        assert mention["status"] == final
        replies_before = len([e for e in mention["events"] if e["kind"] == "reply"])
        after = app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
        assert [x["id"] for x in after["tasks"]] == [mention["id"]]
        assert after["tasks"][0]["status"] == "running"
        task = app.wait_task(mention["id"])
        notices = [e for e in task["events"] if e["kind"] == "notice"]
        assert "Describe the zebra-lantern plan." in notices[-1]["text"] and "whole ticket" in notices[-1]["text"]
        assert len([e for e in task["events"] if e["kind"] == "reply"]) == replies_before + 1
        resumed = [c for c in env.calls() if "--json-schema" in c["argv"]][-1]
        assert resumed["argv"][resumed["argv"].index("--resume") + 1] == mention["session_id"]
        assert "Hand-over" in resumed["argv"][-1]


def test_hand_over_to_a_running_task_is_queued(app, env):
    env.scenario(turns=[{"sleep": 1.0}, {}])
    t = app.ticket("Busy", "body")
    out = app.comment(t["id"], "@Engineer start")
    task_id = out["started"][0]
    app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
    queued = [e for e in _events(app, task_id) if e["kind"] == "notice"]
    assert queued[-1]["queued"] is True
    task = app.wait_task(task_id)
    assert len([e for e in task["events"] if e["kind"] == "reply"]) == 2
    assert len(_tasks_of(app, t["id"])) == 1


def test_assignment_after_archiving_starts_a_new_task(app, env):
    env.scenario(status="done")
    t = app.ticket("Archive then assign", "body")
    first = _mention_task(app, t["id"], "Engineer")
    app.post(f"/api/tasks/{first['id']}/archive")
    after = app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
    assert len(after["tasks"]) == 2 and after["tasks"][1]["origin"] == "assignment"
    app.wait_task(after["tasks"][1]["id"])


def test_reassigning_back_and_forth_keeps_one_task(app, env):
    t = app.ticket("Ping pong", "body", assignee="engineer")
    task_id = t["tasks"][0]["id"]
    app.wait_task(task_id)
    app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "pablo"})
    app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
    app.wait_task(task_id)
    before = len(_events(app, task_id))
    app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})  # the current assignee again: nothing
    assert len(_events(app, task_id)) == before
    tasks = _tasks_of(app, t["id"])
    assert len(tasks) == 1
    assert len([e for e in _events(app, task_id) if e["kind"] == "notice"]) == 2


def test_a_mention_and_an_assignment_at_the_same_moment_leave_one_task(app):
    t = app.ticket("Race", "body")
    barrier = threading.Barrier(2)
    errors = []

    def mention():
        barrier.wait()
        try:
            app.comment(t["id"], "@Engineer now")
        except AssertionError as e:
            errors.append(e)

    def assign():
        barrier.wait()
        try:
            app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
        except AssertionError as e:
            errors.append(e)

    threads = [threading.Thread(target=mention), threading.Thread(target=assign)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    assert len([x for x in _tasks_of(app, t["id"]) if x["ai_user_id"] == "engineer"]) == 1
    app.wait_idle()


# ---------------------------------------------------------------- comment routing
def test_plain_comment_goes_to_the_assignee_task_only(app):
    t = app.ticket("Routing", "body", assignee="engineer")
    engineer = app.wait_task(t["tasks"][0]["id"])
    devops = _mention_task(app, t["id"], "DevOps")
    devops_events = len(devops["events"])
    out = app.comment(t["id"], "plain words for the assignee")
    assert out["delivered_to"] == [engineer["id"]] and out["started"] == []
    assert app.task(engineer["id"])["status"] == "running" or app.hub.tasks.is_working(engineer["id"])
    task = app.wait_task(engineer["id"])
    assert "plain words for the assignee" in [e["text"] for e in task["events"] if e["kind"] == "user"]
    after = app.task(devops["id"])
    assert len(after["events"]) == devops_events and after["status"] == devops["status"]
    comment = [c for c in app.get(f"/api/tickets/{t['id']}")["comments"] if c["body"] == "plain words for the assignee"][0]
    assert comment["delivered_to"] == [{"task_id": engineer["id"], "ai_user_id": "engineer"}]


def test_plain_comment_reaches_no_task_when_the_assignee_has_none(app, env):
    t = app.ticket("Pablo's ticket", "body")
    engineer = _mention_task(app, t["id"], "Engineer")
    before = len(engineer["events"])
    out = app.comment(t["id"], "just a note")
    assert out == {**out, "delivered_to": [], "started": []}
    assert len(app.task(engineer["id"])["events"]) == before
    env.scenario(status="done")
    t2 = app.ticket("Archived assignee", "body", assignee="devops")
    done = app.wait_task(t2["tasks"][0]["id"])
    app.post(f"/api/tasks/{done['id']}/archive")
    out2 = app.comment(t2["id"], "a note on an archived task's ticket")
    assert out2["delivered_to"] == [] and out2["started"] == []
    assert len(_tasks_of(app, t2["id"])) == 1
    assert [c["body"] for c in app.get(f"/api/tickets/{t2['id']}")["comments"]][-1] == "a note on an archived task's ticket"


def test_mention_starts_a_comment_scoped_task_then_reuses_it(app, env):
    t = app.ticket("Mentions", "The ticket body.", assignee="engineer")
    engineer = app.wait_task(t["tasks"][0]["id"])
    engineer_events = len(engineer["events"])
    out = app.comment(t["id"], "@DevOps check the deploy script")
    assert out["delivered_to"] == []
    devops = app.wait_task(out["started"][0])
    first = devops["events"][0]["text"]
    assert "@DevOps check the deploy script" in first and "Only this comment was assigned to you" in first
    assert devops["origin"] == "mention"
    env.scenario(status="done")
    out2 = app.comment(t["id"], "@DevOps and the cron job too")
    assert out2["delivered_to"] == [devops["id"]] and out2["started"] == []
    done = app.wait_task(devops["id"])
    out3 = app.comment(t["id"], "@DevOps one more on a done task")
    assert out3["delivered_to"] == [devops["id"]]
    app.wait_task(devops["id"])
    assert len(_tasks_of(app, t["id"])) == 2
    assert len(app.task(engineer["id"])["events"]) == engineer_events
    assert done["status"] == "done"


def test_a_comment_mentioning_two_ai_users(app):
    t = app.ticket("Two", "body")
    engineer = _mention_task(app, t["id"], "Engineer")
    out = app.comment(t["id"], "@Engineer and @DataScientist please both look")
    assert out["delivered_to"] == [engineer["id"]] and len(out["started"]) == 1
    assert app.task(out["started"][0])["ai_user_id"] == "data_scientist"
    app.wait_idle()


def test_activity_reply_without_mention_goes_to_the_posting_task(app, env):
    t = app.ticket("Activity", "body", assignee="engineer")
    engineer = app.wait_task(t["tasks"][0]["id"])
    devops = _mention_task(app, t["id"], "DevOps")
    entry = [i for i in app.get("/api/activity")["items"] if i["task_id"] == devops["id"]][0]
    engineer_events = len(app.task(engineer["id"])["events"])
    out = app.comment(t["id"], "thanks, go on", reply_to=entry["comment"]["id"])
    assert out["delivered_to"] == [devops["id"]] and out["started"] == []
    app.wait_idle()
    assert len(app.task(engineer["id"])["events"]) == engineer_events
    # an entry of an archived task: the reply reaches no task
    env.scenario(status="done")
    app.comment(t["id"], "@DevOps finish up")
    app.wait_task(devops["id"])
    app.post(f"/api/tasks/{devops['id']}/archive")
    out2 = app.comment(t["id"], "after archive", reply_to=entry["comment"]["id"])
    assert out2["delivered_to"] == [] and out2["started"] == []


def test_activity_reply_with_mention_goes_only_to_the_mentioned(app):
    t = app.ticket("Activity mention", "body", assignee="devops")
    devops = app.wait_task(t["tasks"][0]["id"])
    entry = app.get("/api/activity")["items"][0]
    assert entry["task_id"] == devops["id"]
    before = app.task(devops["id"])
    out = app.comment(t["id"], "@Engineer take this one: kiwi-3 reply", reply_to=entry["comment"]["id"])
    assert out["delivered_to"] == [] and len(out["started"]) == 1
    engineer = app.wait_task(out["started"][0])
    out2 = app.comment(t["id"], "@Engineer second note kiwi-4", reply_to=entry["comment"]["id"])
    assert out2["delivered_to"] == [engineer["id"]] and out2["started"] == []
    app.wait_idle()
    after = app.task(devops["id"])
    assert len(after["events"]) == len(before["events"]) and after["status"] == before["status"]
    out3 = app.comment(t["id"], "@DevOps only you", reply_to=entry["comment"]["id"])
    assert out3["delivered_to"] == [devops["id"]]
    app.wait_idle()
    bodies = [c["body"] for c in app.get(f"/api/tickets/{t['id']}")["comments"]]
    assert "@Engineer take this one: kiwi-3 reply" in bodies and "@DevOps only you" in bodies


def test_a_mention_inside_an_ai_comment_starts_nothing(app):
    t = app.ticket("AI mention", "body")
    app.hub.tickets.add_comment(t["id"], "engineer", "@DevOps could you help?")
    assert _tasks_of(app, t["id"]) == []


# ---------------------------------------------------------------- a ticket's tasks and totals (AC46, AC47)
def test_a_ticket_lists_its_tasks_and_sums_their_tokens(app, env):
    t = app.ticket("Totals", "body", assignee="engineer")
    engineer = app.wait_task(t["tasks"][0]["id"])
    app.comment(t["id"], "second turn")
    engineer = app.wait_task(engineer["id"])
    env.scenario(status="done")
    devops = _mention_task(app, t["id"], "DevOps")
    app.post(f"/api/tasks/{devops['id']}/archive")
    app.hub.db.run(
        "INSERT INTO harness_runs (run_id, task_id, workflow, feature, project, status, input_tokens, output_tokens,"
        " started_at) VALUES ('x_1', ?, 'feature-v1', 'x', 'demo', 'paused', 1000, 2000, '2026-01-01T00:00:00Z')",
        (engineer["id"],),
    )
    other = app.ticket("Other", "body", assignee="data_scientist")
    app.wait_task(other["tasks"][0]["id"])
    free = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "no ticket", "model": "opus"})
    app.wait_task(free["id"])
    detail = app.get(f"/api/tickets/{t['id']}")
    tasks = {x["id"]: x for x in detail["tasks"]}
    assert set(tasks) == {engineer["id"], devops["id"]}
    assert tasks[devops["id"]]["status"] == "archived"
    assert detail["session_tokens"] == app.task(engineer["id"])["session_tokens"] + app.task(devops["id"])["session_tokens"]
    assert detail["session_tokens"] > 0
    assert detail["harness_tokens"] == 3000
    for x in detail["tasks"]:
        for key in ("id", "status", "title", "display_title", "ai_user_id", "model", "running_ms", "running_since",
                    "session_tokens", "harness_tokens"):
            assert key in x
        assert app.task(x["id"])["events"]
    empty = app.ticket("Empty")
    assert (app.get(f"/api/tickets/{empty['id']}")["session_tokens"], app.get(f"/api/tickets/{empty['id']}")["harness_tokens"]) == (0, 0)


# ---------------------------------------------------------------- tasks, Activity, settings, guard
def test_new_task_needs_an_ai_user(app):
    assert "AI user" in app.post("/api/tasks", {"message": "x", "model": "opus"}, status=422)["message"]
    app.post("/api/tasks", {"ai_user_id": "pablo", "message": "x", "model": "opus"}, status=422)
    t = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "x", "model": "opus"})
    assert t["ticket_id"] is None and t["origin"] == "manual"
    app.wait_task(t["id"])


def test_edited_title_survives_a_turn(app, env):
    env.scenario(title="AI title")
    t = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "x", "model": "opus"})
    assert app.wait_task(t["id"])["title"] == "AI title"
    app.patch(f"/api/tasks/{t['id']}", {"title": "Pablo's title"})
    env.scenario(title="Another AI title")
    app.post(f"/api/tasks/{t['id']}/messages", {"text": "more"})
    assert app.wait_task(t["id"])["title"] == "Pablo's title"
    assert app.rebuild().task(t["id"])["title"] == "Pablo's title"


def test_archive_only_from_done_and_then_read_only(app, env):
    t = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "x", "model": "opus"})
    app.wait_task(t["id"])
    app.post(f"/api/tasks/{t['id']}/archive", status=409)
    env.scenario(status="done")
    app.post(f"/api/tasks/{t['id']}/messages", {"text": "finish"})
    app.wait_task(t["id"])
    archived = app.post(f"/api/tasks/{t['id']}/archive")
    assert archived["status"] == "archived" and archived["events"]
    app.post(f"/api/tasks/{t['id']}/messages", {"text": "again"}, status=409)
    app.patch(f"/api/tasks/{t['id']}", {"title": "x"}, status=409)
    assert t["id"] not in [x["id"] for x in app.get("/api/tasks")["tasks"]]
    assert t["id"] in [x["id"] for x in app.get("/api/tasks?status=archived")["tasks"]]
    assert app.task(t["id"])["status"] == "archived"


def test_activity_counts_unseen_until_seen(app):
    t = app.ticket("Act", "body", assignee="engineer")
    app.wait_task(t["tasks"][0]["id"])
    a = app.get("/api/activity")
    assert a["unseen"] == 1 and a["items"][0]["ai_user_id"] == "engineer" and a["items"][0]["ticket"]["key"] == f"AH-{t['id']}"
    assert app.post("/api/activity/seen")["unseen"] == 0
    assert app.get("/api/activity")["unseen"] == 0
    first = a["items"][0]["comment"]["id"]
    app.comment(t["id"], "more")
    app.wait_idle()
    items = app.get("/api/activity")
    assert items["unseen"] == 1 and [i["comment"]["id"] > first for i in items["items"]] == [True]  # only the AI's answer


# ---------------------------------------------------------------- Activity lists what Pablo has not answered yet
def _listed(app) -> list[int]:
    return [i["comment"]["id"] for i in app.get("/api/activity")["items"]]


def _engineer_and_devops_answer(app, ticket_id):
    """Both AI users post an entry on the ticket after Pablo's only comment; returns their two tasks."""
    started = app.comment(ticket_id, "@Engineer and @DevOps please look")["started"]
    assert len(started) == 2
    return [app.wait_task(task_id) for task_id in started]


def test_a_comment_takes_every_earlier_entry_of_its_ticket_off_activity(app):
    # Constraint: AC1, AC5, AC7, AC9 — Pablo's comment takes off every earlier entry of its ticket, whichever AI user
    #             posted it and whomever he mentions; other tickets keep theirs; the answer to his comment is listed;
    #             `unseen` counts only listed entries.
    # Input: on ticket A an entry of Engineer and one of DevOps, on ticket B an entry of Data Scientist, none seen;
    #        Pablo comments on A mentioning only Engineer.
    # Expected output: right after the comment A's two entries are gone and B's stays; once Engineer answered, the
    #                  list is Engineer's answer and B's entry, both unseen.
    a = app.ticket("A", "body")
    engineer, devops = _engineer_and_devops_answer(app, a["id"])
    b = app.ticket("B", "body", assignee="data_scientist")
    app.wait_task(b["tasks"][0]["id"])
    before = app.get("/api/activity")
    assert before["unseen"] == 3
    of_a = [i["comment"]["id"] for i in before["items"] if i["ticket"]["id"] == a["id"]]
    of_b = [i["comment"]["id"] for i in before["items"] if i["ticket"]["id"] == b["id"]]
    assert len(of_a) == 2 and len(of_b) == 1
    out = app.comment(a["id"], "@Engineer go on")
    assert out["delivered_to"] == [engineer["id"]]
    listed = _listed(app)
    assert not set(of_a) & set(listed) and of_b[0] in listed
    app.wait_idle()
    after = app.get("/api/activity")
    assert [(i["ticket"]["id"], i["task_id"]) for i in after["items"]] == [(a["id"], engineer["id"]), (b["id"], b["tasks"][0]["id"])]
    assert after["items"][0]["comment"]["id"] > out["comment"]["id"] and after["unseen"] == 2
    assert app.task(devops["id"])["status"] == devops["status"]


def test_a_comment_that_reaches_no_task_still_answers_and_deletes_nothing(app):
    # Constraint: AC2, AC11 — a comment of Pablo that no task receives takes the ticket's earlier entries off Activity
    #             all the same; the comment stays on the ticket with its text and author, and no row is deleted.
    # Input: an entry of Engineer; the ticket reassigned to Pablo; Pablo comments without a mention.
    # Expected output: delivered to no task; Activity empty with unseen 0; the ticket still has the entry, answered 1,
    #                  and one comment more than before.
    t = app.ticket("Mine later", "body", assignee="engineer")
    app.wait_task(t["tasks"][0]["id"])
    entry = app.get("/api/activity")["items"][0]["comment"]
    app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "pablo"})
    count = len(app.get(f"/api/tickets/{t['id']}")["comments"])
    out = app.comment(t["id"], "a note for myself")
    assert out["delivered_to"] == [] and out["started"] == []
    assert app.get("/api/activity") == {"items": [], "unseen": 0}
    comments = app.get(f"/api/tickets/{t['id']}")["comments"]
    kept = next(c for c in comments if c["id"] == entry["id"])
    assert (kept["body"], kept["author_id"], kept["answered"]) == (entry["body"], "engineer", 1)
    assert len(comments) == count + 1


def test_a_reply_in_activity_takes_that_entry_and_the_earlier_ones_off(app):
    # Constraint: AC3, AC4 — a reply to an entry takes that entry and every earlier entry of the ticket off Activity,
    #             and a reply without a mention still reaches the task that posted the entry.
    # Input: two entries of Engineer's task on one ticket; Pablo replies to the newer one.
    # Expected output: delivered to Engineer's task; neither entry is listed; once Engineer answered, only that answer is.
    t = app.ticket("Reply", "body", assignee="engineer")
    engineer = app.wait_task(t["tasks"][0]["id"])
    first = _listed(app)[0]
    newer = app.hub.tickets.post_ai_comment(t["id"], "engineer", "one more question", engineer["id"])
    assert _listed(app) == [newer, first]
    out = app.comment(t["id"], "here is the answer", reply_to=newer)
    assert out["delivered_to"] == [engineer["id"]] and out["started"] == []
    assert not {first, newer} & set(_listed(app))
    app.wait_idle()
    items = app.get("/api/activity")["items"]
    assert [(i["task_id"], i["comment"]["id"] > out["comment"]["id"]) for i in items] == [(engineer["id"], True)]


def test_a_chat_message_takes_only_that_tasks_entries_off(app):
    # Constraint: AC6, AC5, AC10 (server side) — Pablo's message in a task's chat takes that task's earlier entries
    #             off Activity, keeps another task's entry on the same ticket, and tells an open Activity tab at once.
    # Input: an entry of Engineer's task and one of DevOps's task on one ticket; Pablo writes in Engineer's chat.
    # Expected output: Engineer's entry gone, DevOps's listed; the first `activity` event after the message has no id
    #                  (published by mark_task_comments_answered, before Engineer's answer); once Engineer answered,
    #                  the list is that answer and DevOps's entry.
    t = app.ticket("Chat", "body")
    engineer, devops = _engineer_and_devops_answer(app, t["id"])
    by_task = {i["task_id"]: i["comment"]["id"] for i in app.get("/api/activity")["items"]}
    events = app.hub.events.subscribe()
    try:
        app.post(f"/api/tasks/{engineer['id']}/messages", {"text": "in the chat"})
        listed = _listed(app)
        assert by_task[engineer["id"]] not in listed and by_task[devops["id"]] in listed
        first_activity = next(m for m in iter(lambda: events.get(timeout=5), None) if m["topic"] == "activity")
        assert first_activity == {"topic": "activity"}
    finally:
        app.hub.events.unsubscribe(events)
    app.wait_idle()
    items = app.get("/api/activity")["items"]
    assert [i["task_id"] for i in items] == [engineer["id"], devops["id"]]
    assert items[1]["comment"]["id"] == by_task[devops["id"]]


def test_ai_users_take_no_entry_off(app):
    # Constraint: AC8 — an AI user's comment and a message from one task to another take no entry off Activity.
    # Input: entries of Engineer and DevOps on one ticket; an AI comment of Engineer on the ticket; a message from
    #        Engineer's task to DevOps's task.
    # Expected output: every earlier entry is still listed and none is answered.
    t = app.ticket("AI only", "body")
    engineer, devops = _engineer_and_devops_answer(app, t["id"])
    before = _listed(app)
    app.hub.tickets.add_comment(t["id"], "engineer", "an AI user's own comment")
    app.hub.tasks.send(devops["id"], "a note from Engineer's task", kind="ai_user", from_task_id=engineer["id"])
    app.wait_idle()
    assert set(before) <= set(_listed(app))
    assert app.hub.db.value("SELECT COUNT(*) FROM comments WHERE answered = 1") == 0


def test_a_knowledge_note_leaves_once_pablo_writes_after_it(app):
    # Constraint: AC14 — AgentHub's knowledge note leaves Activity like any entry: by a later comment of Pablo on the
    #             ticket, or a later message of his in the task's chat.
    # Input: a note of Engineer's task, then a comment of Pablo; a second note, then a chat message of Pablo.
    # Expected output: each note is listed when posted and gone after Pablo's next words.
    t = app.ticket("Notes", "body", assignee="engineer")
    engineer = app.wait_task(t["tasks"][0]["id"])
    note = app.hub.tickets.post_knowledge_comment(app.hub.tasks.get(engineer["id"]), "Knowledge base updated by Engineer: a")
    assert note in _listed(app)
    app.comment(t["id"], "noted")
    assert note not in _listed(app)
    app.wait_idle()
    second = app.hub.tickets.post_knowledge_comment(app.hub.tasks.get(engineer["id"]), "Knowledge base updated by Engineer: b")
    assert second in _listed(app)
    app.post(f"/api/tasks/{engineer['id']}/messages", {"text": "seen it"})
    assert second not in _listed(app)


def test_default_model_preselects_new_work_and_keeps_existing(app):
    t = app.ticket("Before", model="opus")
    assert app.patch("/api/settings", {"default_model": "sonnet"})["default_model"] == "sonnet"
    assert app.get("/api/bootstrap")["default_model"] == "sonnet"
    assert app.get(f"/api/tickets/{t['id']}")["model"] == "opus"
    later = app.post("/api/tickets", {"title": "After", "description": "", "stage": "backlog",
                                      "assignee_id": "engineer", "project": None})
    assert later["model"] == "sonnet" and later["tasks"][0]["model"] == "sonnet"
    app.wait_idle()


def test_a_ticket_model_change_reaches_tasks_started_afterwards(app, env):
    t = app.ticket("Models", "body", model="haiku")
    app.patch(f"/api/tickets/{t['id']}", {"model": "sonnet"})
    out = app.comment(t["id"], "@Engineer go")
    task = app.wait_task(out["started"][0])
    assert task["model"] == "sonnet"
    call = [c for c in env.calls() if "--json-schema" in c["argv"]][-1]
    assert call["argv"][call["argv"].index("--model") + 1] == "sonnet"


def test_foreign_origin_and_non_json_mutations_are_refused(app):
    r = app.client.post("/api/tasks", json={"ai_user_id": "engineer", "message": "x"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = app.client.post("/api/tasks", content="ai_user_id=engineer", headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 415
    r = app.client.get("/api/bootstrap", headers={"Host": "evil.example"})
    assert r.status_code == 403
    assert app.get("/api/tasks")["tasks"] == []
