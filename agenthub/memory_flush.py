"""The memory flush: after a turn leaves a task `done`, one short session reads what Pablo said since the
task's last flush and saves the lasting facts as `learned_*.md` files of the task's own knowledge base or
of the shared one.

The session has no tools. It answers with structured output (`flush_schema`): the files to save or
remove and the facts that concern another AI user's role. AgentHub checks that answer in code
(`checked_answer`) and writes the files itself, so a flush can only create, replace or delete
`learned_` files in those two knowledge bases. A fact about another role is never saved: the task
shows "Handed to …" when a task this task created takes it up, "Not saved, …" otherwise.

One worker thread runs the flushes of the whole app one after the other; nothing waits for it. The
record of every session (its row, what it did) is kept by `memory_flush_log.FlushLog`.
"""

from __future__ import annotations

import logging
import queue
import re
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from .config import DEFAULT_MEMORY_FLUSH_MODEL
from .knowledge import SHARED, is_knowledge_file, knowledge_dir, knowledge_files, name_problem, read_text
from .knowledge_notes import announce, handed_line, not_saved_line, one_sentence, removed_line, saved_line
from .sessions import PROMPTS
from .tasks import terminate, ticket_key

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger("agenthub.memory_flush")

MAX_ENTRIES = 5          # changes, and facts about other roles, in one answer
MAX_CONTENT = 4000       # characters of one saved file
FILE_CHARS = 8000        # a knowledge file longer than this is cut in the prompt only
REQUEST_CHARS = 2000     # one request to a child task, in the prompt
REPLY_CHARS = 4000       # an AI user's reply longer than this keeps its first and last halves
FIRST_LINE_CHARS = 12000  # the first line of a task started by an assignment or a mention

LEARNED_NAME = re.compile(r"learned_[a-z0-9][a-z0-9_-]*\.md")
STAMP_LINE = re.compile(r"^_Learned on \d{4}-\d{2}-\d{2} from task \d+\._[ \t]*$", re.MULTILINE)
CHANGE_FIELDS = ("action", "knowledge_base", "file", "content", "sentence", "contradicts")

# a value the chat gives as a secret: after one of these words, in the same sentence
SECRET_WORDS = re.compile(
    r"\b(?:password|passphrase|token|secret|credential|api[ _-]?key|access[ _-]?key|private[ _-]?key)s?\b", re.IGNORECASE
)
QUOTED_VALUE = re.compile(r"`([^`\n]{4,})`|\"([^\"\n]{4,})\"|(?<!\w)'([^'\n]{4,})'(?!\w)")
STATED_VALUE = re.compile(r"(?:\bis\b|:|=)\s*([^\s`'\"]{8,})", re.IGNORECASE)
SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+|\n+")

PABLO = "Pablo"
PABLO_COMMENT = "Pablo, ticket comment"
HANDED_TO_AI_USER = "AgentHub, handing Pablo's ticket or comment to the AI user"
TICKET_OF_AI_USER = "AgentHub, showing the ticket as context: written by the AI user {name}, not by Pablo"
# extended with " AND …" by the queries that pick which of Pablo's comments the first flush counts
PABLOS_COMMENTS_SELECT = ("SELECT c.body FROM comments c JOIN users u ON u.id = c.author_id"
                          " WHERE u.kind = 'human' AND c.kind = 'comment'")
DROPPED_NOTE = "Memory flush: a fact was not saved, because it held a value the chat gives as a password, token or key."


# ================================================================ the answer and its check (pure)
@dataclass
class Change:
    action: str  # save | remove
    base: str
    file: str
    content: str
    sentence: str
    contradicts: str | None = None  # `<knowledge base>/<file>` of a file the flush may not change


@dataclass
class OtherRole:
    ai_user_id: str
    task_id: int | None  # the task this task created that takes the fact up; None when there is none
    sentence: str


@dataclass
class Checked:
    changes: list[Change] = field(default_factory=list)
    other_roles: list[OtherRole] = field(default_factory=list)
    dropped: int = 0  # entries left out because they held a secret value


class FlushRefused(Exception):
    """The answer as a whole cannot be used. The reason names a rule and a position, never a value of the answer:
    it is shown on the task and listed on the page."""


def flush_schema(own: str, others: list[str]) -> dict:
    """The JSON schema of the flush session's answer: every field required, no other field."""
    change = {
        "type": "object",
        "additionalProperties": False,
        "required": list(CHANGE_FIELDS),
        "properties": {
            "action": {"enum": ["save", "remove"]},
            "knowledge_base": {"enum": [own, SHARED]},
            "file": {"type": "string"},
            "content": {"type": "string"},
            "sentence": {"type": "string"},
            "contradicts": {"type": "string"},
        },
    }
    other_role = {
        "type": "object",
        "additionalProperties": False,
        "required": ["ai_user", "task_id", "sentence"],
        "properties": {
            "ai_user": {"enum": list(others)},
            "task_id": {"type": "integer"},
            "sentence": {"type": "string"},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["changes", "other_roles"],
        "properties": {
            "changes": {"type": "array", "maxItems": MAX_ENTRIES, "items": change},
            "other_roles": {"type": "array", "maxItems": MAX_ENTRIES, "items": other_role},
        },
    }


def secret_values(texts: list[str]) -> set[str]:
    """The values these texts give as a password, token, key or secret: after such a word in the same sentence,
    inside backticks or quotes (4 characters or more), or after "is", ":" or "=" as a run of 8 or more
    characters holding a digit or a symbol."""
    found: set[str] = set()
    for text in texts:
        for sentence in SENTENCE_BREAK.split(text):
            word = SECRET_WORDS.search(sentence)
            if not word:
                continue
            rest = sentence[word.end():]
            for m in QUOTED_VALUE.finditer(rest):
                value = next(g for g in m.groups() if g is not None).strip()
                if len(value) >= 4:
                    found.add(value)
            for m in STATED_VALUE.finditer(rest):
                value = m.group(1).rstrip(".,;:!?)]}")
                if len(value) >= 8 and re.search(r"[^A-Za-z]", value):
                    found.add(value)
    return found


def unstamped(text: str) -> str:
    """The text without its stamp line and without blank edges."""
    return STAMP_LINE.sub("", text).strip()


def stamped(content: str, date: str, task_id: int) -> str:
    """The file AgentHub writes: the fact, a blank line, the date and the task it came from."""
    return f"{unstamped(content)}\n\n_Learned on {date} from task {task_id}._\n"


def _contradicted(value: str, own: str, private_dir: Path) -> str | None:
    """`<knowledge base>/<file>` when the value names an existing file of the two knowledge bases; else None."""
    base, _, name = value.strip().strip("`").partition("/")
    if base in (own, SHARED) and name and not name_problem(name) and is_knowledge_file(knowledge_dir(private_dir, base) / name):
        return f"{base}/{name}"
    return None


DROPPED: Literal["dropped"] = "dropped"  # an entry left out because it holds a secret; the answer is not refused


def _is_text(value: object) -> bool:
    return isinstance(value, str)


def checked_answer(
    output: Any, own: str, others: list[str], children: list[dict], private_dir: Path, secrets: set[str]
) -> Checked:
    """What of the answer AgentHub may apply. Raises FlushRefused when the answer as a whole cannot be used."""
    if not isinstance(output, dict) or not isinstance(output.get("changes"), list) or not isinstance(output.get("other_roles"), list):
        raise FlushRefused("the result is not an object with the lists `changes` and `other_roles`")
    changes, roles = output["changes"], output["other_roles"]
    if len(changes) > MAX_ENTRIES:
        raise FlushRefused(f"it lists more than {MAX_ENTRIES} changes")
    if len(roles) > MAX_ENTRIES:
        raise FlushRefused(f"it lists more than {MAX_ENTRIES} facts about other roles")

    def holds_secret(*texts: str) -> bool:
        return any(secret in text for secret in secrets for text in texts)

    out = Checked()
    seen: set[tuple[str, str]] = set()
    for i, c in enumerate(changes, 1):
        change = _checked_change(f"change {i}", c, own, private_dir, seen, holds_secret)
        if change == DROPPED:
            out.dropped += 1
        elif change is not None:
            out.changes.append(change)
    for i, r in enumerate(roles, 1):
        role = _checked_role(f"fact {i} about another role", r, own, others, children, holds_secret)
        if role == DROPPED:
            out.dropped += 1
        else:
            out.other_roles.append(role)
    return out


def _checked_change(
    where: str, c: Any, own: str, private_dir: Path, seen: set[tuple[str, str]], holds_secret: Callable[..., bool]
) -> Change | None | Literal["dropped"]:
    """Raises FlushRefused for a broken change; DROPPED when it holds a secret; None when there is nothing to do."""
    if not isinstance(c, dict) or not all(_is_text(c.get(k)) for k in ("action", "knowledge_base", "file", "sentence")) \
            or not all(_is_text(c.get(k, "")) for k in ("content", "contradicts")):
        raise FlushRefused(f"{where} is not an object with the fields {', '.join(CHANGE_FIELDS)}")
    action, base, name, sentence = c["action"], c["knowledge_base"], c["file"], c["sentence"]
    content = c.get("content", "")
    if action not in ("save", "remove"):
        raise FlushRefused(f"{where} is neither a save nor a remove")
    if base not in (own, SHARED):
        raise FlushRefused(f"{where} names a knowledge base other than `{own}` and `{SHARED}`")
    if name_problem(name) or not LEARNED_NAME.fullmatch(name):
        raise FlushRefused(f"{where} names a file that is not a `learned_` file")
    if (base, name) in seen:
        raise FlushRefused(f"{where} names the same file as an earlier change")
    seen.add((base, name))
    if not sentence.strip():
        raise FlushRefused(f"{where} has no sentence")
    if action == "save" and not content.strip():
        raise FlushRefused(f"{where} saves an empty file")
    if action == "save" and len(content) > MAX_CONTENT:
        raise FlushRefused(f"{where} is longer than {MAX_CONTENT:,} characters")
    path = knowledge_dir(private_dir, base) / name
    if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise FlushRefused(f"{where} names a path where something that is not a regular file is")
    if holds_secret(content, sentence, name):
        return DROPPED
    if action == "remove" and not is_knowledge_file(path):
        return None
    if action == "save" and is_knowledge_file(path) and unstamped(content) == unstamped(read_text(path)):
        return None  # the file already says it (AC18)
    return Change(action, base, name, content, sentence, _contradicted(c.get("contradicts", ""), own, private_dir))


def _checked_role(
    where: str, r: Any, own: str, others: list[str], children: list[dict], holds_secret: Callable[..., bool]
) -> OtherRole | Literal["dropped"]:
    """Raises FlushRefused for a broken fact about another role; DROPPED when it holds a secret."""
    if not isinstance(r, dict) or not _is_text(r.get("ai_user")) or not _is_text(r.get("sentence")):
        raise FlushRefused(f"{where} is not an object with the fields ai_user, task_id, sentence")
    if r["ai_user"] == own:
        raise FlushRefused(f"{where} names this task's own AI user")
    if r["ai_user"] not in others:
        raise FlushRefused(f"{where} names no known AI user")
    if not r["sentence"].strip():
        raise FlushRefused(f"{where} has no sentence")
    if holds_secret(r["sentence"]):
        return DROPPED
    task_id = r.get("task_id")
    takes_it = isinstance(task_id, int) and not isinstance(task_id, bool) and any(
        ch["task_id"] == task_id and ch["ai_user_id"] == r["ai_user"] for ch in children
    )
    return OtherRole(r["ai_user"], task_id if takes_it else None, r["sentence"])


# ================================================================ the input (pure)
@dataclass
class Line:
    who: str
    text: str
    pablo: bool  # a line of Pablo: a flush runs only when the lines hold one


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[… cut]"


def _middle_cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n[… cut …]\n" + text[-half:]


def flush_prompt(task: dict, ai_user: dict, today: str, files: list[tuple[str, str, str]], children: list[dict],
                 lines: list[Line], others: list[dict]) -> str:
    """The flush session's input: the task, the two knowledge bases, the tasks it created, the chat since the last flush."""
    parts = [f"Task {task['id']} of {ai_user['name']} (knowledge base `{ai_user['id']}`), {today}."]
    if others:
        parts.append("The other AI users: " + ", ".join(f"{u['name']} (`{u['id']}`)" for u in others) + ".")
    parts.append("# Knowledge files")
    for base, name, text in files:
        mark = "yours" if LEARNED_NAME.fullmatch(name) else "not yours: never change it"
        parts.append(f"## {base}/{name} ({mark})\n\n{_cut(text.strip(), FILE_CHARS)}")
    if not files:
        parts.append("none")
    parts.append("# Tasks this task created")
    for child in children:
        requests = "\n\n---\n\n".join(_cut(r, REQUEST_CHARS) for r in child["requests"]) or "(no request text)"
        parts.append(f"## Task {child['task_id']}, for {child['ai_user_name']} (`{child['ai_user_id']}`)\n\n{requests}")
    if not children:
        parts.append("none")
    parts.append("# The chat since the last flush")
    parts.extend(f"[{line.who}]\n{line.text.strip()}" for line in lines)
    return "\n\n".join(parts) + "\n"


# ================================================================ the worker
@dataclass
class Written:
    change: Change
    what: str  # created | changed | removed


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


class MemoryFlush:
    def __init__(self, hub: "Hub"):
        self.hub = hub
        self.db = hub.db
        self._queue: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._stopping = False

    def request(self, task_id: int) -> None:
        """Queue a flush of the task's chat up to its newest line. Called with the task lock held, right after the
        status became done; never blocks, never raises."""
        try:
            if self.db.setting("memory_flush") != "on":
                return
            upto = self.db.value("SELECT MAX(id) FROM task_events WHERE task_id = ?", (task_id,)) or 0
            with self._lock:
                if self._stopping:
                    return
                self._pending += 1
                if self._thread is None:
                    self._thread = threading.Thread(target=self._work, name="memory-flush", daemon=True)
                    self._thread.start()
            self._queue.put((task_id, upto))
        except Exception:
            log.exception("could not queue the memory flush of task %s", task_id)

    def idle(self) -> bool:
        """Nothing queued and nothing running."""
        with self._lock:
            return self._pending == 0

    def shutdown(self) -> None:
        """Stop the worker and end a running session; that session writes no line, and its row is closed at the next start."""
        with self._lock:
            self._stopping = True
            proc, thread = self._proc, self._thread
        if proc is not None:
            terminate(proc)
        self._queue.put(None)
        if thread is not None:
            thread.join(timeout=10)
        with self._lock:
            self._pending = 0

    def _work(self) -> None:
        while True:
            item = self._queue.get()
            if item is None or self._stopping:
                return
            try:
                self._flush(*item)
            except Exception:
                log.exception("memory flush of task %s failed", item[0])
            finally:
                with self._lock:
                    self._pending -= 1

    def _on_process(self, proc: subprocess.Popen) -> None:
        with self._lock:
            self._proc = proc
            stopping = self._stopping
        if stopping:
            terminate(proc)

    def _on_event(self, ev: dict) -> None:
        if ev.get("type") == "rate_limit_event":
            self.hub.usage.record_event(ev)  # the account's limits, as a turn reports them

    # ------------------------------------------------------------ one flush
    def _flush(self, task_id: int, upto: int) -> None:
        record = self.hub.flush_log
        task = self.hub.tasks.get(task_id)
        if task is None:
            return
        ai = self.db.user(task["ai_user_id"])
        lines = self._lines(task, ai, record.last_read(task_id), upto)
        if not any(line.pablo for line in lines):
            return  # no session, no row, no tokens (AC6)
        model = self.db.setting("memory_flush_model") or DEFAULT_MEMORY_FLUSH_MODEL  # the row keeps it (AC31)
        flush_id = record.start(task_id, upto, model)
        try:
            self._run(flush_id, task, ai, model, lines)
        except Exception as e:
            log.exception("memory flush %s of task %s failed", flush_id, task_id)
            if not self._stopping:
                self._failed(flush_id, task, f"internal error: {e}")

    def _run(self, flush_id: int, task: dict, ai: dict, model: str, lines: list[Line]) -> None:
        record = self.hub.flush_log
        private_dir = self.hub.config.private_dir
        others = self.db.other_ai_users(ai["id"])
        other_ids = [u["id"] for u in others]
        children = self.hub.children.requests_of(task["id"])  # AC13
        # AC11: the own knowledge base and the shared one, no other
        files = [(base, p.name, read_text(p)) for base in (ai["id"], SHARED) for p in knowledge_files(private_dir, base)]
        today = _today()
        outcome = self.hub.sessions.run_flush(
            task, ai, ticket_key(task["ticket_id"]), flush_id, model,
            system_prompt=(PROMPTS / "memory_flush.md").read_text().strip(),
            prompt=flush_prompt(task, ai, today, files, children, lines, others),
            schema=flush_schema(ai["id"], other_ids),
            on_event=self._on_event,
            on_process=self._on_process,
        )
        with self._lock:
            self._proc = None
        record.set_tokens(flush_id, outcome.tokens)  # whatever the result
        if self._stopping:
            return  # ended at shutdown: no line; the next start closes the row
        if not outcome.ok:
            self._failed(flush_id, task, outcome.error or "the session failed")
            return
        try:
            checked = checked_answer(
                outcome.structured, ai["id"], other_ids, children, private_dir, secret_values([line.text for line in lines])
            )
        except FlushRefused as refused:
            self._failed(flush_id, task, f"its result was refused: {refused}")
            return
        self._publish(flush_id, task, checked, today)

    def _publish(self, flush_id: int, task: dict, checked: Checked, today: str) -> None:
        """Apply the checked answer, then record the entries, push, announce the lines, note dropped entries, end.
        The entries are recorded before the push so a failed push still lists them; the lines stay on the task even
        when the push fails, and the next flush reads this chat again (spec Q3)."""
        written = self._apply(checked.changes, task["id"], today)
        names = {u["id"]: u["name"] for u in self.db.users()}
        self.hub.flush_log.record(flush_id, _entries(written, checked.other_roles))
        push_error = None
        if written:
            files_named = ", ".join(f"{w.change.base}/{w.change.file}" for w in written)
            push_error = self.hub.private.sync(f"memory flush of task {task['id']}: {files_named}").error
            self.hub.events.publish("knowledge")
        announce(self.hub, task, [_file_line(w) for w in written], comment=True)  # AC21, AC23
        announce(self.hub, task, [_role_line(r, names) for r in checked.other_roles], comment=False)  # AC12, AC24
        if checked.dropped:
            self.hub.tasks.add_event(task["id"], "error", DROPPED_NOTE)
        if push_error:
            self._failed(flush_id, task, f"the files are saved in the private folder, but were not pushed: {push_error}")
            return
        self.hub.flush_log.end(flush_id, "completed")
        self.hub.events.publish("tasks", task["id"])

    def _failed(self, flush_id: int, task: dict, reason: str) -> None:
        """The row and one line on the task say why, word for word; no comment (AC27)."""
        self.hub.flush_log.end(flush_id, "failed", reason)
        self.hub.tasks.add_event(task["id"], "error", f"Memory flush failed: {reason}")
        self.hub.events.publish("tasks", task["id"])

    def _lines(self, task: dict, ai: dict, after: int, upto: int) -> list[Line]:
        """Pablo's lines and the AI user's replies after the last completed flush, and, first, the lines
        `_first_lines` makes of the first message of a task an assignment or a mention started (AC7, AC8)."""
        rows = self.db.all(
            "SELECT id, kind, text, comment_id FROM task_events WHERE task_id = ? AND id > ? AND id <= ?"
            " AND turn_id IS NOT NULL AND kind IN ('user', 'reply') ORDER BY id",
            (task["id"], after, upto),
        )
        lines = [
            Line(PABLO_COMMENT if r["comment_id"] else PABLO, r["text"], pablo=True) if r["kind"] == "user"
            else Line(ai["name"], _middle_cut(r["text"], REPLY_CHARS), pablo=False)
            for r in rows
        ]
        if task["origin"] in ("assignment", "mention"):
            first = self.db.one("SELECT id, kind, text FROM task_events WHERE task_id = ? ORDER BY id LIMIT 1", (task["id"],))
            if first and first["kind"] == "notice" and after < first["id"] <= upto:
                lines[:0] = self._first_lines(task, first["text"])
        return lines

    def _first_lines(self, task: dict, first_message: str) -> list[Line]:
        """The first message of a task that an assignment or a mention started. On a ticket Pablo created it is one
        line of Pablo. On a ticket an AI user created, the ticket is context under that AI user's name, and only
        what Pablo himself wrote in that message is his. The parts are read from the records, not cut out of the
        stored text: a description holding a heading of the message's template would break the cut."""
        ticket = self.db.one("SELECT id, title, description, created_by_id FROM tickets WHERE id = ?", (task["ticket_id"],))
        creator = self.db.user(ticket["created_by_id"])
        if creator["kind"] == "human":
            return [Line(HANDED_TO_AI_USER, _cut(first_message, FIRST_LINE_CHARS), pablo=True)]
        shown = f"{ticket_key(ticket['id'])} — {ticket['title']}\n\n{ticket['description'] or '(no description)'}"
        ticket_line = Line(TICKET_OF_AI_USER.format(name=creator["name"]), _cut(shown, FIRST_LINE_CHARS), pablo=False)
        pablos = self._mention_comment(task) if task["origin"] == "mention" else self._comments_before_assignment(task)
        return [ticket_line, *(Line(PABLO_COMMENT, body, pablo=True) for body in pablos)]

    def _mention_comment(self, task: dict) -> list[str]:
        """Pablo's comment that mentioned the AI user and so started the task."""
        rows = self.db.all(f"{PABLOS_COMMENTS_SELECT} AND c.id = ?", (task["origin_comment_id"],))
        return [r["body"] for r in rows]

    def _comments_before_assignment(self, task: dict) -> list[str]:
        """Pablo's comments on the ticket up to the assignment (the ones the first message lists under
        "Comments so far")."""
        # Pablo's comments up to the assignment, minus any already delivered to this task as its own line;
        # created_at counts whole seconds, so a comment delivered in the second of the assignment passes the
        # date bound and only the delivered-comment condition leaves it out
        rows = self.db.all(
            f"{PABLOS_COMMENTS_SELECT} AND c.ticket_id = ? AND c.created_at <= ?"
            " AND c.id NOT IN (SELECT comment_id FROM task_events WHERE task_id = ? AND comment_id IS NOT NULL)"
            " ORDER BY c.id",
            (task["ticket_id"], task["created_at"], task["id"]),
        )
        return [r["body"] for r in rows]

    def _apply(self, changes: list[Change], task_id: int, today: str) -> list[Written]:
        """Write the checked changes through Knowledge; only those that changed a file come back."""
        written = []
        for c in changes:
            if c.action == "save":
                what = self.hub.knowledge.put(c.base, c.file, stamped(c.content, today, task_id))
            else:
                what = "removed" if self.hub.knowledge.remove(c.base, c.file) else None
            if what:
                written.append(Written(c, what))
        return written


def _file_line(w: Written) -> str:
    c = w.change
    if w.what == "removed":
        return removed_line(c.base, c.file, c.sentence)
    return saved_line(c.base, c.file, c.sentence, c.contradicts)


def _role_line(r: OtherRole, names: dict[str, str]) -> str:
    name = names.get(r.ai_user_id, r.ai_user_id)
    return handed_line(name, r.task_id, r.sentence) if r.task_id else not_saved_line(name, r.sentence)


def _entries(written: list[Written], other_roles: list[OtherRole]) -> list[dict]:
    """What the session did, in the order of its lines on the task; the sentence as the line shows it."""
    entries = [
        {"what": w.what, "knowledge_base": w.change.base, "file": w.change.file, "sentence": one_sentence(w.change.sentence)}
        for w in written
    ]
    entries += [
        {"what": "handed" if r.task_id else "not_saved", "ai_user_id": r.ai_user_id, "child_task_id": r.task_id,
         "sentence": one_sentence(r.sentence)}
        for r in other_roles
    ]
    return entries
