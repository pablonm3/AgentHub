"""The knowledge base of each AI user: the md files of `private/knowledge/<AI user id>/`.

Pablo lists, reads, creates, changes and deletes them in Settings; the AI user's own sessions may add
files there directly. The files are the only store: every request reads the disk, and a folder that
does not exist is an empty knowledge base. Every change made here is committed and pushed with the
private folder's sync; a failed push is returned as a `warning`, never as an error.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .errors import HubError

if TYPE_CHECKING:
    from .hub import Hub

MAX_NAME = 100


def knowledge_dir(private_dir: Path, user_id: str) -> Path:
    return private_dir / "knowledge" / user_id


def name_problem(name: str) -> str | None:
    """The rule a knowledge-base file name breaks; None for a valid name (one path component ending in .md)."""
    if "/" in name or "\\" in name:
        return "a knowledge-base file is named without a folder part"
    if not name.endswith(".md"):
        return "a knowledge-base file name ends in .md"
    if name.startswith("."):
        return "a knowledge-base file name does not start with a dot"
    if len(name) > MAX_NAME:
        return f"a knowledge-base file name has at most {MAX_NAME} characters"
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        return "a knowledge-base file name has no control characters"
    return None


def is_knowledge_file(path: Path) -> bool:
    """A regular file, never a symlink, whose name is valid; anything else in the folder is ignored."""
    return name_problem(path.name) is None and path.is_file() and not path.is_symlink()


def knowledge_files(private_dir: Path, user_id: str) -> list[Path]:
    """The files of one knowledge base, by name without regard to case; [] when its folder does not exist."""
    folder = knowledge_dir(private_dir, user_id)
    if not folder.is_dir():
        return []
    return sorted((p for p in folder.iterdir() if is_knowledge_file(p)), key=lambda p: (p.name.lower(), p.name))


def read_text(path: Path) -> str:
    """The file exactly as stored (line endings included); bytes that are not UTF-8 are replaced."""
    return path.read_bytes().decode("utf-8", errors="replace")


class Knowledge:
    def __init__(self, hub: "Hub"):
        self.hub = hub

    @property
    def private_dir(self) -> Path:
        return self.hub.config.private_dir

    def all(self) -> dict[str, list[str]]:
        """The file names of every AI user's knowledge base, keyed by user id."""
        return {
            u["id"]: [p.name for p in knowledge_files(self.private_dir, u["id"])]
            for u in self.hub.db.users() if u["kind"] == "ai"
        }

    def read(self, user_id: str, name: str) -> dict:
        user, path = self._checked(user_id, name)
        self._require_file(user, path, name)
        return {"user_id": user["id"], "name": name, "content": read_text(path)}

    def create(self, user_id: str, name: str, content: object) -> dict:
        user, path = self._checked(user_id, name)
        text = _text(content)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # mode "x": an existing name (a symlink included) is refused in the same step as the write
            with open(path, "x", encoding="utf-8", newline="") as f:
                f.write(text)
        except FileExistsError:
            raise HubError(f"{user['name']} already has a file named {name}; open it to change it", 409)
        return {"user_id": user["id"], "name": name, "content": text, **self._pushed(user, f"add {name}")}

    def save(self, user_id: str, name: str, content: object) -> dict:
        user, path = self._checked(user_id, name)
        self._require_file(user, path, name)
        text = _text(content)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return {"user_id": user["id"], "name": name, "content": text, **self._pushed(user, f"change {name}")}

    def delete(self, user_id: str, name: str) -> dict:
        user, path = self._checked(user_id, name)
        self._require_file(user, path, name)
        path.unlink()
        return {"user_id": user["id"], "name": name, "deleted": True, **self._pushed(user, f"delete {name}")}

    def _checked(self, user_id: str, name: str) -> tuple[dict, Path]:
        """The AI user and the file's path; raises before anything is written."""
        user = self.hub.db.user(user_id)
        if user is None:
            raise HubError("no such user", 404)
        if user["kind"] != "ai":
            raise HubError("only an AI user has a knowledge base", 422)
        problem = name_problem(name)
        if problem:
            raise HubError(f"{_shown(name)} cannot be used: {problem}", 422)
        return user, knowledge_dir(self.private_dir, user["id"]) / name

    @staticmethod
    def _require_file(user: dict, path: Path, name: str) -> None:
        if not is_knowledge_file(path):
            raise HubError(f"{user['name']} has no file named {name}", 404)

    def _pushed(self, user: dict, action: str) -> dict:
        """Commit and push the change; the commit message names the file, never its content."""
        sync = self.hub.private.sync(f"knowledge base of {user['name']}: {action} (Settings)")
        self.hub.events.publish("knowledge")
        if sync.error:
            return {"warning": f"The change is saved in the private folder, but was not pushed: {sync.error}"}
        return {}


def _text(content: object) -> str:
    if not isinstance(content, str):
        raise HubError("send the file's content as text", 422)
    return content


def _shown(name: str) -> str:
    return f'"{name}"' if name else "an empty name"
