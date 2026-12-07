"""The knowledge bases: md files in `private/knowledge/<AI user id>/` and in the shared `private/knowledge/shared/`,
edited through the Settings routes and loaded into the instructions of each task of that AI user, the shared
one into every task (fake `claude`)."""

import queue
import subprocess
from urllib.parse import quote

import pytest

from agenthub.tests.conftest import wait_for

AI_USERS = ["data_scientist", "engineer", "devops"]
BASES = [*AI_USERS, "shared"]

# 93 characters, within the character limit, but 363 bytes in UTF-8: more than a file system holds
LONG_NAME = "😀" * 90 + ".md"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _remote_files(env):
    return _git(env.private_remote, "ls-tree", "-r", "--name-only", "main").splitlines()


def _remote_head(env):
    return _git(env.private_remote, "rev-parse", "main")


def _folder(env, user_id):
    return env.private / "knowledge" / user_id


def _write(env, user_id, name, text):
    path = _folder(env, user_id) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _instructions(env, handle):
    """The `--append-system-prompt` of every turn of that AI user, in launch order."""
    calls = [c for c in env.calls() if "--json-schema" in c["argv"] and c["env"].get("AGENTHUB_AI_USER") == handle]
    return [c["argv"][c["argv"].index("--append-system-prompt") + 1] for c in calls]


def _task(app, user_id, message="work"):
    task = app.post("/api/tasks", {"ai_user_id": user_id, "message": message, "model": "opus"})
    app.wait_task(task["id"])
    return task


# ---------------------------------------------------------------- Settings routes


def test_the_list_has_every_ai_user_and_only_its_knowledge_files(app, env):
    # Constraint: AC1 — one knowledge base per AI user and the shared one last, none for Pablo; a missing folder is
    #             an empty one.
    # Input: no knowledge/ folder; then DevOps's folder holds two md files, a .txt, a subfolder, a symlink, a dot file.
    # Expected output: four empty lists first, `shared` last; then DevOps lists only the two md files, sorted without
    #                  regard to case.
    assert app.get("/api/knowledge") == {"knowledge": {u: [] for u in BASES}}
    _write(env, "devops", "b_second.md", "b\n")
    _write(env, "devops", "A_first.md", "a\n")
    _write(env, "devops", "notes.txt", "not md\n")
    _write(env, "devops", ".hidden.md", "dot\n")
    _write(env, "devops", "sub/inner.md", "nested\n")
    (_folder(env, "devops") / "link.md").symlink_to(_folder(env, "devops") / "b_second.md")
    listed = app.get("/api/knowledge")["knowledge"]
    assert list(listed) == BASES
    assert listed["devops"] == ["A_first.md", "b_second.md"]
    assert listed["engineer"] == [] and listed["data_scientist"] == [] and listed["shared"] == []


def test_the_shared_knowledge_base_is_created_changed_and_deleted_like_an_ai_users(app, env):
    # Constraint: AC2 — a file of `shared` is created, changed and deleted through the routes of an AI user's knowledge
    #             base, under private/knowledge/shared/, and each change is committed and pushed.
    # Input: POST, GET, PATCH and DELETE on /api/knowledge/shared while no knowledge/ folder exists.
    # Expected output: the answers name `shared`; the file is listed, on the disk and on the remote after each step, gone
    #                  after the delete; the commit subjects name the knowledge base "Shared"; nothing left uncommitted.
    made = app.post("/api/knowledge/shared", {"name": "house.md", "content": "For everybody.\n"})
    assert made == {"user_id": "shared", "name": "house.md", "content": "For everybody.\n"}
    assert (_folder(env, "shared") / "house.md").read_text() == "For everybody.\n"
    assert app.get("/api/knowledge")["knowledge"]["shared"] == ["house.md"]
    assert app.get("/api/knowledge/shared/house.md")["content"] == "For everybody.\n"
    assert _git(env.private_remote, "log", "-1", "--format=%s", "main") == "knowledge base of Shared: add house.md (Settings)"
    app.patch("/api/knowledge/shared/house.md", {"content": "Changed.\n"})
    assert _git(env.private_remote, "show", "main:knowledge/shared/house.md") == "Changed."
    assert app.delete("/api/knowledge/shared/house.md") == {"user_id": "shared", "name": "house.md", "deleted": True}
    assert "knowledge/shared/house.md" not in _remote_files(env)
    assert app.get("/api/knowledge")["knowledge"]["shared"] == []
    assert _git(env.private, "status", "--porcelain") == ""


def test_a_refused_push_of_the_shared_knowledge_base_keeps_the_change(app, env):
    # Constraint: AC2 — a failed push of a `shared` file is answered as for an AI user's knowledge base.
    # Input: the remote refuses every update; a file of `shared` is created.
    # Expected output: 200 with a warning naming "not pushed"; the file on the disk and committed locally.
    hook = env.private_remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused by the test >&2\nexit 1\n")
    hook.chmod(0o755)
    made = app.post("/api/knowledge/shared", {"name": "notes.md", "content": "kept\n"})
    assert "not pushed" in made["warning"]
    assert (_folder(env, "shared") / "notes.md").read_text() == "kept\n"
    assert _git(env.private, "log", "-1", "--format=%s") == "knowledge base of Shared: add notes.md (Settings)"


def test_a_file_opens_with_its_content_as_it_is_on_the_disk(app, env):
    # Constraint: AC2 — a file opened in Settings shows its current content in the private folder.
    # Input: a file written straight to the disk, opened; then changed on the disk and opened again.
    # Expected output: each read returns the content on the disk at that moment, line endings included.
    path = _write(env, "devops", "notes.md", "first line\nsecond line\n")
    assert app.get("/api/knowledge/devops/notes.md") == {"user_id": "devops", "name": "notes.md", "content": "first line\nsecond line\n"}
    path.write_bytes(b"changed\r\non the disk\n")
    assert app.get("/api/knowledge/devops/notes.md")["content"] == "changed\r\non the disk\n"


def test_create_stores_the_file_commits_and_pushes_it(app, env):
    # Constraint: AC3, AC6 — create in a knowledge base that has no folder yet; the change is committed and pushed.
    # Input: POST a new file for the Engineer while private/knowledge/ does not exist.
    # Expected output: the file on the disk with that content, listed, on the remote; nothing left uncommitted;
    #                  the commit subject names the knowledge base and the file.
    assert not (env.private / "knowledge").exists()
    made = app.post("/api/knowledge/engineer", {"name": "notes.md", "content": "Keep the logs.\n"})
    assert made == {"user_id": "engineer", "name": "notes.md", "content": "Keep the logs.\n"}
    assert (_folder(env, "engineer") / "notes.md").read_text() == "Keep the logs.\n"
    assert app.get("/api/knowledge")["knowledge"]["engineer"] == ["notes.md"]
    assert "knowledge/engineer/notes.md" in _remote_files(env)
    assert _git(env.private, "status", "--porcelain") == ""
    assert _git(env.private_remote, "log", "-1", "--format=%s", "main") == "knowledge base of Engineer: add notes.md (Settings)"


def test_save_replaces_the_content_and_pushes_it(app, env):
    # Constraint: AC4, AC6 — a saved change is in the file, shown when reopened, and on the remote.
    # Input: create a file, then PATCH a new content (trailing spaces and blank lines included).
    # Expected output: the disk, a second GET and the remote all hold exactly the new content.
    app.post("/api/knowledge/devops", {"name": "notes.md", "content": "old\n"})
    new = "new  \n\n\nlast line"
    assert app.patch("/api/knowledge/devops/notes.md", {"content": new})["content"] == new
    assert (_folder(env, "devops") / "notes.md").read_text() == new
    assert app.get("/api/knowledge/devops/notes.md")["content"] == new
    assert _git(env.private_remote, "show", "main:knowledge/devops/notes.md") == new.strip()
    assert _git(env.private, "status", "--porcelain") == ""


def test_delete_removes_the_file_from_disk_list_and_remote(app, env):
    # Constraint: AC5, AC6 — a deleted file is gone everywhere; the change is pushed.
    # Input: create two files, delete one.
    # Expected output: the deleted one is absent from the disk, the list and the remote; the other stays.
    app.post("/api/knowledge/devops", {"name": "keep.md", "content": "keep\n"})
    app.post("/api/knowledge/devops", {"name": "drop.md", "content": "drop\n"})
    assert app.delete("/api/knowledge/devops/drop.md") == {"user_id": "devops", "name": "drop.md", "deleted": True}
    assert not (_folder(env, "devops") / "drop.md").exists()
    assert app.get("/api/knowledge")["knowledge"]["devops"] == ["keep.md"]
    remote = _remote_files(env)
    assert "knowledge/devops/drop.md" not in remote and "knowledge/devops/keep.md" in remote
    assert _git(env.private, "status", "--porcelain") == ""


def test_a_refused_push_keeps_the_change_and_says_why(app, env):
    # Constraint: AC7 — a failed push is reported as "saved but not pushed", with the reason; nothing is discarded.
    # Input: the remote refuses every update (pre-receive hook); a file is created.
    # Expected output: 200 with a warning naming "not pushed" and the hook's reason; the file on the disk and
    #                  committed locally; the remote unchanged.
    hook = env.private_remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused by the test >&2\nexit 1\n")
    hook.chmod(0o755)
    head = _remote_head(env)
    made = app.post("/api/knowledge/devops", {"name": "notes.md", "content": "kept\n"})
    assert "not pushed" in made["warning"] and "refused by the test" in made["warning"]
    assert (_folder(env, "devops") / "notes.md").read_text() == "kept\n"
    assert _git(env.private, "log", "-1", "--format=%s") == "knowledge base of DevOps: add notes.md (Settings)"
    assert _git(env.private, "status", "--porcelain") == ""
    assert _remote_head(env) == head


@pytest.mark.parametrize("method, path, body, status, says", [
    ("POST", "/api/knowledge/pablo", {"name": "a.md", "content": "x"}, 422, "only an AI user has a knowledge base"),
    ("POST", "/api/knowledge/nobody", {"name": "a.md", "content": "x"}, 404, "no such user"),
    ("POST", "/api/knowledge/devops", {"name": "notes.txt", "content": "x"}, 422, "ends in .md"),
    ("POST", "/api/knowledge/devops", {"name": "sub/notes.md", "content": "x"}, 422, "without a folder part"),
    ("POST", "/api/knowledge/devops", {"name": "../agents.md", "content": "x"}, 422, "without a folder part"),
    ("POST", "/api/knowledge/devops", {"name": ".hidden.md", "content": "x"}, 422, "does not start with a dot"),
    ("POST", "/api/knowledge/devops", {"name": "", "content": "x"}, 422, "an empty name cannot be used"),
    ("POST", "/api/knowledge/devops", {"name": "a.md", "content": 5}, 422, "as text"),
    ("GET", "/api/knowledge/devops/..%2Fagents.md", None, 422, "without a folder part"),
    ("GET", "/api/knowledge/pablo/a.md", None, 422, "only an AI user has a knowledge base"),
    ("PATCH", "/api/knowledge/devops/sub/notes.md", {"content": "x"}, 422, "without a folder part"),
    ("PATCH", "/api/knowledge/devops/missing.md", {"content": "x"}, 404, "DevOps has no file named missing.md"),
    ("DELETE", "/api/knowledge/devops/missing.md", {}, 404, "DevOps has no file named missing.md"),
    ("POST", "/api/knowledge/devops", {"name": LONG_NAME, "content": "x"}, 422, "at most 255 bytes"),
    ("POST", "/api/knowledge/shared", {"name": "notes.txt", "content": "x"}, 422, "ends in .md"),
    ("POST", "/api/knowledge/shared", {"name": "../agents.md", "content": "x"}, 422, "without a folder part"),
    ("POST", "/api/knowledge/shared", {"name": "a.md", "content": 5}, 422, "as text"),
    ("GET", "/api/knowledge/shared/..%2Fagents.md", None, 422, "without a folder part"),
    ("PATCH", "/api/knowledge/shared/missing.md", {"content": "x"}, 404, "Shared has no file named missing.md"),
    ("DELETE", "/api/knowledge/shared/missing.md", {}, 404, "Shared has no file named missing.md"),
    ("GET", f"/api/knowledge/devops/{quote(LONG_NAME)}", None, 422, "at most 255 bytes"),
    ("PATCH", f"/api/knowledge/devops/{quote(LONG_NAME)}", {"content": "x"}, 422, "at most 255 bytes"),
])
def test_a_refused_request_says_why_and_changes_nothing(app, env, method, path, body, status, says):
    # Constraint: AC8 — a request for a non-AI user, a bad name or a missing file is refused, with the reason.
    # Input: one refused request.
    # Expected output: its status and a message that says why; no knowledge/ folder, nothing to commit,
    #                  the remote head unchanged.
    head = _remote_head(env)
    r = app.client.request(method, path, json=body)
    assert r.status_code == status, r.text
    assert says in r.json()["message"]
    assert not (env.private / "knowledge").exists()
    assert _git(env.private, "status", "--porcelain") == ""
    assert _remote_head(env) == head


def test_a_name_that_is_not_utf8_is_refused(app, env):
    # Constraint: AC8 — a name the file system cannot be given is refused with the reason, not a bare 500.
    # Input: POST whose raw JSON body names "\ud800.md", a lone surrogate once decoded.
    # Expected output: 422 that says the name is not valid UTF-8, the name shown escaped; no knowledge/ folder,
    #                  nothing to commit, the remote head unchanged.
    head = _remote_head(env)
    r = app.client.post("/api/knowledge/devops", content='{"name": "\\ud800.md", "content": "x"}',
                        headers={"Content-Type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["message"] == '"\\ud800.md" cannot be used: a knowledge-base file name is valid UTF-8 text'
    assert not (env.private / "knowledge").exists()
    assert _git(env.private, "status", "--porcelain") == ""
    assert _remote_head(env) == head


def test_create_refuses_when_a_regular_file_holds_the_folder(app, env):
    # Constraint: AC8 — a blocked knowledge-base folder is refused with the file system's reason, not a bare 500.
    # Input: private/knowledge/engineer is a regular file; POST a new file for the Engineer.
    # Expected output: 409 that says the file could not be written and why; the regular file's bytes unchanged.
    blocker = env.private / "knowledge" / "engineer"
    blocker.parent.mkdir()
    blocker.write_bytes(b"not a folder\n")
    r = app.client.post("/api/knowledge/engineer", json={"name": "notes.md", "content": "x"})
    assert r.status_code == 409, r.text
    assert r.json()["message"].startswith('"notes.md" could not be written in the knowledge base of Engineer: ')
    assert blocker.read_bytes() == b"not a folder\n"


def test_create_refuses_a_name_held_by_something_else(app, env):
    # Constraint: AC8 — a name held by a folder (not a knowledge-base file, so not listed) is refused as in the way.
    # Input: a folder private/knowledge/engineer/x.md; POST x.md for the Engineer.
    # Expected output: 409 that says something else is in the way; the folder is still a folder.
    folder = _folder(env, "engineer") / "x.md"
    folder.mkdir(parents=True)
    r = app.client.post("/api/knowledge/engineer", json={"name": "x.md", "content": "x"})
    assert r.status_code == 409, r.text
    assert r.json()["message"] == (
        '"x.md" cannot be created: something that is not a knowledge-base file is in the way in the folder of Engineer'
    )
    assert folder.is_dir()


def test_create_refuses_a_name_that_exists(app, env):
    # Constraint: AC8 — create never replaces an existing file.
    # Input: create a.md, then create a.md again with another content.
    # Expected output: 409 that says to open the file; the file keeps its first content; nothing new is pushed.
    app.post("/api/knowledge/devops", {"name": "a.md", "content": "first\n"})
    head = _remote_head(env)
    refused = app.post("/api/knowledge/devops", {"name": "a.md", "content": "second\n"}, status=409)
    assert refused["message"] == "DevOps already has a file named a.md; open it to change it"
    assert (_folder(env, "devops") / "a.md").read_text() == "first\n"
    assert _git(env.private, "status", "--porcelain") == "" and _remote_head(env) == head


def test_a_restart_neither_restores_nor_writes_a_file(app, env):
    # Constraint: AC14 — the app writes no knowledge-base file of its own, at start or later.
    # Input: a fresh start; a file created and changed, restart; the file deleted, restart.
    # Expected output: no knowledge/ folder after the first start; the changed content survives the restart;
    #                  the deleted file stays deleted.
    assert not (env.private / "knowledge").exists()
    app.post("/api/knowledge/devops", {"name": "sudo.md", "content": "initial\n"})
    app.patch("/api/knowledge/devops/sudo.md", {"content": "changed by Pablo\n"})
    again = app.rebuild()
    assert again.get("/api/knowledge/devops/sudo.md")["content"] == "changed by Pablo\n"
    again.delete("/api/knowledge/devops/sudo.md")
    third = again.rebuild()
    assert third.get("/api/knowledge")["knowledge"]["devops"] == []
    assert not (_folder(env, "devops") / "sudo.md").exists()
    third.hub.shutdown()


# ---------------------------------------------------------------- what the AI user knows


def test_a_task_gets_every_file_of_its_own_knowledge_base_and_no_other(app, env):
    # Constraint: AC9 — the instructions hold every file of the AI user's own knowledge base, under its name.
    # Input: DevOps holds a_first.md and b_second.md, the Engineer one file; a task of each.
    # Expected output: DevOps's instructions hold both files under their names, in name order, and not the
    #                  Engineer's text; the Engineer's hold its file and neither DevOps text.
    _write(env, "devops", "b_second.md", "\nmarker-devops-second\n\n")
    _write(env, "devops", "a_first.md", "# Heading of the file\n\nmarker-devops-first\n")
    _write(env, "engineer", "only.md", "marker-engineer\n")
    _task(app, "devops")
    _task(app, "engineer")
    devops = _instructions(env, "DevOps")[0]
    first = devops.index("## a_first.md\n\n# Heading of the file\n\nmarker-devops-first")
    second = devops.index("## b_second.md\n\nmarker-devops-second")
    assert first < second
    assert "marker-engineer" not in devops
    engineer = _instructions(env, "Engineer")[0]
    assert "## only.md\n\nmarker-engineer" in engineer
    assert "marker-devops" not in engineer


def test_every_task_gets_the_shared_files_beside_its_own_and_no_other_ai_users(app, env):
    # Constraint: AC3 — a task's instructions hold every file of `shared` and of its own knowledge base, and no file of
    #             another AI user's.
    # Input: `shared` holds one file, DevOps and the Engineer one file each; a task of each.
    # Expected output: each holds `## shared/all.md` with the shared text after its own file; neither holds the other's text.
    _write(env, "shared", "all.md", "\nmarker-shared\n")
    _write(env, "devops", "ops.md", "marker-devops\n")
    _write(env, "engineer", "eng.md", "marker-engineer\n")
    _task(app, "devops")
    _task(app, "engineer")
    devops, engineer = _instructions(env, "DevOps")[0], _instructions(env, "Engineer")[0]
    assert devops.index("## ops.md\n\nmarker-devops") < devops.index("## shared/all.md\n\nmarker-shared")
    assert engineer.index("## eng.md\n\nmarker-engineer") < engineer.index("## shared/all.md\n\nmarker-shared")
    assert "marker-engineer" not in devops and "marker-devops" not in engineer


def test_every_task_is_told_to_hand_a_fact_about_another_role_over(app, env):
    # Constraint: AC14 — every task's instructions say that a lasting fact about another role is handed to that AI user
    #             with a task, and that an AI user never changes another AI user's knowledge base; also the shared
    #             folder and that `learned_` names are AgentHub's.
    # Input: a task of each AI user.
    # Expected output: each instructions text holds those sentences and the absolute shared folder.
    for user_id in AI_USERS:
        _task(app, user_id)
    shared = str(app.config.private_dir / "knowledge" / "shared")
    for handle in ("DataScientist", "Engineer", "DevOps"):
        system = " ".join(_instructions(env, handle)[0].split())
        assert "You never change another AI user's knowledge base." in system
        assert "hand it to that AI user with a task (`agenthub task create --to <AI user> \"<request>\"`)" in system
        assert "suggest that it add the fact to its own knowledge base" in system
        assert f"`{shared}`" in system
        assert "Files named `learned_*.md` are written by AgentHub itself" in system


def test_a_task_is_told_its_own_folder_and_that_it_may_add_files(app, env):
    # Constraint: AC10 — the instructions name the AI user's own folder and say it may add md files,
    #             also when the knowledge base is empty or has no folder.
    # Input: the Data Scientist has no folder, the Engineer an empty one, DevOps one file; a task of each.
    # Expected output: each names its own absolute folder and no other AI user's; each says it may add md files;
    #                  the first two say the knowledge base held no files.
    _folder(env, "engineer").mkdir(parents=True)
    _write(env, "devops", "notes.md", "marker\n")
    for user_id in AI_USERS:
        _task(app, user_id)
    folders = {u: str(app.config.private_dir / "knowledge" / u) for u in AI_USERS}
    for user_id, handle in [("data_scientist", "DataScientist"), ("engineer", "Engineer"), ("devops", "DevOps")]:
        system = _instructions(env, handle)[0]
        section = system[system.index("# Your knowledge base"):]
        assert f"`{folders[user_id]}`" in section
        assert all(folders[u] not in system for u in AI_USERS if u != user_id)
        assert "You may add md files to it." in section
        assert ("It held no files when this task started." in section) == (user_id != "devops")


def test_an_edit_reaches_tasks_started_afterwards_only(app, env):
    # Constraint: spec scope — a task already started keeps its instructions; an edit reaches the tasks started after it.
    # Input: an Engineer task; a file created in Settings; a second message to that task; a new Engineer task.
    # Expected output: both turns of the first task carry the same instructions without the file;
    #                  the new task's instructions hold it.
    first = _task(app, "engineer")
    app.post("/api/knowledge/engineer", {"name": "late.md", "content": "marker-late\n"})
    app.post(f"/api/tasks/{first['id']}/messages", {"text": "again"})
    app.wait_task(first["id"])
    _task(app, "engineer")
    turn_1, turn_2, newer = _instructions(env, "Engineer")
    assert turn_1 == turn_2 and "marker-late" not in turn_1
    assert "## late.md\n\nmarker-late" in newer


def test_a_file_the_session_writes_is_pushed_listed_and_loaded_next_time(app, env):
    # Constraint: AC11 — a file a session adds to its knowledge base is on the remote after the turn, listed and
    #             readable in Settings, announced to an open Settings page, and in the next task's instructions.
    # Input: an Engineer turn whose commands write knowledge/engineer/learned.md; then another Engineer task.
    # Expected output: the file on the remote, listed under the Engineer and opened with its content; a `knowledge`
    #                  event after the turn; the next Engineer task's instructions hold the file.
    folder = _folder(env, "engineer")
    env.scenario(commands=[f"mkdir -p {folder} && printf 'marker-learned\\n' > {folder}/learned.md"])
    events = app.hub.events.subscribe()
    seen = []

    def knowledge_published():
        while True:
            try:
                seen.append(events.get_nowait()["topic"])
            except queue.Empty:
                return "knowledge" in seen

    try:
        _task(app, "engineer")
        wait_for(knowledge_published, 10, "the knowledge event of the turn's end")
    finally:
        app.hub.events.unsubscribe(events)
    assert "knowledge/engineer/learned.md" in _remote_files(env)
    assert app.get("/api/knowledge")["knowledge"]["engineer"] == ["learned.md"]
    assert app.get("/api/knowledge/engineer/learned.md")["content"] == "marker-learned\n"
    env.scenario()
    _task(app, "engineer")
    assert "## learned.md\n\nmarker-learned" in _instructions(env, "Engineer")[-1]
