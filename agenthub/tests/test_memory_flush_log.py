"""The record of the memory flush sessions: the row of each session and what it did, the usage figures of Settings
(`memory_flush_usage`) and the list behind the page "Memory flushes" (`GET /api/memory-flushes`) (fake `claude`;
sessions dated in the past or by the hundred are inserted by the test)."""

import time

from agenthub.db import now_ms
from agenthub.memory_flush_log import RESTARTED, WEEK_MS
from agenthub.tests.conftest import wait_for

ZEROS = {"sessions": 0, "tokens": 0, "facts_added": 0}
DAY_MS = 24 * 3600 * 1000


def _save(base, file, content, sentence):
    return {"action": "save", "knowledge_base": base, "file": file, "content": content, "sentence": sentence, "contradicts": ""}


def _remove(base, file, sentence):
    return {"action": "remove", "knowledge_base": base, "file": file, "content": "", "sentence": sentence, "contradicts": ""}


def _role(sentence, task_id=0):
    return {"ai_user": "devops", "task_id": task_id, "sentence": sentence}


def _new_task(app, env, message="From now on keep notes.", user="engineer", flush=None) -> int:
    env.scenario(status="done", **({"flush": flush} if flush is not None else {}))
    task = app.post("/api/tasks", {"ai_user_id": user, "message": message, "model": "sonnet"})
    app.wait_task(task["id"])
    app.wait_idle()
    return task["id"]


def _again(app, env, task_id, flush, message="And one more rule.") -> None:
    env.scenario(status="done", flush=flush)
    app.post(f"/api/tasks/{task_id}/messages", {"text": message})
    app.wait_task(task_id)
    app.wait_idle()


def _usage(app) -> dict:
    return app.get("/api/settings")["memory_flush_usage"]


def _rows(app) -> list[dict]:
    return app.hub.db.all("SELECT * FROM memory_flushes ORDER BY id")


def _entries(app, flush_id) -> list[tuple]:
    return [tuple(r.values()) for r in app.hub.db.all(
        "SELECT what, knowledge_base, file, ai_user_id, child_task_id, sentence FROM memory_flush_entries WHERE flush_id = ? ORDER BY id",
        (flush_id,))]


def _insert(app, task_id, started_at, tokens=0, entries=(), outcome="completed", model="opus") -> int:
    """A session written straight into the database (dated in the past, or one of many)."""
    flush_id = app.hub.db.run(
        "INSERT INTO memory_flushes (task_id, upto_event_id, model, started_at, ended_at, outcome, input_tokens)"
        " VALUES (?, 0, ?, ?, ?, ?, ?)",
        (task_id, model, started_at, started_at + 1000 if outcome else None, outcome, tokens),
    )
    for what, base, file in entries:
        app.hub.db.run(
            "INSERT INTO memory_flush_entries (flush_id, what, knowledge_base, file, sentence) VALUES (?, ?, ?, ?, 'old')",
            (flush_id, what, base, file),
        )
    return flush_id


def _everything_flush(app, env, ticket: bool) -> tuple[int, int]:
    """A task whose flush created one file, changed one, removed one, handed one fact over and did not save one
    (`report: 60`); returns the task's id and its DevOps child's id."""
    app.post("/api/knowledge/engineer", {"name": "learned_b.md", "content": "Old rule B.\n"})
    app.post("/api/knowledge/shared", {"name": "learned_c.md", "content": "Old rule C.\n"})
    env.scenario(status="waiting_on_user")
    if ticket:
        task_id = app.ticket("Rules", "Keep the rules.", assignee="engineer")["tasks"][0]["id"]
    else:
        task_id = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "Keep the rules.", "model": "sonnet"})["id"]
    app.wait_task(task_id)
    child = app.hub.tasks.create("devops", "opus", "take this rule", origin="ai_user", first_kind="ai_user", parent_task_id=task_id)
    for _ in range(2):
        app.wait_idle()
        wait_for(lambda: all(t["status"] != "running" for t in app.get("/api/tasks")["tasks"]), 20, "the tasks to settle")
        time.sleep(0.3)
    _again(app, env, task_id, {"changes": [_save("engineer", "learned_a.md", "Rule A.", "A."),
                                           _save("engineer", "learned_b.md", "New rule B.", "B."),
                                           _remove("shared", "learned_c.md", "C is gone.")],
                               "other_roles": [_role("Handed.", child["id"]), _role("Not saved.")], "report": 60},
           message="From now on A and B, forget C; and tell DevOps.")
    return task_id, child["id"]


# ---------------------------------------------------------------- the record of a session (change 6)
def test_a_session_keeps_its_row_and_what_it_did(app, env):
    # Constraint: AC31 (write side) — a session's row holds its task, model, times, outcome and tokens, and one entry per
    #             thing it did, in the order of its lines on the task, with the sentence of its line.
    # Input: a flush that created one file, changed one, removed one, handed one fact over and did not save one.
    # Expected output: one completed row on `opus` with 60 tokens and both times; five entries in that order.
    task_id, child_id = _everything_flush(app, env, ticket=False)
    [row] = _rows(app)
    assert (row["task_id"], row["model"], row["outcome"], row["error"]) == (task_id, "opus", "completed", None)
    assert row["started_at"] <= row["ended_at"] and row["input_tokens"] + row["output_tokens"] == 60
    assert _entries(app, row["id"]) == [
        ("created", "engineer", "learned_a.md", None, None, "A."),
        ("changed", "engineer", "learned_b.md", None, None, "B."),
        ("removed", "shared", "learned_c.md", None, None, "C is gone."),
        ("handed", None, None, "devops", child_id, "Handed."),
        ("not_saved", None, None, "devops", None, "Not saved."),
    ]


def test_a_failed_session_keeps_its_reason_and_last_read_skips_it(app, env):
    # Constraint: AC31, AC27 — a failed session's row holds `failed`, its tokens and the reason of the task's failure
    #             line, and no entry; `last_read` answers the newest completed row's last line, 0 without one.
    # Input: an Engineer task whose first flush fails (`error`, 40 tokens); then a second flush that completes.
    # Expected output: the first row failed with the reason "broke" and 40 tokens; last_read 0 after it; after the second,
    #                  last_read is that row's last line.
    task_id = _new_task(app, env, flush={"error": "broke", "report": 40})
    [row] = _rows(app)
    assert (row["outcome"], row["error"], row["input_tokens"] + row["output_tokens"]) == ("failed", "broke", 40)
    assert [e["text"] for e in app.task(task_id)["events"] if e["kind"] == "error"] == ["Memory flush failed: broke"]
    assert _entries(app, row["id"]) == [] and app.hub.flush_log.last_read(task_id) == 0
    _again(app, env, task_id, {})
    second = _rows(app)[-1]
    assert second["outcome"] == "completed" and app.hub.flush_log.last_read(task_id) == second["upto_event_id"] > 0


def test_a_session_whose_push_was_refused_keeps_the_files_it_wrote(app, env):
    # Constraint: AC31, AC30, spec Q3 — a session whose push failed is failed and still lists (and counts) the file it
    #             wrote; the next flush reads that chat again, gets the same answer and adds nothing.
    # Input: the remote refuses updates; a flush saves one file; the hook is removed; the next flush answers the same.
    # Expected output: the first row failed with one `created` entry and facts added 1; the second completed, no entry,
    #                  its prompt holds the first message again, facts added still 1.
    hook = env.private_remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    same = {"changes": [_save("engineer", "learned_a.md", "Rule A.", "A.")]}
    task_id = _new_task(app, env, "FIRST-MESSAGE: from now on rule A.", flush=same)
    first = _rows(app)[0]
    assert first["outcome"] == "failed" and first["error"].startswith("the files are saved in the private folder, but were not pushed")
    assert [e[0] for e in _entries(app, first["id"])] == ["created"]
    assert _usage(app)["all_time"]["facts_added"] == 1
    hook.unlink()
    _again(app, env, task_id, same)
    second = _rows(app)[1]
    assert second["outcome"] == "completed" and _entries(app, second["id"]) == []
    assert "FIRST-MESSAGE" in env.flush_calls()[1]["argv"][-1]
    assert _usage(app)["all_time"] == {"sessions": 2, "tokens": 80, "facts_added": 1}


def test_a_session_a_restart_cut_is_closed_as_failed_without_a_line(app, env):
    # Constraint: AC31 (Q6) — a row a restart left without an outcome becomes failed with the restart reason at the next
    #             start; its task gets no line.
    # Input: a task with a session row inserted without an outcome; a new app object on the same data.
    # Expected output: the row is failed, "AgentHub was restarted while it ran", with no end time; the task's lines as before.
    task_id = _new_task(app, env)
    cut = _insert(app, task_id, now_ms(), outcome=None)
    lines = len(app.task(task_id)["events"])
    again = app.rebuild()
    try:
        row = again.hub.db.one("SELECT * FROM memory_flushes WHERE id = ?", (cut,))
        assert (row["outcome"], row["error"], row["ended_at"]) == ("failed", RESTARTED, None)
        assert len(again.task(task_id)["events"]) == lines
        assert [s["outcome"] for s in again.get("/api/memory-flushes")["sessions"]][0] == "failed"
    finally:
        again.hub.shutdown()


# ---------------------------------------------------------------- the usage figures of Settings (change 9)
def test_the_usage_figures_count_sessions_tokens_and_facts_added(app, env):
    # Constraint: AC30 — sessions run, their tokens (failed ones included) and facts added (files created or changed),
    #             for the last 7 days and all time; 0 without a flush, also with the switch off.
    # Input: a new app (switch on, then off); a flush that saved two files and removed one (60 tokens); a failed one (40);
    #        one that saved nothing but named another role; one whose save holds what the file holds.
    # Expected output: zeros twice; then 1/60/2 in both rows; 2/100/2; sessions 4 with facts added still 2.
    assert _usage(app) == {"last_7_days": ZEROS, "all_time": ZEROS}
    app.patch("/api/settings", {"memory_flush": False})
    assert _usage(app) == {"last_7_days": ZEROS, "all_time": ZEROS}
    assert app.get("/api/bootstrap")["memory_flush_usage"] == _usage(app)
    app.patch("/api/settings", {"memory_flush": True})
    app.post("/api/knowledge/shared", {"name": "learned_old.md", "content": "Old.\n"})
    task_id = _new_task(app, env, flush={"changes": [_save("engineer", "learned_a.md", "Rule A.", "A."),
                                                     _save("shared", "learned_b.md", "Rule B.", "B."),
                                                     _remove("shared", "learned_old.md", "Gone.")], "report": 60})
    figures = {"sessions": 1, "tokens": 60, "facts_added": 2}
    assert _usage(app) == {"last_7_days": figures, "all_time": figures}
    _again(app, env, task_id, {"error": "broke", "report": 40})
    figures = {"sessions": 2, "tokens": 100, "facts_added": 2}
    assert _usage(app) == {"last_7_days": figures, "all_time": figures}
    _again(app, env, task_id, {"other_roles": [_role("A DevOps rule.")]})
    _again(app, env, task_id, {"changes": [_save("engineer", "learned_a.md", "Rule A.", "A.")]})
    assert _usage(app)["all_time"] == {"sessions": 4, "tokens": 180, "facts_added": 2}


def test_a_session_older_than_7_days_counts_in_all_time_only(app, env):
    # Constraint: AC30 — "Last 7 days" is the 7 days up to now, by when the session started.
    # Input: a session inserted with started_at 8 days ago, 500 tokens and one `created` entry.
    # Expected output: last 7 days zeros; all time 1 session, 500 tokens, 1 fact added.
    env.scenario(status="waiting_on_user")
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
    app.wait_task(task["id"])
    _insert(app, task["id"], now_ms() - 8 * DAY_MS, tokens=500, entries=[("created", "engineer", "learned_old.md")])
    assert _usage(app) == {"last_7_days": ZEROS, "all_time": {"sessions": 1, "tokens": 500, "facts_added": 1}}


def test_no_session_no_figure(app, env):
    # Constraint: AC6, AC28, AC30 — a done turn without a line of Pablo and a done turn with the switch off add nothing.
    # Input: a DevOps child task created by an Engineer task becomes done; then the switch off and an Engineer task done.
    # Expected output: both rows of figures stay zeros; no row in memory_flushes.
    env.scenario(by_ai_user={"Engineer": {"status": "waiting_on_user"}, "DevOps": {"status": "done"}})
    parent = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "Ask DevOps.", "model": "opus"})
    app.wait_task(parent["id"])
    app.hub.tasks.create("devops", "opus", "check it", origin="ai_user", first_kind="ai_user", parent_task_id=parent["id"])
    for _ in range(2):
        app.wait_idle()
        wait_for(lambda: all(t["status"] != "running" for t in app.get("/api/tasks")["tasks"]), 20, "the tasks to settle")
        time.sleep(0.3)
    app.patch("/api/settings", {"memory_flush": False})
    _new_task(app, env)
    assert _usage(app) == {"last_7_days": ZEROS, "all_time": ZEROS} and _rows(app) == []


# ---------------------------------------------------------------- the list behind the page (change 11)
def test_an_empty_list_and_the_page_address(app):
    # Constraint: AC31 — without a session the list is empty with zero sums; the page's address serves the UI.
    # Input: a new app; GET /api/memory-flushes and GET /settings/memory-flushes.
    # Expected output: no session, page 1 of 50, zeros; the address answers 200 with HTML, as `/` does.
    assert app.get("/api/memory-flushes") == {"sessions": [], "page": 1, "page_size": 50, "summary": ZEROS}
    r = app.client.get("/settings/memory-flushes?last_7_days=1")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]


def test_a_row_shows_its_task_ticket_model_tokens_result_and_changes(app, env):
    # Constraint: AC31 — one row per session with its time and duration, its task and ticket, the model it ran on, its
    #             tokens, its outcome and its changes; the row keeps what the session did and its model after the file,
    #             the setting and the title changed; a task without a ticket has none.
    # Input: a ticket's task whose flush did five things (60 tokens); then the file changed and deleted in Settings, the
    #        flush model set to haiku, the title changed; a second flush (on haiku) on a task without a ticket.
    # Expected output: the second row first, on haiku, ticket null; the first row on opus with the ticket, 60 tokens,
    #                  completed, a duration, its five entries, and the task's new title.
    task_id, child_id = _everything_flush(app, env, ticket=True)
    ticket_id = app.task(task_id)["ticket_id"]
    app.patch("/api/knowledge/engineer/learned_a.md", {"content": "Pablo's edit.\n"})
    app.delete("/api/knowledge/engineer/learned_a.md")
    app.patch("/api/settings", {"memory_flush_model": "haiku"})
    app.patch(f"/api/tasks/{task_id}", {"title": "Renamed task"})
    lone = _new_task(app, env)
    second, first = app.get("/api/memory-flushes")["sessions"]
    assert (second["model"], second["ticket"], second["task"]["id"]) == ("haiku", None, lone)
    assert first["model"] == "opus" and first["tokens"] == 60 and first["outcome"] == "completed" and first["error"] is None
    assert first["duration_ms"] >= 0 and first["started_at"] <= now_ms()
    assert first["ticket"] == {"id": ticket_id, "key": f"AH-{ticket_id}", "title": "Rules"}
    assert (first["task"]["id"], first["task"]["ai_user_id"], first["task"]["display_title"]) == (task_id, "engineer", "Renamed task")
    assert [(e["what"], e["knowledge_base"], e["file"], e["ai_user_id"], e["child_task_id"], e["sentence"]) for e in first["entries"]] == [
        ("created", "engineer", "learned_a.md", None, None, "A."),
        ("changed", "engineer", "learned_b.md", None, None, "B."),
        ("removed", "shared", "learned_c.md", None, None, "C is gone."),
        ("handed", None, None, "devops", child_id, "Handed."),
        ("not_saved", None, None, "devops", None, "Not saved."),
    ]


def test_a_running_session_and_the_results_of_the_others(app, env):
    # Constraint: AC31 — a running session is listed as running without a duration; a failed one with its reason, tokens
    #             and no entry; one that saved nothing as completed without entries.
    # Input: a flush that sleeps 2 s, read while it runs; then a failed one (`error`, 40 tokens) and one with nothing to save.
    # Expected output: `running` and no duration first; then `failed` with "broke" and 40 tokens; `completed` with no entry.
    env.scenario(status="done", flush={"sleep": 2})
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "From now on keep notes.", "model": "opus"})
    app.wait_task(task["id"])
    running = wait_for(lambda: app.get("/api/memory-flushes")["sessions"], 10, "the running session")[0]
    assert (running["outcome"], running["duration_ms"]) == ("running", None)
    app.wait_idle()
    _again(app, env, task["id"], {"error": "broke", "report": 40})
    _again(app, env, task["id"], {})
    nothing, failed, _ = app.get("/api/memory-flushes")["sessions"]
    assert (failed["outcome"], failed["error"], failed["tokens"], failed["entries"]) == ("failed", "broke", 40, [])
    assert (nothing["outcome"], nothing["entries"]) == ("completed", [])


def test_the_list_has_pages_of_50_newest_first(app, env):
    # Constraint: AC31 — 50 rows per page, newest first; the summary counts every session; a bad page number is refused.
    # Input: 120 sessions inserted by the test.
    # Expected output: page 1 holds the 50 newest in order, page 3 holds 20, page 4 none; the summary says 120 each time;
    #                  page=0 and page=x answer 422.
    env.scenario(status="waiting_on_user")
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
    app.wait_task(task["id"])
    ids = [_insert(app, task["id"], now_ms() - i, tokens=1) for i in range(120)]
    page_1 = app.get("/api/memory-flushes")
    assert [s["id"] for s in page_1["sessions"]] == ids[::-1][:50]
    assert len(app.get("/api/memory-flushes?page=3")["sessions"]) == 20
    assert app.get("/api/memory-flushes?page=4")["sessions"] == []
    for page in (1, 3, 4):
        assert app.get(f"/api/memory-flushes?page={page}")["summary"] == {"sessions": 120, "tokens": 120, "facts_added": 0}
    for bad in ("0", "x"):
        assert app.client.get(f"/api/memory-flushes?page={bad}").status_code == 422


def test_the_filters_add_up_to_the_figures_of_settings(app, env):
    # Constraint: AC32 — "last 7 days" lists the sessions the Settings row "Last 7 days" counts, no filter those of
    #             "All time"; the rows, their tokens and the summary equal those figures.
    # Input: two flushes now (one saved a file) and a session inserted 8 days ago with 500 tokens and one created entry.
    # Expected output: with last_7_days=1 two rows whose tokens and the summary equal last_7_days; without, three equal
    #                  all_time.
    task_id = _new_task(app, env, flush={"changes": [_save("engineer", "learned_a.md", "Rule A.", "A.")], "report": 60})
    _again(app, env, task_id, {"report": 30})
    _insert(app, task_id, now_ms() - WEEK_MS - DAY_MS, tokens=500, entries=[("created", "engineer", "learned_old.md")])
    usage = _usage(app)
    for query, figures in (("?last_7_days=1", usage["last_7_days"]), ("", usage["all_time"])):
        listed = app.get(f"/api/memory-flushes{query}")
        assert len(listed["sessions"]) == figures["sessions"]
        assert sum(s["tokens"] for s in listed["sessions"]) == figures["tokens"]
        assert listed["summary"] == figures
    assert usage["last_7_days"] == {"sessions": 2, "tokens": 90, "facts_added": 1}
    assert usage["all_time"] == {"sessions": 3, "tokens": 590, "facts_added": 2}


def test_only_sessions_that_changed_something(app, env):
    # Constraint: AC32 — the filter "only sessions that changed something" keeps sessions that created, changed or
    #             removed a file, also a failed one whose push was refused after it wrote; both filters work together.
    # Input: sessions inserted by the test: saved, removed, failed with a created entry, nothing, handed only, failed
    #        without entry; the saving one dated 8 days ago.
    # Expected output: changed=1 lists the first three; with last_7_days=1 too, the two recent ones.
    env.scenario(status="waiting_on_user")
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "work", "model": "opus"})
    app.wait_task(task["id"])
    now = now_ms()
    saved = _insert(app, task["id"], now - 8 * DAY_MS, entries=[("created", "engineer", "learned_a.md")])
    removed = _insert(app, task["id"], now - 5, entries=[("removed", "shared", "learned_b.md")])
    refused = _insert(app, task["id"], now - 4, outcome="failed", entries=[("changed", "engineer", "learned_c.md")])
    _insert(app, task["id"], now - 3)
    handed = _insert(app, task["id"], now - 2)
    app.hub.db.run("INSERT INTO memory_flush_entries (flush_id, what, ai_user_id, sentence) VALUES (?, 'handed', 'devops', 's')", (handed,))
    _insert(app, task["id"], now - 1, outcome="failed")
    assert [s["id"] for s in app.get("/api/memory-flushes?changed=1")["sessions"]] == [refused, removed, saved]
    assert [s["id"] for s in app.get("/api/memory-flushes?changed=1&last_7_days=1")["sessions"]] == [refused, removed]
    assert app.get("/api/memory-flushes?changed=1")["summary"]["sessions"] == 3
