"""The record of the memory flush sessions: one row per session (`memory_flushes`) and one row per thing
a session did (`memory_flush_entries`): a file it created, changed or removed, a fact it handed to
another AI user's task, a fact it did not save.

This module holds every statement on the two tables besides the flush tokens of `TASK_SELECT`. The
worker of `memory_flush` writes them; Settings reads the usage figures (`usage`) and the page
"Memory flushes" the list (`sessions`). Both reads share one condition and one sum, so the figures
of a period and the rows of the page under the same filter add up by construction.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .db import now_ms
from .errors import HubError
from .tasks import TOKEN_SUM, TOKENS, ticket_key, token_assignments

if TYPE_CHECKING:
    from .hub import Hub

WEEK_MS = 7 * 24 * 3600 * 1000
PAGE_SIZE = 50
RESTARTED = "AgentHub was restarted while it ran"
ENTRY_FIELDS = ("what", "knowledge_base", "file", "ai_user_id", "child_task_id", "sentence")
# a fact added is a file a session created or changed; a removed file and a fact about another role are not
FACTS = "(SELECT COUNT(*) FROM memory_flush_entries e WHERE e.flush_id = f.id AND e.what IN ('created', 'changed'))"
CHANGED_SOMETHING = (
    "EXISTS (SELECT 1 FROM memory_flush_entries e WHERE e.flush_id = f.id AND e.what IN ('created', 'changed', 'removed'))"
)


class FlushLog:
    def __init__(self, hub: "Hub"):
        self.hub = hub
        self.db = hub.db

    # ================================================================ writing (the worker)
    def start(self, task_id: int, upto_event_id: int, model: str) -> int:
        """The row of a session that starts now; its id."""
        flush_id = self.db.run(
            "INSERT INTO memory_flushes (task_id, upto_event_id, model, started_at) VALUES (?, ?, ?, ?)",
            (task_id, upto_event_id, model, now_ms()),
        )
        self.hub.events.publish("memory_flushes", flush_id)
        return flush_id

    def set_tokens(self, flush_id: int, tokens: dict | None) -> None:
        """The session's tokens, whatever its result; nothing when the process reported none."""
        if not tokens:
            return
        self.db.run(
            f"UPDATE memory_flushes SET {token_assignments()} WHERE id = ?",
            (*[int(tokens.get(k) or 0) for k in TOKENS], flush_id),
        )

    def record(self, flush_id: int, entries: list[dict]) -> None:
        """What the session did, in the order given; written once, never changed."""
        if not entries:
            return
        with self.db.transaction() as conn:
            for e in entries:
                conn.execute(
                    "INSERT INTO memory_flush_entries (flush_id, what, knowledge_base, file, ai_user_id, child_task_id, sentence)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (flush_id, *[e.get(k) for k in ENTRY_FIELDS]),
                )

    def end(self, flush_id: int, outcome: str, error: str | None = None) -> None:
        self.db.run(
            "UPDATE memory_flushes SET ended_at = ?, outcome = ?, error = ? WHERE id = ?",
            (now_ms(), outcome, error, flush_id),
        )
        self.hub.events.publish("memory_flushes", flush_id)

    def close_interrupted(self) -> int:
        """At app start: a row a restart left without an outcome is failed; it has no end time."""
        return self.db.run("UPDATE memory_flushes SET outcome = 'failed', error = ? WHERE outcome IS NULL", (RESTARTED,))

    def last_read(self, task_id: int) -> int:
        """The last chat line the task's newest completed flush read; 0 when none completed."""
        return self.db.value(
            "SELECT upto_event_id FROM memory_flushes WHERE task_id = ? AND outcome = 'completed' ORDER BY id DESC LIMIT 1",
            (task_id,),
        ) or 0

    # ================================================================ reading (Settings, the page)
    def _where(self, last_7_days: bool = False, changed: bool = False) -> tuple[str, tuple]:
        """The condition on `memory_flushes f` of the two filters, shared by the figures of Settings and by the page."""
        conditions: list[str] = []
        args: list[int] = []
        if last_7_days:
            conditions.append("f.started_at >= ?")
            args.append(now_ms() - WEEK_MS)
        if changed:
            conditions.append(CHANGED_SOMETHING)
        return " AND ".join(conditions) or "1", tuple(args)

    def _summary(self, where: str, args: tuple) -> dict:
        """Sessions, tokens and facts added of the sessions `where` selects."""
        row = self.db.one(
            f"SELECT COUNT(*) AS sessions, COALESCE(SUM({TOKEN_SUM}), 0) AS tokens, COALESCE(SUM({FACTS}), 0) AS facts_added"
            f" FROM memory_flushes f WHERE {where}",
            args,
        )
        return {k: int(row[k]) for k in ("sessions", "tokens", "facts_added")}

    def usage(self) -> dict:
        """The flush's use for the last 7 days up to now and for all time (AC30); also when the switch is off."""
        return {"last_7_days": self._summary(*self._where(last_7_days=True)), "all_time": self._summary(*self._where())}

    def sessions(self, page: int = 1, last_7_days: bool = False, changed: bool = False) -> dict:
        """One page of the flush sessions under the two filters, newest first, and the sums over all of them (AC31, AC32)."""
        if page < 1:
            raise HubError("the page number starts at 1", 422)
        where, args = self._where(last_7_days, changed)
        rows = self.db.all(
            f"SELECT f.id, f.task_id, f.model, f.started_at, f.ended_at, f.outcome, f.error, {TOKEN_SUM} AS tokens,"
            " t.ticket_id, k.title AS ticket_title"
            " FROM memory_flushes f JOIN tasks t ON t.id = f.task_id LEFT JOIN tickets k ON k.id = t.ticket_id"
            f" WHERE {where} ORDER BY f.id DESC LIMIT ? OFFSET ?",
            (*args, PAGE_SIZE, (page - 1) * PAGE_SIZE),
        )
        entries = self._entries_of([r["id"] for r in rows])
        return {
            "sessions": [self._view(r, entries.get(r["id"], [])) for r in rows],
            "page": page,
            "page_size": PAGE_SIZE,
            "summary": self._summary(where, args),
        }

    def _entries_of(self, flush_ids: list[int]) -> dict[int, list[dict]]:
        """The entries of those sessions, by session, in the order they were written."""
        if not flush_ids:
            return {}
        rows = self.db.all(
            f"SELECT flush_id, {', '.join(ENTRY_FIELDS)} FROM memory_flush_entries"
            f" WHERE flush_id IN ({', '.join('?' * len(flush_ids))}) ORDER BY id",
            flush_ids,
        )
        out: dict[int, list[dict]] = {}
        for r in rows:
            out.setdefault(r.pop("flush_id"), []).append(r)
        return out

    def _view(self, row: dict, entries: list[dict]) -> dict:
        ticket = {"id": row["ticket_id"], "key": ticket_key(row["ticket_id"]), "title": row["ticket_title"]} if row["ticket_id"] else None
        return {
            "id": row["id"],
            "started_at": row["started_at"],
            "duration_ms": max(0, row["ended_at"] - row["started_at"]) if row["ended_at"] is not None else None,
            "outcome": row["outcome"] or "running",
            "error": row["error"],
            "model": row["model"],
            "tokens": row["tokens"],
            # read now: a title changed after the session shows as it is
            "task": self.hub.tasks.ref(row["task_id"]),
            "ticket": ticket,
            "entries": entries,
        }
