"""Task state machine: start, queue, turn end, stop, archive, timer, session tokens, restart recovery.

A task is `running`, `waiting_on_user`, `done` or `archived`; it is open in the first three.
Messages are stored as chat events; a `user` (Pablo), `ai_user` (another task's AI user) or `notice`
event without a turn is queued and becomes part of the next turn. One turn runs at a time per task.

A task created by another task's session (origin `ai_user`) has that task as its parent and answers
to it while the parent is not archived (`answers_to`): its questions and its result go to the parent,
and while it waits it waits on the parent's AI user, not on Pablo.
The turn status `waiting_on_child` is stored as `waiting_on_user` with `waiting_on_task_id` set.

At the end of every turn the knowledge files the turn's session created, changed or deleted (in its own
knowledge base and the shared one) are shown on the task and on its ticket; a turn that leaves the task
`done` asks for a memory flush (`memory_flush.py`), which runs apart and is never waited for.
"""

from __future__ import annotations

import logging
import os
import secrets
import signal
import sqlite3
import subprocess
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .config import check_model
from .db import now_iso, now_ms
from .errors import HubError
from .knowledge import SHARED
from .knowledge_notes import announce, updated_line
from .sessions import TurnOutcome, tool_hint

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("agenthub.tasks")

OPEN = ("running", "waiting_on_user", "done")
STATUSES = ("running", "waiting_on_user", "done", "archived")
TOKENS = {"input": "input_tokens", "output": "output_tokens", "cache_creation": "cache_creation_tokens", "cache_read": "cache_read_tokens"}
TOKEN_SUM = " + ".join(TOKENS.values())
STOP_GRACE_S = 5
NO_TURN = -1  # turn_id of an event delivered outside any model turn (system, error, gate events)
INPUT_KINDS = ("user", "notice", "ai_user")  # the chat events that are a turn's input
INPUT_KINDS_SQL = "(" + ", ".join(f"'{k}'" for k in INPUT_KINDS) + ")"


def token_assignments() -> str:
    """`input_tokens = ?, output_tokens = ?, …`, for UPDATEs whose arguments follow TOKENS' order."""
    return ", ".join(f"{c} = ?" for c in TOKENS.values())

TASK_SELECT = f"""
SELECT t.*, k.title AS ticket_title,
  (SELECT COALESCE(SUM({TOKEN_SUM}), 0) FROM turns WHERE task_id = t.id) AS session_tokens,
  (SELECT COALESCE(SUM({TOKEN_SUM}), 0) FROM harness_runs WHERE task_id = t.id) AS harness_tokens,
  (SELECT COALESCE(SUM({TOKEN_SUM}), 0) FROM memory_flushes WHERE task_id = t.id) AS memory_flush_tokens,
  (SELECT text FROM task_events WHERE task_id = t.id AND kind IN {INPUT_KINDS_SQL} ORDER BY id LIMIT 1) AS first_message
FROM tasks t LEFT JOIN tickets k ON k.id = t.ticket_id
"""


@dataclass
class ActiveTurn:
    turn_id: int
    n: int
    started_ms: int
    proc: subprocess.Popen | None = None
    stopped: bool = False
    thread: threading.Thread | None = None
    texts: list[str] = field(default_factory=list)  # assistant text of this turn, for a reply without structured output


def ticket_key(ticket_id: int | None) -> str | None:
    return f"AH-{ticket_id}" if ticket_id else None


def _first_words(text: str | None, n: int = 8) -> str:
    words = " ".join((text or "").split()).split(" ")
    short = " ".join(words[:n])
    return short + ("…" if len(words) > n else "")


def _display_title(row: dict) -> str:
    return row["title"] or row["ticket_title"] or _first_words(row["first_message"]) or f"Task {row['id']}"


class Tasks:
    def __init__(self, hub: "Hub"):
        self.hub = hub
        self.db = hub.db
        self.lock = threading.RLock()
        self._active: dict[int, ActiveTurn] = {}

    # ================================================================ reading
    def get(self, task_id: int) -> dict | None:
        return self.db.one("SELECT * FROM tasks WHERE id = ?", (task_id,))

    def by_token(self, token: str) -> dict | None:
        return self.db.one("SELECT * FROM tasks WHERE token = ?", (token,))

    def open_task(self, ticket_id: int, ai_user_id: str) -> dict | None:
        """The one open task of that AI user on that ticket (AC4, AC45)."""
        return self.db.one(
            "SELECT * FROM tasks WHERE ticket_id = ? AND ai_user_id = ? AND status <> 'archived'",
            (ticket_id, ai_user_id),
        )

    def is_working(self, task_id: int) -> bool:
        return task_id in self._active

    def answers_to(self, task: dict) -> dict | None:
        """The parent task a task answers to: its parent, unless it has none or the parent is archived."""
        if not task.get("parent_task_id"):
            return None
        parent = self.get(task["parent_task_id"])
        return parent if parent and parent["status"] != "archived" else None

    def waiting_on(self, row: dict) -> dict | None:
        """The task a waiting task waits on; None when it waits on Pablo or is not waiting."""
        if row["status"] != "waiting_on_user":
            return None
        if row["waiting_on_task_id"] and (child := self.get(row["waiting_on_task_id"])):
            return {"task_id": child["id"], "ai_user_id": child["ai_user_id"]}  # the parent said waiting_on_child
        if parent := self.answers_to(row):
            return {"task_id": parent["id"], "ai_user_id": parent["ai_user_id"]}  # a waiting child waits on its parent
        return None

    def ref(self, task_id: int) -> dict | None:
        """How a task is named where another task, a comment or a ticket points at it."""
        row = self.db.one(TASK_SELECT + " WHERE t.id = ?", (task_id,))
        return self._ref(row) if row else None

    def _ref(self, row: dict) -> dict:
        return {
            "id": row["id"],
            "ai_user_id": row["ai_user_id"],
            "title": row["title"],
            "display_title": _display_title(row),
            "status": row["status"],
            "waiting_on": self.waiting_on(row),
        }

    def _view(self, row: dict) -> dict:
        title = row["title"]
        runs = self.db.all(
            f"SELECT run_id, status, pending_kind, {TOKEN_SUM} AS tokens FROM harness_runs WHERE task_id = ? ORDER BY started_at",
            (row["id"],),
        )
        return {
            "id": row["id"],
            "ticket_id": row["ticket_id"],
            "ticket_key": ticket_key(row["ticket_id"]),
            "ticket_title": row["ticket_title"],
            "ai_user_id": row["ai_user_id"],
            "origin": row["origin"],
            "origin_comment_id": row["origin_comment_id"],
            "title": title,
            "title_source": row["title_source"],
            "display_title": _display_title(row),
            "model": row["model"],
            "status": row["status"],
            "status_reason": row["status_reason"],
            "waiting_on": self.waiting_on(row),
            "parent": self.ref(row["parent_task_id"]) if row["parent_task_id"] else None,
            "children": [self._ref(r) for r in self.db.all(TASK_SELECT + " WHERE t.parent_task_id = ? ORDER BY t.id", (row["id"],))],
            "open": row["status"] in OPEN,
            "session_id": row["session_id"],
            "running_ms": row["running_ms"],
            "running_since": row["running_since"],
            "session_tokens": row["session_tokens"],
            "harness_tokens": row["harness_tokens"],
            "memory_flush_tokens": row["memory_flush_tokens"],
            "harness_runs": runs,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def view(self, task_id: int, with_events: bool = False) -> dict:
        row = self.db.one(TASK_SELECT + " WHERE t.id = ?", (task_id,))
        if row is None:
            raise HubError(f"task {task_id} not found", 404)
        out = self._view(row)
        if with_events:
            out["events"] = self.events_of(task_id)
        return out

    def list(self, status: str | None = None) -> list[dict]:
        if status in (None, "", "open"):
            rows = self.db.all(TASK_SELECT + " WHERE t.status <> 'archived' ORDER BY t.id DESC")
        elif status == "all":
            rows = self.db.all(TASK_SELECT + " ORDER BY t.id DESC")
        elif status in STATUSES:
            rows = self.db.all(TASK_SELECT + " WHERE t.status = ? ORDER BY t.id DESC", (status,))
        else:
            raise HubError(f"unknown status filter {status!r}", 422)
        return [self._view(r) for r in rows]

    def for_ticket(self, ticket_id: int) -> list[dict]:
        """Every task attached to the ticket, archived ones too, oldest first (AC47)."""
        return [self._view(r) for r in self.db.all(TASK_SELECT + " WHERE t.ticket_id = ? ORDER BY t.id", (ticket_id,))]

    def events_of(self, task_id: int) -> list[dict]:
        rows = self.db.all(
            "SELECT e.*, f.ai_user_id AS from_ai_user_id FROM task_events e LEFT JOIN tasks f ON f.id = e.from_task_id"
            " WHERE e.task_id = ? ORDER BY e.id",
            (task_id,),
        )
        return [
            {
                "id": e["id"],
                "kind": e["kind"],
                "text": e["text"],
                "created_at": e["created_at"],
                "comment_id": e["comment_id"],
                "from_task": {"task_id": e["from_task_id"], "ai_user_id": e["from_ai_user_id"]} if e["from_task_id"] else None,
                "queued": e["turn_id"] is None and e["kind"] in INPUT_KINDS,
            }
            for e in rows
        ]

    # ================================================================ writing
    def create(
        self,
        ai_user_id: str,
        model: str,
        first_message: str,
        ticket_id: int | None = None,
        origin: str = "manual",
        origin_comment_id: int | None = None,
        first_kind: str = "user",
        parent_task_id: int | None = None,
    ) -> dict:
        """With `first_kind="ai_user"` the first message is stored as sent by the parent task."""
        ai = self.db.user(ai_user_id)
        if not ai or ai["kind"] != "ai":
            raise HubError("a task needs an AI user", 422)
        check_model(self.hub.config, model)
        if not first_message.strip():
            raise HubError("a task needs a first message", 422)
        # the other AI users are read now, not cached, so a changed role or user shows in the next task
        system_prompt = self.hub.sessions.compose_system_prompt(ai, self.db.other_ai_users(ai["id"]))
        now = now_iso()
        with self.lock:
            try:
                with self.db.transaction() as conn:
                    task_id = conn.execute(
                        "INSERT INTO tasks (ticket_id, ai_user_id, origin, origin_comment_id, parent_task_id, model, status,"
                        " system_prompt, token, running_ms, running_since, created_at, updated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, 0, ?, ?, ?)",
                        (ticket_id, ai_user_id, origin, origin_comment_id, parent_task_id, model, system_prompt,
                         secrets.token_urlsafe(24), now_ms(), now, now),
                    ).lastrowid
                    conn.execute(
                        "INSERT INTO task_events (task_id, kind, text, created_at, from_task_id) VALUES (?, ?, ?, ?, ?)",
                        (task_id, first_kind, first_message, now, parent_task_id if first_kind == "ai_user" else None),
                    )
            except sqlite3.IntegrityError:
                raise HubError(f"{ai['name']} already has an open task on this ticket", 409)
            self._kick(task_id)
        self._publish(task_id)
        return self.view(task_id)

    def send(self, task_id: int, text: str, kind: str = "user", comment_id: int | None = None, from_task_id: int | None = None) -> dict:
        """Deliver a message: queued while a turn runs, else it starts the next turn (AC15).
        `from_task_id`: the task that sends an `ai_user` message."""
        if not text.strip():
            raise HubError("the message is empty", 422)
        with self.lock:
            task = self._require(task_id)
            if task["status"] == "archived":
                raise HubError("this task is archived and takes no further messages", 409)
            self.add_event(task_id, kind, text, comment_id=comment_id, queued=True, from_task_id=from_task_id)
            if kind == "user" and comment_id is None:  # Pablo wrote in the chat itself
                self.hub.tickets.mark_task_comments_answered(task_id)
            if task["status"] != "running":  # also while a stopped turn is still finishing
                self._set_status(task_id, "running", reason=None)
            if task_id not in self._active:
                self._kick(task_id)
        self._publish(task_id)
        return self.view(task_id)

    def stop(self, task_id: int) -> dict:
        """End the work: the turn's process group and the task's live harness run (AC14)."""
        with self.lock:
            task = self._require(task_id)
            if task["status"] == "archived":
                raise HubError("this task is archived", 409)
            if task["status"] != "running":
                return self.view(task_id)
            active = self._active.get(task_id)
            if active:
                active.stopped = True
                if active.proc:
                    terminate(active.proc)
            self.hub.ui_bridge.stop_runs(task_id)
            self._set_status(task_id, "waiting_on_user", reason=None)
            self.add_event(task_id, "system", "Stopped by Pablo")
        self._publish(task_id)
        return self.view(task_id)

    def archive(self, task_id: int) -> dict:
        with self.lock:
            task = self._require(task_id)
            if task["status"] != "done":
                raise HubError("only a done task can be archived", 409)
            self._set_status(task_id, "archived", reason=None)
        self._publish(task_id)
        return self.view(task_id)

    def update(self, task_id: int, title: str | None = None, model: str | None = None) -> dict:
        with self.lock:
            task = self._require(task_id)
            if task["status"] == "archived":
                raise HubError("this task is archived", 409)
            if title is not None:
                if not title.strip():
                    raise HubError("the title is empty", 422)
                self.db.run(
                    "UPDATE tasks SET title = ?, title_source = 'human', updated_at = ? WHERE id = ?",
                    (title.strip(), now_iso(), task_id),
                )
            if model is not None:
                check_model(self.hub.config, model)
                self.db.run("UPDATE tasks SET model = ?, updated_at = ? WHERE id = ?", (model, now_iso(), task_id))
        self._publish(task_id)
        return self.view(task_id)

    def set_ai_title(self, task_id: int, title: str) -> bool:
        """A title written by the AI user; ignored once Pablo has edited the title (AC10, AC11)."""
        title = " ".join(title.split())[:200]
        if not title:
            return False
        changed = self.db.run(
            "UPDATE tasks SET title = ?, title_source = 'ai', updated_at = ? WHERE id = ? AND COALESCE(title_source, '') <> 'human'",
            (title, now_iso(), task_id),
        )
        if changed:
            self._publish(task_id)
        return bool(changed)

    def set_waiting(self, task_id: int, reason: str | None = None) -> None:
        """Used by the UI bridge when a gate is posted (AC28)."""
        with self.lock:
            task = self.get(task_id)
            if task and task["status"] in ("running", "done") and task_id not in self._active:
                self._set_status(task_id, "waiting_on_user", reason=reason)
        self._publish(task_id)

    def settle(self, task_id: int) -> None:
        """A harness run of the task ended: a task with no turn running and nothing queued waits on Pablo."""
        with self.lock:
            task = self.get(task_id)
            if not task or task["status"] != "running" or task_id in self._active:
                return
            if self._queued(task_id):
                self._kick(task_id)
            elif not self.hub.ui_bridge.has_live_run(task_id):
                self._set_status(task_id, "waiting_on_user", reason=None)
        self._publish(task_id)

    def add_event(
        self, task_id: int, kind: str, text: str, comment_id: int | None = None, queued: bool = False,
        turn_id: int | None = None, from_task_id: int | None = None,
    ) -> int:
        """`queued` input events have no turn yet; every other event is stored as delivered (NO_TURN when none)."""
        if not queued and turn_id is None:
            turn_id = NO_TURN
        event_id = self.db.run(
            "INSERT INTO task_events (task_id, turn_id, comment_id, kind, text, created_at, from_task_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, None if queued else turn_id, comment_id, kind, text, now_iso(), from_task_id),
        )
        self.hub.events.publish("tasks", task_id)
        return event_id

    # ================================================================ turns
    def _queued(self, task_id: int) -> list[dict]:
        return self.db.all(
            f"SELECT * FROM task_events WHERE task_id = ? AND turn_id IS NULL AND kind IN {INPUT_KINDS_SQL} ORDER BY id",
            (task_id,),
        )

    def _kick(self, task_id: int) -> None:
        """Start a turn with every queued message, unless one is running. Called with the lock held."""
        if task_id in self._active:
            return
        queued = self._queued(task_id)
        if not queued:
            return
        task = self.get(task_id)
        login = self.hub.sessions.login_status()
        if not login["logged_in"]:
            reason = f"cannot start: {login['detail'] or 'Claude is not logged in on this machine'}"
            self._set_status(task_id, "waiting_on_user", reason=reason)
            self.add_event(task_id, "error", reason)
            return
        n = (self.db.value("SELECT COUNT(*) FROM turns WHERE task_id = ?", (task_id,)) or 0) + 1
        started = now_ms()
        turn_id = self.db.run(
            "INSERT INTO turns (task_id, started_at, last_event_at, model, session_id) VALUES (?, ?, ?, ?, ?)",
            (task_id, started, started, task["model"], task["session_id"]),
        )
        ids = [e["id"] for e in queued]
        self.db.run(f"UPDATE task_events SET turn_id = ? WHERE id IN ({','.join('?' * len(ids))})", (turn_id, *ids))
        if task["status"] != "running":
            self._set_status(task_id, "running", reason=None)
        else:
            self.db.run("UPDATE tasks SET status_reason = NULL WHERE id = ?", (task_id,))
        prompt = self._prompt(task, queued)
        active = ActiveTurn(turn_id=turn_id, n=n, started_ms=started)
        self._active[task_id] = active
        active.thread = threading.Thread(
            target=self._run, args=(task_id, active, prompt, task["session_id"]), name=f"task-{task_id}-turn-{n}", daemon=True
        )
        active.thread.start()

    def _prompt(self, task: dict, events: list[dict]) -> str:
        key = ticket_key(task["ticket_id"])
        parts = []
        for e in events:
            if e["kind"] == "user":
                head = f"Pablo commented on ticket {key}:" if e["comment_id"] and key else "Message from Pablo:"
            elif e["kind"] == "ai_user":
                head = f"Message from {self.sender_name(e['from_task_id'])}:"
            else:
                head = "From AgentHub:"
            parts.append(f"{head}\n\n{e['text'].strip()}")
        return self.hub.ui_bridge.reply_prefix(task, events) + "\n\n---\n\n".join(parts)

    def sender_name(self, task_id: int | None) -> str:
        """`DevOps (task 14)`: how a message from another task names its sender."""
        sender = self.get(task_id) if task_id else None
        if sender is None:
            return "another AI user"
        return f"{self.db.user(sender['ai_user_id'])['name']} (task {sender['id']})"

    def _history_prompt(self, task_id: int, turn_id: int, prompt: str) -> str:
        """First message of a replacement session: the task's earlier conversation from the database."""
        kinds = "(" + ", ".join(f"'{k}'" for k in (*INPUT_KINDS, "reply")) + ")"
        rows = self.db.all(
            f"SELECT kind, text, from_task_id FROM task_events WHERE task_id = ? AND kind IN {kinds} AND turn_id IS NOT NULL"
            " AND turn_id <> ? ORDER BY id",
            (task_id, turn_id),
        )
        who = {"user": "Pablo", "notice": "AgentHub", "reply": "You"}

        def speaker(r: dict) -> str:
            return self.sender_name(r["from_task_id"]) if r["kind"] == "ai_user" else who[r["kind"]]

        history = "\n\n".join(f"[{speaker(r)}]\n{r['text'].strip()}" for r in rows)
        return (
            "Your earlier session of this task could not be continued, so this is a new session. "
            "The conversation of the task so far:\n\n" + history + "\n\n--- New input ---\n\n" + prompt
        )

    def _run(self, task_id: int, active: ActiveTurn, prompt: str, resume: str | None) -> None:
        try:
            outcome = self._launch(task_id, active, prompt, resume)
            if outcome.session_lost and not active.stopped:
                self.db.run("UPDATE tasks SET session_id = NULL WHERE id = ?", (task_id,))
                self.add_event(task_id, "system", "The earlier session could not be continued; continuing in a new session with the task's history.")
                outcome = self._launch(task_id, active, self._history_prompt(task_id, active.turn_id, prompt), None)
        except Exception as e:  # a bug here must not leave the task running forever
            log.exception("turn of task %s failed", task_id)
            outcome = TurnOutcome(ok=False, error=f"internal error: {e}")
        try:
            self._finish(task_id, active, outcome)
        except Exception as e:
            log.exception("finishing the turn of task %s failed", task_id)
            with self.lock:
                self._active.pop(task_id, None)
                self._set_status(task_id, "waiting_on_user", reason=f"internal error: {e}")
            self._publish(task_id)

    def _launch(self, task_id: int, active: ActiveTurn, prompt: str, resume: str | None) -> TurnOutcome:
        task = self.get(task_id)
        ai = self.db.user(task["ai_user_id"])

        def on_process(proc: subprocess.Popen) -> None:
            active.proc = proc
            if active.stopped:
                terminate(proc)

        def on_session(session_id: str) -> None:
            self.db.run("UPDATE tasks SET session_id = ? WHERE id = ?", (session_id, task_id))
            self.db.run("UPDATE turns SET session_id = ? WHERE id = ?", (session_id, active.turn_id))

        return self.hub.sessions.run_turn(
            task, ai, ticket_key(task["ticket_id"]), prompt, active.n, resume,
            on_event=lambda ev: self._on_stream_event(task_id, active, ev),
            on_process=on_process,
            on_session=on_session,
        )

    def _on_stream_event(self, task_id: int, active: ActiveTurn, ev: dict) -> None:
        self.db.run("UPDATE turns SET last_event_at = ? WHERE id = ?", (now_ms(), active.turn_id))
        if ev.get("type") == "rate_limit_event":
            self.hub.usage.record_event(ev)
        if ev.get("type") != "assistant":
            return
        for block in (ev.get("message") or {}).get("content") or []:
            if block.get("type") == "text" and block.get("text", "").strip():
                active.texts.append(block["text"])
                self.add_event(task_id, "assistant", block["text"].strip(), turn_id=active.turn_id)
            elif block.get("type") == "tool_use" and block.get("name") != "StructuredOutput":
                self.add_event(task_id, "tool", f"{block.get('name', 'tool')} {tool_hint(block)}".strip(), turn_id=active.turn_id)

    def _own_tokens(self, task_id: int, turn_id: int, session_id: str | None, reported: dict | None) -> dict:
        """This turn's own use from the session total the process reported (AC13)."""
        if not reported:
            return {k: 0 for k in TOKENS}
        earlier_row = self.db.one(
            "SELECT " + ", ".join(f"COALESCE(SUM({c}), 0) AS {k}" for k, c in TOKENS.items())
            + " FROM turns WHERE task_id = ? AND session_id IS ? AND id <> ?",
            (task_id, session_id, turn_id),
        ) or {}
        earlier = {k: int(earlier_row.get(k) or 0) for k in TOKENS}
        rep = {k: int(reported.get(k) or 0) for k in TOKENS}
        if sum(rep.values()) >= sum(earlier.values()):
            return {k: max(0, rep[k] - earlier[k]) for k in TOKENS}
        return rep  # a lower figure: a new session's own total

    def _finish(self, task_id: int, active: ActiveTurn, outcome: TurnOutcome) -> None:
        with self.lock:
            task = self.get(task_id)
            session_id = outcome.session_id or task["session_id"]
            own = self._own_tokens(task_id, active.turn_id, session_id, outcome.tokens)
            kind = "stopped" if active.stopped else ("completed" if outcome.ok else "failed")
            self.db.run(
                f"UPDATE turns SET ended_at = ?, session_id = ?, outcome = ?, {token_assignments()} WHERE id = ?",
                (now_ms(), session_id, kind, *[own[k] for k in TOKENS], active.turn_id),
            )
            if session_id:
                self.db.run("UPDATE tasks SET session_id = ? WHERE id = ?", (session_id, task_id))
            structured = outcome.structured
            reason = None
            reply = ""
            if not active.stopped:
                if outcome.ok:
                    message = structured["message"] if structured else (active.texts[-1] if active.texts else outcome.result_text)
                    reply = self.hub.reports.with_report_links(task_id, active.started_ms, message or "").strip()
                    if reply:
                        self.add_event(task_id, "reply", reply, turn_id=active.turn_id)
                        if task["ticket_id"]:
                            self.hub.tickets.post_ai_comment(task["ticket_id"], task["ai_user_id"], reply, task_id)
                    if structured and structured["title"] and not task["title"]:
                        self.set_ai_title(task_id, structured["title"])
                else:
                    reason = outcome.error or "the turn failed"
                    self.add_event(task_id, "error", reason, turn_id=active.turn_id)
            parent_hears = self._what_parent_hears(task_id, active, outcome, structured, reply)
        task = self.get(task_id)
        # before the sync, so nothing the sync pulls counts as this turn's; also a stopped or failed turn may have written
        changed = self.hub.knowledge.take_changes([task["ai_user_id"], SHARED])
        ai_name = self.db.user(task["ai_user_id"])["name"]
        sync = self.hub.private.sync(f"task {task_id} ({ai_name}): {task['title'] or ''}".strip())
        if sync.error:
            reason = f"private folder not pushed: {sync.error}"
            self.add_event(task_id, "error", reason)
        announce(self.hub, task, [updated_line(ai_name, c) for c in changed], comment=True)  # AC25
        with self.lock:
            self._active.pop(task_id, None)
            if self._next_status_after_turn(task_id, active, outcome, structured, reason):
                self.hub.memory_flush.request(task_id)
        if parent_hears:
            self.hub.children.report(self.get(task_id), reply, parent_hears)
        self._publish(task_id)
        self.hub.events.publish("tickets")
        self.hub.events.publish("activity")
        # unconditional: a session that pushed its own knowledge file leaves the sync nothing to report
        self.hub.events.publish("knowledge")

    def _what_parent_hears(self, task_id: int, active: ActiveTurn, outcome: TurnOutcome, structured: dict | None, reply: str) -> str | None:
        """What this turn's message is for the task's parent: `question`, `result` or nothing. Called with the lock held."""
        if not reply or active.stopped or not outcome.ok:
            return None  # a stopped or failed turn tells nobody
        if self.hub.ui_bridge.has_live_run(task_id):
            return None  # a progress note while the task's harness run works
        stated = structured["status"] if structured else "waiting_on_user"  # the status the turn ends with
        if stated == "waiting_on_user" or self.hub.ui_bridge.pending_gate(task_id):
            return "question"  # a task cannot be done while its gate waits
        if stated == "done":
            return "result"
        return None  # waiting_on_child: a progress note, not sent

    def _next_status_after_turn(self, task_id: int, active: ActiveTurn, outcome: TurnOutcome, structured: dict | None, reason: str | None) -> bool:
        """Pick the task's status once its turn has ended; True when it set `done`. Called with the lock held."""
        task = self.get(task_id)
        if self._queued(task_id) and task["status"] != "archived":
            # messages arrived during the turn, or after Stop while it was finishing: run them next
            self._kick(task_id)
        elif active.stopped or task["status"] != "running":
            pass  # stop already set the status
        elif self.hub.ui_bridge.pending_gate(task_id):
            # a posted gate waits on Pablo's reply
            self._set_status(task_id, "waiting_on_user", reason=reason)
        elif self.hub.ui_bridge.has_live_run(task_id) and outcome.ok:
            # a live harness run keeps the task running
            self.db.run("UPDATE tasks SET status_reason = ? WHERE id = ?", (reason, task_id))
        else:
            # the AI user's own choice, or waiting on Pablo after a failed turn
            status = structured["status"] if (outcome.ok and structured) else "waiting_on_user"
            if status == "waiting_on_child":
                self._set_status(task_id, "waiting_on_user", reason=reason, waiting_on=self._pending_child(task_id))
            else:
                self._set_status(task_id, status, reason=reason)
                return status == "done"
        return False

    def _pending_child(self, task_id: int) -> int | None:
        """The newest child still at work: running, or waiting on a child of its own."""
        return self.db.value(
            "SELECT id FROM tasks WHERE parent_task_id = ?"
            " AND (status = 'running' OR (status = 'waiting_on_user' AND waiting_on_task_id IS NOT NULL)) ORDER BY id DESC LIMIT 1",
            (task_id,),
        )

    # ================================================================ status and timer
    def _set_status(self, task_id: int, status: str, reason: str | None, waiting_on: int | None = None) -> None:
        """Change the status; the timer runs only while the status is running (AC12).
        `waiting_on`: the child a waiting parent said it waits for; any other change clears it."""
        task = self.get(task_id)
        now = now_ms()
        running_ms, since = task["running_ms"], task["running_since"]
        # leaving running banks the elapsed time; entering running starts the clock
        if task["status"] == "running" and status != "running" and since:
            running_ms += max(0, now - since)
        if status != "running":
            since = None
        elif task["status"] != "running" or since is None:
            since = now
        self.db.run(
            "UPDATE tasks SET status = ?, status_reason = ?, waiting_on_task_id = ?, running_ms = ?, running_since = ?, updated_at = ?"
            " WHERE id = ?",
            (status, reason, waiting_on, running_ms, since, now_iso(), task_id),
        )

    def recover(self, live_task_ids: set[int] | None = None) -> None:
        """At app start: no task stays running that is not working (AC18)."""
        live = live_task_ids or set()
        for turn in self.db.all("SELECT * FROM turns WHERE ended_at IS NULL"):
            self.db.run(
                "UPDATE turns SET ended_at = ?, outcome = 'interrupted' WHERE id = ?",
                (turn["last_event_at"] or turn["started_at"], turn["id"]),
            )
        for task in self.db.all("SELECT * FROM tasks WHERE status = 'running'"):
            if task["id"] in live:
                continue
            since = task["running_since"]
            last = self.db.value("SELECT MAX(last_event_at) FROM turns WHERE task_id = ?", (task["id"],)) or since
            running_ms = task["running_ms"] + (max(0, last - since) if since else 0)
            self.db.run(
                "UPDATE tasks SET status = 'waiting_on_user', status_reason = 'interrupted by a restart', running_ms = ?,"
                " running_since = NULL, updated_at = ? WHERE id = ?",
                (running_ms, now_iso(), task["id"]),
            )
            self.add_event(task["id"], "system", "Interrupted by a restart of AgentHub; a new message continues the task.")

    def shutdown(self) -> None:
        with self.lock:
            for active in self._active.values():
                if active.proc:
                    terminate(active.proc)

    # ================================================================ helpers
    def _require(self, task_id: int) -> dict:
        task = self.get(task_id)
        if task is None:
            raise HubError(f"task {task_id} not found", 404)
        return task

    def _publish(self, task_id: int) -> None:
        self.hub.events.publish("tasks", task_id)


def terminate(proc: subprocess.Popen) -> None:
    """SIGTERM to the process group of a turn (or of a memory flush session), SIGKILL after a grace period."""
    def signal_group(sig: int) -> None:
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass

    signal_group(signal.SIGTERM)

    def later() -> None:
        if proc.poll() is None:
            signal_group(signal.SIGKILL)

    threading.Timer(STOP_GRACE_S, later).start()
