"""The knowledge base of each AI user: the md files of `private/knowledge/<AI user id>/`.

Pablo lists, reads, creates, changes and deletes them in Settings; the AI user's own sessions may add
files there directly. The files are the only store: every request reads the disk, and a folder that
does not exist is an empty knowledge base. Every change made here is committed and pushed with the
private folder's sync; a failed push is returned as a `warning`, never as an error.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from .errors import HubError

if TYPE_CHECKING:
    from .hub import Hub

MAX_NAME = 100
MAX_NAME_BYTES = 255  # what Linux file systems allow for one path component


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
    try:
        encoded = name.encode("utf-8")
    except UnicodeEncodeError:
        return "a knowledge-base file name is valid UTF-8 text"
    if len(encoded) > MAX_NAME_BYTES:
        return f"a knowledge-base file name has at most {MAX_NAME_BYTES} bytes"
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
        with _refused_on_os_error(user, name, "read"):
            self._require_file(user, path, name)
            content = read_text(path)
        return {"user_id": user["id"], "name": name, "content": content}

    def create(self, user_id: str, name: str, content: object) -> dict:
        user, path = self._checked(user_id, name)
        text = _text(content)
        with _refused_on_os_error(user, name, "written"):
            _refuse_if_taken(user, path, name)
            # a regular file where a folder should be fails here, with the file system's reason
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                # mode "x": a file that appeared since the check above is refused in the same step as the write
                with open(path, "x", encoding="utf-8", newline="") as f:
                    f.write(text)
            except FileExistsError:
                raise _already_exists(user, name)
        return {"user_id": user["id"], "name": name, "content": text, **self._pushed(user, f"add {name}")}

    def save(self, user_id: str, name: str, content: object) -> dict:
        user, path = self._checked(user_id, name)
        text = _text(content)
        with _refused_on_os_error(user, name, "written"):
            self._require_file(user, path, name)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
        return {"user_id": user["id"], "name": name, "content": text, **self._pushed(user, f"change {name}")}

    def delete(self, user_id: str, name: str) -> dict:
        user, path = self._checked(user_id, name)
        with _refused_on_os_error(user, name, "deleted"):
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


def _already_exists(user: dict, name: str) -> HubError:
    return HubError(f"{user['name']} already has a file named {name}; open it to change it", 409)


def _refuse_if_taken(user: dict, path: Path, name: str) -> None:
    """Raises when a knowledge-base file, or anything else, already sits at the path of a file to create."""
    if not (path.is_symlink() or path.exists()):
        return
    if is_knowledge_file(path):
        raise _already_exists(user, name)
    raise HubError(
        f"{_shown(name)} cannot be created: something that is not a knowledge-base file is in the way"
        f" in the folder of {user['name']}",
        409,
    )


def _text(content: object) -> str:
    if not isinstance(content, str):
        raise HubError("send the file's content as text", 422)
    return content


@contextmanager
def _refused_on_os_error(user: dict, name: str, done: str) -> Iterator[None]:
    """Turns a failure of the file system into a refusal that names the file, the AI user and the reason."""
    try:
        yield
    except OSError as err:
        raise HubError(
            f"{_shown(name)} could not be {done} in the knowledge base of {user['name']}: {err.strerror or err}", 409
        ) from err


def _shown(name: str) -> str:
    """The name as a message quotes it; a character UTF-8 cannot encode is shown as its escape, so the answer encodes."""
    if not name:
        return "an empty name"
    return '"' + name.encode("utf-8", "backslashreplace").decode("utf-8") + '"'
