import sqlite3
from pathlib import Path

import pytest

from agenthub.config import DEFAULT_MEMORY_FLUSH_MODEL
from agenthub.db import ROLES, SEED_USERS, Database, now_iso


def test_fresh_database_has_the_four_users_and_nothing_else(tmp_path):
    db = Database(tmp_path / "a.db")
    users = db.users()
    assert [(u["name"], u["kind"]) for u in users] == [
        ("Pablo", "human"), ("Data Scientist", "ai"), ("Engineer", "ai"), ("DevOps", "ai"),
    ]
    prompts = {u["id"]: u["prompt"] for u in users}
    assert prompts["pablo"] is None
    assert "research a given topic and build a report" in prompts["data_scientist"].lower()
    assert "link" in prompts["data_scientist"]
    assert prompts["engineer"] == (ROLES / "engineer.md").read_text().strip()
    assert "devops tasks" in prompts["devops"]
    assert db.value("SELECT COUNT(*) FROM tickets") == 0
    assert db.value("SELECT COUNT(*) FROM tasks") == 0
    assert db.value("SELECT COUNT(*) FROM comments") == 0
    assert db.setting("default_model") == "opus"
    assert db.setting("memory_flush") == "on" and db.setting("memory_flush_model") == "opus"


def test_reopening_the_file_keeps_the_rows(tmp_path):
    Database(tmp_path / "a.db").run("UPDATE users SET prompt = 'edited' WHERE id = 'engineer'")
    again = Database(tmp_path / "a.db")
    assert again.user("engineer")["prompt"] == "edited"
    assert len(again.users()) == 4


def _insert_task(db: Database, ticket_id, ai="engineer", status="running", token="t"):
    now = now_iso()
    return db.run(
        "INSERT INTO tasks (ticket_id, ai_user_id, origin, model, status, system_prompt, token, created_at, updated_at)"
        " VALUES (?, ?, 'mention', 'opus', ?, 'p', ?, ?, ?)",
        (ticket_id, ai, status, token, now, now),
    )


def test_one_open_task_per_ai_user_and_ticket(tmp_path):
    db = Database(tmp_path / "a.db")
    now = now_iso()
    ticket = db.run(
        "INSERT INTO tickets (title, stage, position, assignee_id, model, created_at, updated_at)"
        " VALUES ('t', 'backlog', 1, 'pablo', 'opus', ?, ?)", (now, now),
    )
    first = _insert_task(db, ticket, token="a")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_task(db, ticket, status="done", token="b")
    _insert_task(db, ticket, ai="devops", token="c")  # another AI user on the same ticket
    db.run("UPDATE tasks SET status = 'archived' WHERE id = ?", (first,))
    _insert_task(db, ticket, token="d")  # accepted once the first is archived
    _insert_task(db, None, token="e")
    _insert_task(db, None, token="f")  # tasks without a ticket are not covered
    assert db.value("SELECT COUNT(*) FROM tasks") == 5


# ---------------------------------------------------------------- version 1 → 2 (AC23)
SCHEMA_V1 = Path(__file__).with_name("schema_v1.sql")


def _version_1_file(path: Path) -> Path:
    """A database as the app wrote it before child tasks: a ticket, two tasks, comments, chat lines, turns."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V1.read_text())
    for uid, name, kind, handle, initials, color, _ in SEED_USERS:
        conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, NULL)", (uid, name, kind, handle, initials, color))
    conn.executescript("""
        INSERT INTO tickets (id, title, stage, position, assignee_id, model, created_at, updated_at)
            VALUES (1, 'Old ticket', 'in_progress', 1, 'engineer', 'opus', 'c', 'u');
        INSERT INTO tasks (id, ticket_id, ai_user_id, origin, origin_comment_id, title, title_source, model, status,
                           status_reason, session_id, system_prompt, token, running_ms, running_since, created_at, updated_at)
            VALUES (1, 1, 'engineer', 'assignment', NULL, 'Kept title', 'ai', 'opus', 'done', NULL, 's1', 'rules', 'tok1',
                    4200, NULL, 'c', 'u'),
                   (2, 1, 'devops', 'mention', 2, NULL, NULL, 'haiku', 'waiting_on_user', 'why', NULL, 'rules', 'tok2',
                    0, NULL, 'c', 'u');
        INSERT INTO comments (id, ticket_id, author_id, body, task_id, reply_to_id, created_at)
            VALUES (1, 1, 'engineer', 'AI comment', 1, NULL, 'c'), (2, 1, 'pablo', '@DevOps look', NULL, 1, 'c');
        INSERT INTO turns (id, task_id, started_at, ended_at, outcome, input_tokens) VALUES (1, 1, 1, 2, 'completed', 50);
        INSERT INTO task_events (task_id, turn_id, kind, text, created_at)
            VALUES (1, 1, 'notice', 'assigned', 'c'), (1, 1, 'reply', 'done', 'c'), (2, NULL, 'user', 'queued', 'c');
        INSERT INTO settings VALUES ('default_model', 'opus'), ('activity_seen_comment_id', '0');
        PRAGMA user_version = 1;
    """)
    conn.close()
    return path


def _rows(db_or_conn, table: str) -> list[tuple]:
    conn = db_or_conn.conn() if isinstance(db_or_conn, Database) else db_or_conn
    return [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1")]


def _with_creator_pablo(rows: list[tuple]) -> list[tuple]:
    return [r + ("pablo", None) for r in rows]  # version 4 appends created_by_id, created_by_task_id


def _shape(db: Database) -> dict:
    conn = db.conn()
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    return {
        "columns": {t: [tuple(c)[1:] for c in conn.execute(f"PRAGMA table_info({t})")] for t in tables},
        "indexes": sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")),
    }


def test_a_version_1_file_is_migrated_with_every_row_kept(tmp_path):
    # Constraint: a version 1 database moves to the current version at the first start, through every migration, and
    #             keeps every row (AC23).
    # Input: a version 1 file with a ticket, two tasks, two comments, three chat lines and a turn; opened by Database.
    # Expected output: version 5, the same rows and old columns, no parent on any task, comments listed in Activity and
    #                  of kind `comment`, the AI comment answered by Pablo's later one, the ticket created by Pablo with
    #                  no task, a .v1.bak copy at version 1; a child row is accepted, a second open task and an orphan
    #                  turn are not.
    path = _version_1_file(tmp_path / "agenthub.db")
    before = {t: _rows(sqlite3.connect(path), t) for t in ("tickets", "tasks", "comments", "turns", "task_events", "users")}
    db = Database(path)
    assert db.value("PRAGMA user_version") == 5
    assert {t: _rows(db, t) for t in ("turns", "users")} == {t: before[t] for t in ("turns", "users")}
    assert _rows(db, "tickets") == _with_creator_pablo(before["tickets"])
    old_columns = [c[1] for c in sqlite3.connect(":memory:").executescript(SCHEMA_V1.read_text()).execute("PRAGMA table_info(tasks)")]
    assert [tuple(r) for r in db.conn().execute(f"SELECT {', '.join(old_columns)} FROM tasks ORDER BY id")] == before["tasks"]
    assert db.all("SELECT parent_task_id, waiting_on_task_id FROM tasks") == [{"parent_task_id": None, "waiting_on_task_id": None}] * 2
    assert [r[:-3] for r in _rows(db, "comments")] == before["comments"]
    assert [r[-3:] for r in _rows(db, "comments")] == [(1, "comment", 1), (1, "comment", 0)]  # the AI comment, then Pablo's
    assert [r[:-1] for r in _rows(db, "task_events")] == before["task_events"]
    backup = sqlite3.connect(tmp_path / "agenthub.db.v1.bak")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 1 and _rows(backup, "tasks") == before["tasks"]
    now = now_iso()
    child = db.run(
        "INSERT INTO tasks (ticket_id, ai_user_id, origin, parent_task_id, model, status, system_prompt, token, created_at, updated_at)"
        " VALUES (1, 'data_scientist', 'ai_user', 1, 'opus', 'running', 'p', 'tok3', ?, ?)", (now, now),
    )
    assert db.value("SELECT parent_task_id FROM tasks WHERE id = ?", (child,)) == 1
    with pytest.raises(sqlite3.IntegrityError):
        _insert_task(db, 1, ai="devops", token="tok4")  # devops still has task 2 open on the ticket
    with pytest.raises(sqlite3.IntegrityError):
        db.run("INSERT INTO turns (task_id, started_at) VALUES (99, 1)")
    with pytest.raises(sqlite3.IntegrityError):
        db.run("UPDATE tasks SET origin = 'other' WHERE id = 1")


def test_a_migrated_file_has_the_shape_of_a_fresh_one(tmp_path):
    # Constraint: schema.sql and the migrations describe the same version 5 database.
    # Input: migrated version 1, 2, 3 and 4 files and a new empty file.
    # Expected output: the same tables, columns (name, type, default, key) in the same order, and the same indexes.
    from_v1 = Database(_version_1_file(tmp_path / "v1.db"))
    from_v2 = Database(_version_2_file(tmp_path / "v2.db"))
    from_v3 = Database(_version_3_file(tmp_path / "v3.db"))
    from_v4 = Database(_version_4_file(tmp_path / "v4.db"))
    fresh = Database(tmp_path / "new.db")
    assert _shape(from_v1) == _shape(fresh)
    assert _shape(from_v2) == _shape(fresh)
    assert _shape(from_v3) == _shape(fresh)
    assert _shape(from_v4) == _shape(fresh)
    assert fresh.value("PRAGMA user_version") == 5


def test_a_failed_migration_leaves_the_file_at_version_1(tmp_path, monkeypatch):
    # Constraint: the app never starts on a half-migrated file.
    # Input: a migration that rebuilds tasks and then fails on a bad statement.
    # Expected output: Database raises; the file is still at version 1 with its 17 task columns and every row.
    from agenthub import db as db_module

    path = _version_1_file(tmp_path / "agenthub.db")
    before = {t: _rows(sqlite3.connect(path), t) for t in ("tasks", "comments", "task_events")}
    broken = tmp_path / "migrations"
    broken.mkdir()
    for script in db_module.MIGRATIONS.glob("*.sql"):  # every step must exist, or no script runs at all
        (broken / script.name).write_text(script.read_text())
    script = (db_module.MIGRATIONS / "002_child_tasks.sql").read_text()
    (broken / "002_child_tasks.sql").write_text(script.replace("ALTER TABLE comments", "ALTER TABLE no_such_table"))
    monkeypatch.setattr(db_module, "MIGRATIONS", broken)
    with pytest.raises(sqlite3.OperationalError):
        Database(path)
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert len(conn.execute("PRAGMA table_info(tasks)").fetchall()) == 17
    assert {t: _rows(conn, t) for t in before} == before


# ---------------------------------------------------------------- version 2 → 3 (memory flush)
SCHEMA_V2 = Path(__file__).with_name("schema_v2.sql")


def _version_2_file(path: Path) -> Path:
    """A database as the app wrote it before the memory flush: a ticket, a task, comments, chat lines, a turn,
    and a default model Pablo changed."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V2.read_text())
    for uid, name, kind, handle, initials, color, _ in SEED_USERS:
        conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, NULL)", (uid, name, kind, handle, initials, color))
    conn.executescript("""
        INSERT INTO tickets (id, title, stage, position, assignee_id, model, created_at, updated_at)
            VALUES (1, 'Old ticket', 'in_progress', 1, 'engineer', 'opus', 'c', 'u');
        INSERT INTO tasks (id, ticket_id, ai_user_id, origin, model, status, system_prompt, token, created_at, updated_at)
            VALUES (1, 1, 'engineer', 'assignment', 'opus', 'done', 'rules', 'tok1', 'c', 'u');
        INSERT INTO comments (id, ticket_id, author_id, body, task_id, reply_to_id, created_at, in_activity)
            VALUES (1, 1, 'engineer', 'AI comment', 1, NULL, 'c', 1), (2, 1, 'pablo', 'thanks', NULL, 1, 'c', 1);
        INSERT INTO turns (id, task_id, started_at, ended_at, outcome, input_tokens) VALUES (1, 1, 1, 2, 'completed', 50);
        INSERT INTO task_events (task_id, turn_id, kind, text, created_at)
            VALUES (1, 1, 'notice', 'assigned', 'c'), (1, 1, 'reply', 'done', 'c');
        INSERT INTO settings VALUES ('default_model', 'sonnet'), ('activity_seen_comment_id', '1');
        PRAGMA user_version = 2;
    """)
    conn.close()
    return path


def test_a_version_2_file_is_migrated_with_every_row_kept(tmp_path):
    # Constraint: AC4 (migrated database) — a version 2 database moves to the current version at the first start,
    #             through both migrations, keeps every row, and gets the flush switch on and the flush model `opus`
    #             beside its own default model.
    # Input: a version 2 file with a ticket, a task, two comments, two chat lines, a turn, default model `sonnet`.
    # Expected output: version 5; every row and old column kept, the ticket created by Pablo with no task; every old
    #                  comment of kind `comment`, the AI one answered by Pablo's later one; the two flush tables exist
    #                  and are empty; memory_flush `on`, memory_flush_model `opus`, default_model `sonnet`; one backup
    #                  copy, .v2.bak at version 2; a comment of another kind and a flush row of no task are refused.
    path = _version_2_file(tmp_path / "agenthub.db")
    before = {t: _rows(sqlite3.connect(path), t) for t in ("tickets", "tasks", "comments", "turns", "task_events", "users")}
    db = Database(path)
    assert db.value("PRAGMA user_version") == 5
    assert {t: _rows(db, t) for t in ("tasks", "turns", "task_events", "users")} == {
        t: before[t] for t in ("tasks", "turns", "task_events", "users")}
    assert _rows(db, "tickets") == _with_creator_pablo(before["tickets"])
    assert [r[:-2] for r in _rows(db, "comments")] == before["comments"]
    assert [r[-2:] for r in _rows(db, "comments")] == [("comment", 1), ("comment", 0)]  # the AI comment, then Pablo's
    assert db.value("SELECT COUNT(*) FROM memory_flushes") == 0 and db.value("SELECT COUNT(*) FROM memory_flush_entries") == 0
    assert db.setting("memory_flush") == "on"
    assert db.setting("memory_flush_model") == DEFAULT_MEMORY_FLUSH_MODEL == "opus"
    assert db.setting("default_model") == "sonnet" and db.setting("activity_seen_comment_id") == "1"
    backup = sqlite3.connect(tmp_path / "agenthub.db.v2.bak")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 2 and _rows(backup, "comments") == before["comments"]
    assert sorted(p.name for p in tmp_path.glob("*.bak")) == ["agenthub.db.v2.bak"]  # one copy, taken before the first step
    with pytest.raises(sqlite3.IntegrityError):
        db.run("UPDATE comments SET kind = 'other' WHERE id = 1")
    with pytest.raises(sqlite3.IntegrityError):
        db.run("INSERT INTO memory_flushes (task_id, upto_event_id, model, started_at) VALUES (99, 0, 'opus', 1)")
    with pytest.raises(sqlite3.IntegrityError):
        db.run("INSERT INTO memory_flushes (task_id, upto_event_id, model, started_at, outcome) VALUES (1, 0, 'opus', 1, 'lost')")


# ---------------------------------------------------------------- version 3 → 4: who created a ticket (AC12, AC13)
SCHEMA_V3 = Path(__file__).with_name("schema_v3.sql")
TABLES_V3 = ("tickets", "comments", "tasks", "users", "turns", "task_events", "settings", "harness_runs",
             "memory_flushes", "memory_flush_entries")


def _version_3_file(path: Path) -> Path:
    """A database as the app wrote it before tickets named their creator: two tickets (one assigned to an AI user),
    a task and its child task, three comments (one of them AgentHub's note about a knowledge base change), a turn,
    chat lines, a memory flush with one entry, and the flush settings as Pablo changed them."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V3.read_text())
    for uid, name, kind, handle, initials, color, _ in SEED_USERS:
        conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, 'role')", (uid, name, kind, handle, initials, color))
    conn.executescript("""
        INSERT INTO tickets (id, title, description, stage, position, assignee_id, model, project, labels, created_at, updated_at)
            VALUES (1, 'Old ticket', 'Old text', 'in_progress', 1, 'engineer', 'opus', 'demo', '["x"]', 'c1', 'u1'),
                   (2, 'Pablo''s own', '', 'backlog', 2.5, 'pablo', 'haiku', NULL, '[]', 'c2', 'u2');
        INSERT INTO tasks (id, ticket_id, ai_user_id, origin, origin_comment_id, parent_task_id, title, title_source, model,
                           status, status_reason, waiting_on_task_id, session_id, system_prompt, token, running_ms,
                           running_since, created_at, updated_at)
            VALUES (1, 1, 'engineer', 'assignment', NULL, NULL, 'Kept title', 'ai', 'opus', 'waiting_on_user', NULL, 2,
                    's1', 'rules', 'tok1', 4200, NULL, 'c', 'u'),
                   (2, 1, 'devops', 'ai_user', 1, 1, NULL, NULL, 'opus', 'running', NULL, NULL, NULL, 'rules', 'tok2',
                    0, 7, 'c', 'u');
        INSERT INTO comments (id, ticket_id, author_id, body, task_id, reply_to_id, created_at, in_activity, kind)
            VALUES (1, 1, 'engineer', 'Created a task for DevOps', 1, NULL, 'c', 1, 'comment'),
                   (2, 1, 'devops', 'a question', 2, NULL, 'c', 0, 'comment'),
                   (3, 1, 'engineer', 'Saved to the knowledge base', 1, NULL, 'c', 1, 'knowledge');
        INSERT INTO turns (id, task_id, started_at, ended_at, outcome, input_tokens) VALUES (1, 1, 1, 2, 'completed', 50);
        INSERT INTO task_events (task_id, turn_id, kind, text, created_at, from_task_id)
            VALUES (1, 1, 'notice', 'assigned', 'c', NULL), (2, NULL, 'ai_user', 'check it', 'c', 1),
                   (1, -1, 'knowledge', 'Saved to the knowledge base', 'c', NULL);
        INSERT INTO memory_flushes (id, task_id, upto_event_id, model, started_at, ended_at, outcome, input_tokens)
            VALUES (1, 1, 1, 'haiku', 10, 20, 'completed', 900);
        INSERT INTO memory_flush_entries (id, flush_id, what, knowledge_base, file, sentence)
            VALUES (1, 1, 'created', 'engineer', 'learned_reports.md', 'Reports are HTML pages.');
        INSERT INTO settings VALUES ('default_model', 'opus'), ('activity_seen_comment_id', '0'),
                                    ('memory_flush', 'off'), ('memory_flush_model', 'haiku');
        PRAGMA user_version = 3;
    """)
    conn.close()
    return path


def test_a_version_3_file_gets_pablo_as_the_creator_of_every_ticket(tmp_path):
    # Constraint: AC12 — the installed database (version 3) moves to the current version at the first start; every
    #             ticket is Pablo's with no task, every other value of every row is kept, and a copy of the old file
    #             lies beside it.
    # Input: a version 3 file with two tickets, a task and its child, three comments (one a knowledge note), a turn,
    #        chat lines and a memory flush with an entry; opened by Database.
    # Expected output: version 5; each ticket row is its old row plus ('pablo', None); each comment row is its old row
    #                  plus answered 0 (Pablo wrote nothing); every other table unchanged; agenthub.db.v3.bak at
    #                  version 3 with the old rows and 11 ticket columns.
    path = _version_3_file(tmp_path / "agenthub.db")
    before = {t: _rows(sqlite3.connect(path), t) for t in TABLES_V3}
    db = Database(path)
    assert db.value("PRAGMA user_version") == 5
    assert _rows(db, "tickets") == _with_creator_pablo(before["tickets"])
    assert _rows(db, "comments") == [r + (0,) for r in before["comments"]]
    unchanged = [t for t in TABLES_V3 if t not in ("tickets", "comments")]
    assert {t: _rows(db, t) for t in unchanged} == {t: before[t] for t in unchanged}
    backup = sqlite3.connect(tmp_path / "agenthub.db.v3.bak")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 3
    assert {t: _rows(backup, t) for t in TABLES_V3} == before
    assert len(backup.execute("PRAGMA table_info(tickets)").fetchall()) == 11


def test_the_previous_versions_ticket_insert_is_accepted_and_reads_as_pablos(tmp_path):
    # Constraint: AC13 — after a deploy that went back, the previous code inserts tickets into a version 4 or later file.
    # Input: on a fresh file, the 10-column INSERT the version before this change ran, with foreign keys on.
    # Expected output: the row is accepted, created by Pablo with no task; an unknown creator or task is refused.
    db = Database(tmp_path / "agenthub.db")
    ticket = db.run(
        "INSERT INTO tickets (title, description, stage, position, assignee_id, model, project, labels, created_at, updated_at)"
        " VALUES ('old code', '', 'backlog', 1, 'engineer', 'opus', NULL, '[]', 'c', 'u')"
    )
    assert db.one("SELECT created_by_id, created_by_task_id FROM tickets WHERE id = ?", (ticket,)) == {
        "created_by_id": "pablo", "created_by_task_id": None}
    with pytest.raises(sqlite3.IntegrityError):
        db.run("UPDATE tickets SET created_by_id = 'nobody' WHERE id = ?", (ticket,))
    with pytest.raises(sqlite3.IntegrityError):
        db.run("UPDATE tickets SET created_by_task_id = 99 WHERE id = ?", (ticket,))


# ---------------------------------------------------------------- version 4 → 5: Activity lists only unanswered comments
SCHEMA_V4 = Path(__file__).with_name("schema_v4.sql")
TABLES_V4 = TABLES_V3


def _version_4_file(path: Path) -> Path:
    """A database as the app wrote it before comments recorded Pablo's answer. Ticket 1: an AI comment, AgentHub's
    knowledge note and a child task's comment (not listed), then a comment of Pablo, then an AI comment. Ticket 2:
    Engineer's comment, a chat message of Pablo in its task, Engineer's next comment; DevOps's comment, whose task got
    only a message of another task and a hand-over; Data Scientist's comment with a chat message in its own second."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA_V4.read_text())
    for uid, name, kind, handle, initials, color, _ in SEED_USERS:
        conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, ?, ?, 'role')", (uid, name, kind, handle, initials, color))
    conn.executescript("""
        INSERT INTO tickets (id, title, stage, position, assignee_id, model, created_at, updated_at, created_by_id)
            VALUES (1, 'Answered by a comment', 'in_progress', 1, 'engineer', 'opus', 'c1', 'u1', 'pablo'),
                   (2, 'Answered in a chat', 'in_progress', 2, 'engineer', 'opus', 'c2', 'u2', 'pablo');
        INSERT INTO tasks (id, ticket_id, ai_user_id, origin, parent_task_id, model, status, system_prompt, token,
                           created_at, updated_at)
            VALUES (1, 1, 'engineer', 'assignment', NULL, 'opus', 'waiting_on_user', 'rules', 'tok1', 'c', 'u'),
                   (2, 2, 'engineer', 'assignment', NULL, 'opus', 'waiting_on_user', 'rules', 'tok2', 'c', 'u'),
                   (3, 2, 'devops', 'mention', NULL, 'opus', 'waiting_on_user', 'rules', 'tok3', 'c', 'u'),
                   (4, 1, 'devops', 'ai_user', 1, 'opus', 'done', 'rules', 'tok4', 'c', 'u'),
                   (5, 2, 'data_scientist', 'mention', NULL, 'opus', 'waiting_on_user', 'rules', 'tok5', 'c', 'u');
        INSERT INTO comments (id, ticket_id, author_id, body, task_id, reply_to_id, created_at, in_activity, kind)
            VALUES (1, 1, 'engineer', 'a question', 1, NULL, '2026-01-01T00:00:01Z', 1, 'comment'),
                   (2, 1, 'engineer', 'Saved to the knowledge base', 1, NULL, '2026-01-01T00:00:01Z', 1, 'knowledge'),
                   (3, 1, 'devops', 'for my parent', 4, NULL, '2026-01-01T00:00:01Z', 0, 'comment'),
                   (4, 1, 'pablo', 'my answer', NULL, NULL, '2026-01-01T00:00:02Z', 1, 'comment'),
                   (5, 1, 'engineer', 'after the answer', 1, NULL, '2026-01-01T00:00:03Z', 1, 'comment'),
                   (6, 2, 'engineer', 'engineer asks', 2, NULL, '2026-01-01T00:00:01Z', 1, 'comment'),
                   (7, 2, 'devops', 'devops asks', 3, NULL, '2026-01-01T00:00:01Z', 1, 'comment'),
                   (8, 2, 'engineer', 'engineer again', 2, NULL, '2026-01-01T00:00:03Z', 1, 'comment'),
                   (9, 2, 'data_scientist', 'same second', 5, NULL, '2026-01-01T00:00:05Z', 1, 'comment');
        INSERT INTO task_events (task_id, turn_id, comment_id, kind, text, created_at, from_task_id)
            VALUES (1, 1, NULL, 'notice', 'assigned', '2026-01-01T00:00:00Z', NULL),
                   (4, 2, NULL, 'ai_user', 'please check', '2026-01-01T00:00:00Z', 1),
                   (1, 3, 4, 'user', 'my answer', '2026-01-01T00:00:02Z', NULL),
                   (2, 4, NULL, 'user', 'chat answer', '2026-01-01T00:00:02Z', NULL),
                   (3, 5, NULL, 'ai_user', 'from engineer', '2026-01-01T00:00:02Z', 2),
                   (3, 6, NULL, 'notice', 'handed over', '2026-01-01T00:00:09Z', NULL),
                   (5, 7, NULL, 'user', 'too fast', '2026-01-01T00:00:05Z', NULL);
        INSERT INTO settings VALUES ('default_model', 'opus'), ('activity_seen_comment_id', '6'),
                                    ('memory_flush', 'on'), ('memory_flush_model', 'opus');
        PRAGMA user_version = 4;
    """)
    conn.close()
    return path


def test_a_version_4_file_marks_the_comments_pablo_already_answered(tmp_path):
    # Constraint: AC13, AC14 — at the first start with this change, an AI comment with a later comment of Pablo on its
    #             ticket, or a later chat message of his in its task, is marked answered (knowledge notes too); every
    #             other value of every row is kept, and a copy of the old file lies beside it.
    # Input: the version 4 file of _version_4_file, opened by Database.
    # Expected output: version 5; answered 1 for comments 1-3 (before Pablo's comment 4) and 6 (before the chat
    #                  message in its task); 0 for Pablo's own, the later ones, the other task's and the same-second one;
    #                  each comment row is its old row plus that value; every other table unchanged;
    #                  agenthub.db.v4.bak at version 4 with the old rows.
    path = _version_4_file(tmp_path / "agenthub.db")
    before = {t: _rows(sqlite3.connect(path), t) for t in TABLES_V4}
    db = Database(path)
    assert db.value("PRAGMA user_version") == 5
    answered = {1: 1, 2: 1, 3: 1, 4: 0, 5: 0, 6: 1, 7: 0, 8: 0, 9: 0}
    assert _rows(db, "comments") == [r + (answered[r[0]],) for r in before["comments"]]
    unchanged = [t for t in TABLES_V4 if t != "comments"]
    assert {t: _rows(db, t) for t in unchanged} == {t: before[t] for t in unchanged}
    backup = sqlite3.connect(tmp_path / "agenthub.db.v4.bak")
    assert backup.execute("PRAGMA user_version").fetchone()[0] == 4
    assert {t: _rows(backup, t) for t in TABLES_V4} == before


def test_the_previous_versions_comment_insert_is_accepted_and_reads_as_unanswered(tmp_path):
    # Constraint: after a deploy that went back, the previous code inserts comments into a version 5 file.
    # Input: on a fresh file, the 6-column INSERT of an AI comment the version before this change ran.
    # Expected output: the row is accepted and reads answered 0.
    db = Database(tmp_path / "agenthub.db")
    ticket = db.run(
        "INSERT INTO tickets (title, stage, position, assignee_id, model, created_at, updated_at)"
        " VALUES ('t', 'backlog', 1, 'engineer', 'opus', 'c', 'u')"
    )
    comment = db.run(
        "INSERT INTO comments (ticket_id, author_id, body, task_id, created_at, in_activity) VALUES (?, 'engineer', 'x', NULL, 'c', 1)",
        (ticket,),
    )
    assert db.value("SELECT answered FROM comments WHERE id = ?", (comment,)) == 0
