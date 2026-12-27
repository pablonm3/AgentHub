"""The ticket archive: archiving a ticket by hand and moving it back, the time a ticket entered Done, the clock that
archives a ticket a week after that, and a version 4 database at the first start (fakes, HTTP)."""

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agenthub.db import SEED_USERS, iso
from agenthub.tests.conftest import App, free_port, wait_for
from agenthub.tests.test_ticket_creator import _file, _session_task
from agenthub.tickets import ARCHIVE_AFTER, STAGE_IDS

SCHEMA_V4 = Path(__file__).with_name("schema_v4.sql")


def _ago(delta: timedelta) -> str:
    return iso(datetime.now(timezone.utc) - delta)


def _in_done(app, title: str = "Finished", **extra) -> dict:
    t = app.ticket(title, **extra)
    return app.patch(f"/api/tickets/{t['id']}", {"stage": "done", "position": 1})


def _set_done_at(app, ticket_id: int, value: str) -> None:
    """Makes the ticket look as if it entered Done at `value`: how a test makes a ticket due without a clock."""
    app.hub.db.run("UPDATE tickets SET done_at = ? WHERE id = ?", (value, ticket_id))


def _times(app, ticket_id: int) -> tuple:
    t = app.get(f"/api/tickets/{ticket_id}")
    return t["stage"], t["done_at"], t["archived_at"]


@pytest.fixture
def fast_app(env, monkeypatch):
    """The app with a clock that looks for tickets to archive every 0.05 s."""
    monkeypatch.setenv("AGENTHUB_ARCHIVE_CHECK_S", "0.05")
    a = App(env, free_port())
    yield a
    try:
        a.wait_idle()
    finally:
        a.hub.shutdown()


# ---------------------------------------------------------------- by hand (AC6, AC10, AC11, AC12, AC13)
def test_a_ticket_in_any_stage_is_archived_by_hand_and_keeps_its_place_in_the_data(app):
    # Constraint: AC6 — Pablo archives a ticket of any of the five stages at once.
    # Input: one ticket per stage; PATCH {"stage": "archived"} on each; then the same PATCH on an archived ticket.
    # Expected output: 200 with stage archived, an archive time, no Done time and the old position; the list shows it
    #                  archived; a second archive keeps the first time.
    for stage in STAGE_IDS:
        t = app.ticket(f"In {stage}")
        moved = app.patch(f"/api/tickets/{t['id']}", {"stage": stage, "position": 7})
        out = app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
        assert (out["stage"], out["done_at"], out["position"]) == ("archived", None, 7), stage
        assert out["archived_at"] is not None and out["archived_at"] >= moved["updated_at"]
        listed = next(x for x in app.get("/api/tickets")["tickets"] if x["id"] == t["id"])
        assert (listed["stage"], listed["archived_at"]) == ("archived", out["archived_at"])
    app.hub.db.run("UPDATE tickets SET archived_at = '2026-01-01T00:00:00Z' WHERE id = ?", (t["id"],))
    again = app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
    assert again["archived_at"] == "2026-01-01T00:00:00Z"


def test_archiving_leaves_the_tasks_as_they_are_and_comments_still_reach_them(app):
    # Constraint: AC6, AC12 — a ticket whose task waits on Pablo is archived anyway; its task keeps its status and
    #             stays on the Tasks page; a comment on the archived ticket is stored and reaches the task.
    # Input: a ticket assigned to the Engineer, its turn ended waiting on the user, moved to Done and archived; then a
    #        plain comment on it.
    # Expected output: the task's status is waiting_on_user before and after, the task is in GET /api/tasks; the
    #                  comment is on the ticket and delivered to that task, which gets it as a user line.
    t = app.ticket("Has a task", assignee="engineer")
    task_id = t["tasks"][0]["id"]
    assert app.wait_task(task_id)["status"] == "waiting_on_user"
    app.patch(f"/api/tickets/{t['id']}", {"stage": "done", "position": 1})
    out = app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
    assert out["stage"] == "archived" and [x["status"] for x in out["tasks"]] == ["waiting_on_user"]
    assert app.task(task_id)["status"] == "waiting_on_user"
    assert task_id in [x["id"] for x in app.get("/api/tasks")["tasks"]]
    sent = app.comment(t["id"], "one more thing on the archived ticket")
    assert sent["delivered_to"] == [task_id]
    comment = app.get(f"/api/tickets/{t['id']}")["comments"][-1]
    assert comment["body"] == "one more thing on the archived ticket"
    assert comment["delivered_to"] == [{"task_id": task_id, "ai_user_id": "engineer"}]
    task = app.wait_task(task_id)
    assert "one more thing on the archived ticket" in [e["text"] for e in task["events"] if e["kind"] == "user"]
    assert app.get(f"/api/tickets/{t['id']}")["stage"] == "archived"


def test_a_ticket_moved_out_of_the_archive_goes_to_the_end_of_its_column(app):
    # Constraint: AC10 — picking a stage for an archived ticket moves it to the end of that column and out of the
    #             archive; moved to Done, it gets a new Done time.
    # Input: two tickets in To do; a third archived, then PATCH {"stage": "todo"} with no position; archived again,
    #        then PATCH {"stage": "done"}.
    # Expected output: in To do with the highest position and no archive time; then in Done with a Done time of now
    #                  and no archive time.
    for title in ("first", "second"):
        t = app.ticket(title)
        app.patch(f"/api/tickets/{t['id']}", {"stage": "todo", "position": 5 if title == "second" else 2})
    t = app.ticket("Archived one")
    app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
    back = app.patch(f"/api/tickets/{t['id']}", {"stage": "todo"})
    todo = [x for x in app.get("/api/tickets")["tickets"] if x["stage"] == "todo"]
    assert (back["stage"], back["archived_at"], back["done_at"]) == ("todo", None, None)
    assert back["position"] > max(x["position"] for x in todo if x["id"] != t["id"])
    app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
    before = _ago(timedelta(seconds=1))
    done = app.patch(f"/api/tickets/{t['id']}", {"stage": "done"})
    assert (done["stage"], done["archived_at"]) == ("done", None)
    assert done["done_at"] >= before


def test_a_ticket_cannot_be_created_in_the_archive(app):
    # Constraint: AC11 — no ticket is created with the archive as its place, from the UI's route or a session's.
    # Input: POST /api/tickets with stage archived; POST /internal/tickets with a task's token and a stage.
    # Expected output: 422 both times; the number of tickets is unchanged.
    count = len(app.get("/api/tickets")["tickets"])
    out = app.post("/api/tickets", {"title": "x", "description": "", "stage": "archived", "assignee_id": "pablo",
                                    "model": "opus", "project": None}, status=422)
    assert "unknown stage" in out["message"]
    task = _session_task(app)
    _file(app, task, {"title": "y", "stage": "archived"}, status=422)
    assert len(app.get("/api/tickets")["tickets"]) == count


def test_search_finds_an_archived_ticket_as_before(app):
    # Constraint: AC13 — a session's search returns an archived ticket as it did before.
    # Input: a ticket with a rare word in its title, searched for before and after it is archived.
    # Expected output: the same answer both times, with the ticket's hit.
    t = app.ticket("The quokka-lantern plan", "about the quokka-lantern")
    before = app.hub.tickets.search("quokka-lantern")
    assert [h["ticket"]["key"] for h in before["hits"]] == [t["key"]]
    app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
    assert app.hub.tickets.search("quokka-lantern") == before


# ---------------------------------------------------------------- the time a ticket entered Done (AC2, AC3)
def test_edits_inside_done_keep_the_time_it_entered_done(app):
    # Constraint: AC2 — a title, description or assignee change, a reorder inside Done and a comment do not restart
    #             the week in Done.
    # Input: a ticket in Done whose Done time is set to a known value; then each of those changes.
    # Expected output: the Done time is the known value after every change, and the ticket is still in Done.
    t = _in_done(app)
    _set_done_at(app, t["id"], "2026-01-01T00:00:00Z")
    app.patch(f"/api/tickets/{t['id']}", {"title": "Renamed"})
    app.patch(f"/api/tickets/{t['id']}", {"description": "New text"})
    app.patch(f"/api/tickets/{t['id']}", {"stage": "done", "position": 9})
    app.comment(t["id"], "a plain comment")
    after = app.patch(f"/api/tickets/{t['id']}", {"assignee_id": "engineer"})
    app.wait_task(after["tasks"][0]["id"])
    assert _times(app, t["id"]) == ("done", "2026-01-01T00:00:00Z", None)


def test_leaving_done_and_returning_counts_from_the_new_entry(app):
    # Constraint: AC3 — the week in Done counts from the latest entry into Done.
    # Input: a ticket in Done since a known old time; moved to To do; moved back to Done.
    # Expected output: in To do it has no Done time; back in Done its Done time is now; a ticket created directly in
    #                  Done also has a Done time of now.
    t = _in_done(app)
    _set_done_at(app, t["id"], "2026-01-01T00:00:00Z")
    assert app.patch(f"/api/tickets/{t['id']}", {"stage": "todo", "position": 1})["done_at"] is None
    before = _ago(timedelta(seconds=1))
    back = app.patch(f"/api/tickets/{t['id']}", {"stage": "done", "position": 1})
    assert back["done_at"] >= before
    created = app.ticket("Born done", stage="done")
    assert created["stage"] == "done" and created["done_at"] >= before


# ---------------------------------------------------------------- automatically (AC1, AC4, AC5, AC9, AC10)
def test_archive_due_archives_a_ticket_seven_days_in_done_and_no_other(app):
    # Constraint: AC1 — a ticket 7 days in Done is archived with no action by Pablo; one still short of 7 days is not,
    #             and no ticket of the other stages is.
    # Input: a Done ticket in Done for 7 days and 1 second, one for 6 days 23 hours, an In review ticket with an
    #        old last change; archive_due() called.
    # Expected output: it returns exactly the first id; the first is archived with an archive time and no Done time;
    #                  the other two are where they were.
    due = _in_done(app, "Due")
    _set_done_at(app, due["id"], _ago(ARCHIVE_AFTER + timedelta(seconds=1)))
    early = _in_done(app, "Not yet")
    early_since = _ago(timedelta(days=6, hours=23))
    _set_done_at(app, early["id"], early_since)
    review = app.ticket("In review")
    app.patch(f"/api/tickets/{review['id']}", {"stage": "in_review", "position": 1})
    app.hub.db.run("UPDATE tickets SET updated_at = '2026-01-01T00:00:00Z' WHERE id = ?", (review["id"],))
    before = _ago(timedelta(seconds=1))
    assert app.hub.tickets.archive_due() == [due["id"]]
    stage, done_at, archived_at = _times(app, due["id"])
    assert (stage, done_at) == ("archived", None) and archived_at >= before
    assert _times(app, early["id"]) == ("done", early_since, None)
    assert _times(app, review["id"]) == ("in_review", None, None)
    assert app.hub.tickets.archive_due() == []


def test_the_clock_archives_a_due_ticket_and_tells_the_board(fast_app):
    # Constraint: AC1, AC9 — the app archives a due ticket by itself and publishes the `tickets` event that makes an
    #             open Board reload its list.
    # Input: the clock set to 0.05 s; a listener on the app's events; a Done ticket made due; no call by the test.
    # Expected output: the ticket becomes archived; the listener gets {"topic": "tickets", "id": <id>}.
    app = fast_app
    t = _in_done(app)
    events = app.hub.events.subscribe()
    try:
        _set_done_at(app, t["id"], _ago(ARCHIVE_AFTER + timedelta(minutes=1)))
        wait_for(lambda: _times(app, t["id"])[0] == "archived", 10, "the clock to archive the ticket")
        seen = []
        while {"topic": "tickets", "id": t["id"]} not in seen:
            seen.append(events.get(timeout=5))
    finally:
        app.hub.events.unsubscribe(events)


def test_a_ticket_moved_back_to_done_is_archived_again_a_week_later(fast_app):
    # Constraint: AC10 — a ticket moved from the archive to Done is archived again 7 days after that move.
    # Input: the clock set to 0.05 s; an archived ticket moved to Done; then its Done time set 7 days back.
    # Expected output: it stays in Done until then, and is archived again after.
    app = fast_app
    t = app.ticket("Comes back")
    app.patch(f"/api/tickets/{t['id']}", {"stage": "archived"})
    app.patch(f"/api/tickets/{t['id']}", {"stage": "done"})
    assert app.hub.tickets.archive_due() == []
    assert _times(app, t["id"])[0] == "done"
    _set_done_at(app, t["id"], _ago(ARCHIVE_AFTER))
    wait_for(lambda: _times(app, t["id"])[0] == "archived", 10, "the clock to archive the ticket again")


def test_a_ticket_due_while_the_app_was_down_is_archived_at_the_start(app):
    # Constraint: AC4 — a ticket whose week in Done ended while the app was not running is archived at the start.
    # Input: a Done ticket made due; the app shut down and started again on the same data.
    # Expected output: the ticket is archived when the new app answers.
    t = _in_done(app)
    _set_done_at(app, t["id"], _ago(ARCHIVE_AFTER + timedelta(hours=3)))
    again = app.rebuild()
    try:
        assert again.get(f"/api/tickets/{t['id']}")["stage"] == "archived"
    finally:
        again.hub.shutdown()


def test_a_failed_check_is_logged_and_the_next_one_runs(fast_app, monkeypatch, caplog):
    # Constraint: a check that fails stops neither the app nor the clock.
    # Input: the clock set to 0.05 s; archive_due replaced by one that raises on its first call and counts the rest.
    # Expected output: the failure is logged; a later check runs; the app still answers.
    app = fast_app
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")
        return []

    caplog.set_level(logging.ERROR, logger="agenthub.ticket_archive")
    monkeypatch.setattr(app.hub.tickets, "archive_due", flaky)
    wait_for(lambda: len(calls) >= 2, 10, "a check after the failed one")
    assert "the check for tickets to archive failed" in caplog.text
    assert app.ticket("Still answering")["stage"] == "backlog"


def _version_4_data(data_dir: Path, tickets: list[tuple]) -> None:
    """A version 4 database in the data folder, with the seeded users and the given (id, title, stage, updated_at)."""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "agenthub.db")
    conn.executescript(SCHEMA_V4.read_text())
    for uid, name, kind, handle, initials, color, _ in SEED_USERS:
        conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, NULL)", (uid, name, kind, handle, initials, color))
    for ticket_id, title, stage, updated_at in tickets:
        conn.execute(
            "INSERT INTO tickets (id, title, stage, position, assignee_id, model, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'pablo', 'opus', '2026-11-01T00:00:00Z', ?)",
            (ticket_id, title, stage, ticket_id, updated_at),
        )
    conn.executescript("""
        INSERT INTO settings VALUES ('default_model', 'opus'), ('activity_seen_comment_id', '0'),
                                    ('memory_flush', 'on'), ('memory_flush_model', 'opus');
        PRAGMA user_version = 4;
    """)
    conn.commit()
    conn.close()


def test_the_first_start_on_a_version_4_database_counts_the_week_from_the_last_change(env):
    # Constraint: AC5 — at the first start with this change, a Done ticket last changed more than 7 days ago is
    #             archived, any other Done ticket 7 days after its last change, and no ticket of another stage moves.
    # Input: a version 4 file with a Done ticket last changed 8 days ago, a Done ticket last changed 2 days ago and an
    #        In review ticket last changed 30 days ago; the app started on it; then the second ticket's Done time set
    #        back 6 days and archive_due() called.
    # Expected output: after the start the first is archived, the second is in Done with its last change as Done
    #                  time, the third is in In review with no Done time; the later check archives the second.
    old, recent, review = _ago(timedelta(days=8)), _ago(timedelta(days=2)), _ago(timedelta(days=30))
    _version_4_data(Path(env.vars["AGENTHUB_DATA_DIR"]),
                    [(1, "Done long ago", "done", old), (2, "Done lately", "done", recent), (3, "Reviewed", "in_review", review)])
    app = App(env, free_port())
    try:
        assert app.hub.db.value("PRAGMA user_version") == 5
        assert _times(app, 1)[0] == "archived"
        assert _times(app, 2) == ("done", recent, None)
        assert _times(app, 3) == ("in_review", None, None)
        _set_done_at(app, 2, iso(datetime.fromisoformat(recent.replace("Z", "+00:00")) - timedelta(days=6)))
        assert app.hub.tickets.archive_due() == [2]
    finally:
        app.hub.shutdown()
