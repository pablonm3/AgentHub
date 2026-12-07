"""The private folder is committed and pushed to `main` of its remote (AC37)."""

import subprocess

from agenthub.private_sync import PrivateSync


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _remote_files(remote):
    return _git(remote, "ls-tree", "-r", "--name-only", "main").splitlines()


def test_a_file_written_during_a_turn_is_on_the_remote_after_the_turn(app, env):
    env.scenario(commands=[f"echo note > {env.private}/note_from_turn.md"])
    task = app.post("/api/tasks", {"ai_user_id": "engineer", "message": "write a note", "model": "opus"})
    app.wait_task(task["id"])
    assert "note_from_turn.md" in _remote_files(env.private_remote)
    assert _git(env.private, "status", "--porcelain") == ""
    assert f"task {task['id']} (Engineer)" in _git(env.private_remote, "log", "-1", "--format=%s", "main")


def test_a_commit_that_was_not_pushed_gets_pushed(env):
    (env.private / "committed.md").write_text("x\n")
    _git(env.private, "add", "-A")
    _git(env.private, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "by the session")
    result = PrivateSync(env.private).sync("unused message")
    assert result.pushed and not result.changed and result.error is None
    assert "committed.md" in _remote_files(env.private_remote)


def test_nothing_to_do_pushes_nothing(env):
    result = PrivateSync(env.private).sync("nothing")
    assert (result.changed, result.pushed, result.error) == (False, False, None)


def test_a_rejected_push_is_reported_and_nothing_is_discarded(env, tmp_path):
    # the remote refuses every update
    hook = env.private_remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused by the test >&2\nexit 1\n")
    hook.chmod(0o755)
    (env.private / "kept.md").write_text("keep me\n")
    result = PrivateSync(env.private).sync("try")
    assert result.error and not result.pushed
    assert (env.private / "kept.md").exists()
    assert _git(env.private, "log", "-1", "--format=%s") == "try"


def test_a_sync_that_pulls_reports_the_pulled_paths(env, tmp_path):
    # Constraint: change 7 — a sync whose push is refused because the remote moved pulls, and reports the paths the pull
    #             changed (to the known state of the knowledge bases); a sync that did not pull reports none.
    # Input: another clone pushes knowledge/engineer/remote.md; then a sync with a local change; then one more sync.
    # Expected output: the first sync pushed and reports ["knowledge/engineer/remote.md"] to its result and on_pulled;
    #                  the second reports nothing.
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(env.private_remote), str(other))
    (other / "knowledge" / "engineer").mkdir(parents=True)
    (other / "knowledge" / "engineer" / "remote.md").write_text("x\n")
    _git(other, "add", "-A")
    _git(other, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "other copy")
    _git(other, "push", "-q", "origin", "HEAD:main")
    sync = PrivateSync(env.private)
    heard = []
    sync.on_pulled = heard.append
    (env.private / "local.md").write_text("local\n")
    result = sync.sync("local change")
    assert result.pushed and result.pulled == ["knowledge/engineer/remote.md"] and heard == [result.pulled]
    (env.private / "local.md").write_text("again\n")
    again = sync.sync("another change")
    assert again.pushed and again.pulled == [] and len(heard) == 1
