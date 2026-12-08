"""The lines AgentHub writes about a knowledge base change: on the task (chat kind `knowledge`) and, as one
comment by AgentHub, on the task's ticket. Each text is written by one function here and by nothing else;
the UI reads the same five shapes back (`web/src/lib/knowledgeLine.ts`), and `EntryText` of
`web/src/MemoryFlushesPage.tsx` words the handed and not-saved lines a third time: change all three together.

A line is stored as delivered outside any turn, so no turn sends it to an AI user, and the comment is
inserted directly, so it is handed to no task and starts no turn.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .knowledge import FileChange

if TYPE_CHECKING:
    from .hub import Hub

MAX_SENTENCE = 300


def one_sentence(text: str) -> str:
    """The sentence on one line, at most MAX_SENTENCE characters."""
    flat = " ".join(str(text).split())
    return flat if len(flat) <= MAX_SENTENCE else flat[: MAX_SENTENCE - 1] + "…"


def saved_line(base: str, name: str, sentence: str, contradicts: str | None = None) -> str:
    line = f"Saved to knowledge base: {base}/{name}: {one_sentence(sentence)}"
    if contradicts:
        line += f" It contradicts `{contradicts}`, which the flush does not change."
    return line


def removed_line(base: str, name: str, sentence: str) -> str:
    return f"Removed from knowledge base: {base}/{name}: {one_sentence(sentence)}"


def handed_line(ai_user_name: str, task_id: int, sentence: str) -> str:
    return f"Handed to {ai_user_name} (task {task_id}): {one_sentence(sentence)}"


def not_saved_line(ai_user_name: str, sentence: str) -> str:
    return f"Not saved, concerns {ai_user_name}, and no task was created for it: {one_sentence(sentence)}"


def updated_line(ai_user_name: str, change: FileChange) -> str:
    return f"Knowledge base updated by {ai_user_name}: {change.base}/{change.name} ({change.what})"


def announce(hub: "Hub", task: dict, lines: list[str], comment: bool) -> None:
    """One `knowledge` line per text on the task; with `comment` and a task of a ticket, one comment holding them all."""
    if not lines:
        return
    for line in lines:
        hub.tasks.add_event(task["id"], "knowledge", line)
    if comment and task["ticket_id"]:
        hub.tickets.post_knowledge_comment(task, "\n".join(lines))
