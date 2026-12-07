"""One AI turn: the `claude -p` process of a task, its workspace, settings, environment and telemetry.

A turn runs through the harness copy's `run_step` launcher. The first turn of a task creates the
session; every later turn continues it with `--resume`. The turn ends with structured output
(`TURN_SCHEMA`) that says what Pablo (or the parent task of a child task) reads and whether the task
waits on him, waits on a child task it created, or is done.

A memory flush session (`run_flush`) is one `claude -p` process with no tool, no MCP server, no skill
and none of the task's variables: it reads text and answers with structured output only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from harness.claude_runner import base_env, run_step, write_step_settings
from harness.link import _symlink
from harness.observability import Observability

from .config import Config
from .knowledge import SHARED, knowledge_dir, knowledge_files, read_text

PROMPTS = Path(__file__).parent / "prompts"
LEADING_BLANK_LINES = re.compile(r"\A(?:[ \t]*\r?\n)+")
TURN_STATUSES = ("waiting_on_user", "done", "waiting_on_child")  # waiting_on_child is stored as waiting_on_user

TURN_SCHEMA = {
    "type": "object",
    "required": ["message", "status", "title"],
    "additionalProperties": False,
    "properties": {
        "message": {"type": "string"},
        "title": {"type": "string"},
        "status": {"enum": list(TURN_STATUSES)},
    },
}

# inherited from whoever started the server (possibly another harness session): never passed on
DROP_PREFIXES = ("HARNESS_", "OTEL_", "CLAUDE_CODE_", "CLAUDECODE", "ANTHROPIC_")
KEEP_FROM_BASE_ENV = {"HARNESS_ROOT", "HARNESS_PRIVATE_ROOT", "HARNESS_DATA_ROOT"}

LOGIN_CACHE_S = 30
FLUSH_TIMEOUT_S = 300  # a memory flush session that has not answered by then is ended
# what a turn's session uses to act for its task; a flush session gets none of them, also not from the server's own environment
TASK_VARIABLES = ("AGENTHUB_URL", "AGENTHUB_TASK_ID", "AGENTHUB_TASK_TOKEN", "AGENTHUB_AI_USER",
                  "AGENTHUB_REPORTS_DIR", "AGENTHUB_REPORTS_URL")


@dataclass
class TurnOutcome:
    ok: bool
    structured: dict | None = None
    result_text: str = ""
    session_id: str | None = None
    tokens: dict | None = None
    error: str | None = None
    rate_limit_resets_at: int | None = None
    session_lost: bool = False


def clean_env(env: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in env.items() if not k.startswith(DROP_PREFIXES) or k in KEEP_FROM_BASE_ENV}


def valid_structured(value: Any) -> dict | None:
    if not isinstance(value, dict):
        return None
    if not isinstance(value.get("message"), str) or value.get("status") not in TURN_STATUSES:
        return None
    return {"message": value["message"], "status": value["status"], "title": str(value.get("title") or "")}


def tool_hint(block: dict) -> str:
    inp = block.get("input") or {}
    hint = inp.get("command") or inp.get("file_path") or inp.get("skill") or inp.get("pattern") or inp.get("url") or ""
    text = " ".join(str(hint).split())
    return text if len(text) <= 160 else text[:159] + "…"


class Sessions:
    def __init__(self, config: Config):
        self.config = config
        self.layout = config.layout()
        self._login: tuple[float, dict] | None = None

    # ------------------------------------------------------------ prompts
    def compose_system_prompt(self, ai_user: dict, other_ai_users: list[dict]) -> str:
        """Rules + private/agents.md + role prompt + the other AI users + the knowledge base, fixed when
        the task is created (AC2). The knowledge base is last: a file's own headings must not run into a
        later section."""
        parts = [(PROMPTS / "ai_user_rules.md").read_text().strip()]
        agents_md = self.config.private_dir / "agents.md"
        if agents_md.is_file():
            parts.append("# The private folder (private/agents.md)\n\n" + agents_md.read_text().strip())
        parts.append(f"# Your role: {ai_user['name']}\n\n" + (ai_user.get("prompt") or "").strip())
        parts.append(_other_ai_users_section(other_ai_users))
        parts.append(self._knowledge_section(ai_user))
        return "\n\n".join(parts) + "\n"

    def _knowledge_section(self, ai_user: dict) -> str:
        """The AI user's own folder and the content of every file in it, each under its file name, then
        every file of the shared knowledge base under `shared/<file name>`."""
        private = self.config.private_dir
        intro = (
            (PROMPTS / "knowledge_base.md").read_text().strip()
            .replace("{folder}", str(knowledge_dir(private, ai_user["id"])))
            .replace("{shared_folder}", str(knowledge_dir(private, SHARED)))
        )
        own = [_titled(f"## {p.name}", _without_blank_edges(read_text(p))) for p in knowledge_files(private, ai_user["id"])]
        shared = [_titled(f"## shared/{p.name}", _without_blank_edges(read_text(p))) for p in knowledge_files(private, SHARED)]
        return "\n\n".join([intro, *(own or ["It held no files when this task started."]), *shared])

    # ------------------------------------------------------------ files of a task
    def task_dir(self, task_id: int) -> Path:
        return self.config.tasks_dir / str(task_id)

    def reports_dir(self, task_id: int) -> Path:
        return self.config.reports_dir / str(task_id)

    def reports_url(self, task_id: int) -> str:
        return f"{self.config.base_url}/reports/{task_id}"

    def workspace(self, task_id: int) -> Path:
        """data/tasks/<id>/workspace with the AI users' skills linked into .claude/skills."""
        ws = self.task_dir(task_id) / "workspace"
        skills = ws / ".claude" / "skills"
        skills.mkdir(parents=True, exist_ok=True)
        report: list[str] = []
        for library in (
            self.config.root / "skills" / "agents",
            self.config.root / "skills" / "general",
            self.config.private_dir / "skills" / "agents",
        ):
            if library.is_dir():
                for skill in sorted(library.iterdir()):
                    if (skill / "SKILL.md").is_file():
                        _symlink(skill, skills / skill.name, report)
        self.reports_dir(task_id).mkdir(parents=True, exist_ok=True)
        return ws

    def _session_env(self) -> dict[str, str]:
        """What every session gets: the cleaned environment of the server, the protected paths, no notifications."""
        env = clean_env(base_env(self.layout, "account"))
        env["HARNESS_PROTECTED_PATHS"] = os.pathsep.join(str(p) for p in self.config.protected_code)
        env["HARNESS_NO_NOTIFY"] = "1"
        env["CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS"] = "0"
        env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
        return env

    def env(self, task: dict, ai_user: dict, ticket_key: str | None) -> dict[str, str]:
        env = self._session_env()
        env.update(
            {
                "AGENTHUB_URL": self.config.base_url,
                "AGENTHUB_TASK_ID": str(task["id"]),
                "AGENTHUB_TASK_TOKEN": task["token"],
                "AGENTHUB_AI_USER": ai_user["handle"],
                "AGENTHUB_REPORTS_DIR": str(self.reports_dir(task["id"])),
                "AGENTHUB_REPORTS_URL": self.reports_url(task["id"]),
            }
        )
        env.update(self.telemetry_env(task, ai_user, ticket_key))
        return env

    def flush_env(self, task: dict, ai_user: dict, ticket_key: str | None) -> dict[str, str]:
        """A flush session's environment: no task token, so it can neither set a title nor create a task or a run."""
        env = {k: v for k, v in self._session_env().items() if k not in TASK_VARIABLES}
        env.update(self.telemetry_env(task, ai_user, ticket_key))
        return env

    def telemetry_env(self, task: dict, ai_user: dict, ticket_key: str | None) -> dict[str, str]:
        """OTEL variables when the shared collector answers; none when it is down (AC33, AC34)."""
        obs = Observability(self.layout, "external")
        if not obs.collector_up():
            return {}
        return obs.step_env(
            {"app": "agenthub", "task_id": str(task["id"]), "ai_user": ai_user["handle"], "ticket": ticket_key or "none"}
        )

    # ------------------------------------------------------------ one turn
    def run_turn(
        self,
        task: dict,
        ai_user: dict,
        ticket_key: str | None,
        prompt: str,
        turn_n: int,
        resume_session: str | None,
        on_event: Callable[[dict], None],
        on_process: Callable[[subprocess.Popen], None],
        on_session: Callable[[str], None],
    ) -> TurnOutcome:
        tdir = self.task_dir(task["id"])
        ws = self.workspace(task["id"])
        settings = write_step_settings(self.layout, tdir / "settings.json", protected=self.config.protected_code)
        transcript = tdir / "log" / f"turn_{turn_n}.jsonl"
        # `--add-dir` takes several values, so it must not stand right before the prompt
        extra = [
            "--add-dir", str(self.config.private_dir),
            "--add-dir", str(self.config.orchestrator_dir),
            "--add-dir", str(self.reports_dir(task["id"])),
            "--json-schema", json.dumps(TURN_SCHEMA),
            "--append-system-prompt", task["system_prompt"],
        ]
        self.config.orchestrator_dir.mkdir(parents=True, exist_ok=True)
        structured: list[Any] = []

        def handle(ev: dict) -> None:
            if ev.get("type") == "result" and ev.get("structured_output") is not None:
                structured.append(ev["structured_output"])
            on_event(ev)

        try:
            res = run_step(
                layout=self.layout,
                prompt=prompt,
                cwd=ws,
                transcript=transcript,
                settings_file=settings,
                env=self.env(task, ai_user, ticket_key),
                permission_mode="bypassPermissions",
                model=task["model"],
                quiet=True,
                resume_session=resume_session,
                on_session=on_session,
                extra_args=extra,
                on_event=handle,
                on_process=on_process,
                new_process_group=True,
            )
        except (OSError, SystemExit) as e:
            return TurnOutcome(ok=False, error=f"could not start claude: {e}")
        out = valid_structured(res.raw_result.get("structured_output")) or (valid_structured(structured[-1]) if structured else None)
        stderr = _last_stderr(transcript)
        lost = bool(resume_session) and not res.ok and "no conversation found" in (stderr + res.result_text).lower()
        return TurnOutcome(
            ok=res.ok,
            structured=out,
            result_text=res.result_text,
            session_id=res.session_id,
            tokens=res.tokens,
            error=None if res.ok else _failure(res, stderr),
            rate_limit_resets_at=res.rate_limit_resets_at,
            session_lost=lost,
        )

    # ------------------------------------------------------------ one memory flush session
    def run_flush(
        self,
        task: dict,
        ai_user: dict,
        ticket_key: str | None,
        flush_id: int,
        model: str,
        system_prompt: str,
        prompt: str,
        schema: dict,
        on_event: Callable[[dict], None],
        on_process: Callable[[subprocess.Popen], None],
    ) -> TurnOutcome:
        """One session with no tools in an empty folder; `structured` is its raw answer when that is an object."""
        tdir = self.task_dir(task["id"])
        cwd = tdir / "flush"  # empty: no skills, no instructions file
        cwd.mkdir(parents=True, exist_ok=True)
        settings = write_step_settings(self.layout, tdir / "flush_settings.json", protected=self.config.protected_code)
        transcript = tdir / "log" / f"flush_{flush_id}.jsonl"
        # `--tools` takes several values, so it must not stand right before the prompt
        extra = [
            "--tools", "",
            "--strict-mcp-config",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--json-schema", json.dumps(schema),
            "--system-prompt", system_prompt,
        ]
        structured: list[Any] = []

        def handle(ev: dict) -> None:
            if ev.get("type") == "result" and ev.get("structured_output") is not None:
                structured.append(ev["structured_output"])
            on_event(ev)

        timeout_s = FLUSH_TIMEOUT_S
        try:
            res = run_step(
                layout=self.layout,
                prompt=prompt,
                cwd=cwd,
                transcript=transcript,
                settings_file=settings,
                env=self.flush_env(task, ai_user, ticket_key),
                permission_mode="dontAsk",
                model=model,
                timeout_s=timeout_s,
                quiet=True,
                extra_args=extra,
                on_event=handle,
                on_process=on_process,
                new_process_group=True,
            )
        except (OSError, SystemExit) as e:
            return TurnOutcome(ok=False, error=f"could not start claude: {e}")
        answer = res.raw_result.get("structured_output")
        if answer is None and structured:
            answer = structured[-1]
        return TurnOutcome(
            ok=res.ok,
            structured=answer if isinstance(answer, dict) else None,
            result_text=res.result_text,
            session_id=res.session_id,
            tokens=res.tokens,
            error=None if res.ok else _failure(res, _last_stderr(transcript), timeout_s),
            rate_limit_resets_at=res.rate_limit_resets_at,
        )

    # ------------------------------------------------------------ login
    def login_status(self, fresh: bool = False) -> dict:
        """`claude auth status` of the login stored on this machine. Never raises (AC22)."""
        if not fresh and self._login and time.monotonic() - self._login[0] < LOGIN_CACHE_S:
            return self._login[1]
        status = self._read_login()
        self._login = (time.monotonic(), status)
        return status

    def _read_login(self) -> dict:
        out = {"logged_in": False, "method": None, "subscription": None, "expires_at": None, "detail": ""}
        try:
            r = subprocess.run(
                [self.config.claude_bin, "auth", "status"],
                capture_output=True, text=True, timeout=30, env=clean_env(dict(os.environ)), stdin=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            out["detail"] = f"`{self.config.claude_bin}` was not found on this machine"
            return out
        except (subprocess.TimeoutExpired, OSError) as e:
            out["detail"] = f"`claude auth status` did not answer: {e}"
            return out
        try:
            data = json.loads(r.stdout)
        except json.JSONDecodeError:
            out["detail"] = (r.stdout or r.stderr).strip()[-300:] or f"`claude auth status` exited {r.returncode}"
            return out
        out["method"] = data.get("authMethod")
        out["subscription"] = data.get("subscriptionType")
        out["expires_at"] = data.get("loginExpiresAt")
        if not data.get("loggedIn"):
            out["logged_in"] = False
            out["detail"] = "no Claude login is stored on this machine; run `claude auth login` in a terminal"
            return out
        if _expired(out["expires_at"]):
            out["logged_in"] = False
            out["detail"] = "the stored Claude login has expired; run `claude auth login` in a terminal"
            return out
        out["logged_in"] = True
        out["detail"] = "logged in"
        return out


def _other_ai_users_section(others: list[dict]) -> str:
    """Each other AI user by name and handle, with its role prompt quoted, since that prompt addresses it."""
    if not others:
        return "# The other AI users\n\nAgentHub has no other AI user at the moment, so there is nobody to give a task to."
    intro = (PROMPTS / "other_ai_users.md").read_text().strip()
    entries = [
        f"## {u['name']} (`--to {u['handle']}`)\n\n" + _quoted((u.get("prompt") or "").strip() or "(no role prompt in Settings)")
        for u in others
    ]
    return "\n\n".join([intro, *entries])


def _quoted(text: str) -> str:
    # child_tasks._quote does the same; sessions cannot import it (child_tasks imports tasks, which imports sessions)
    return "\n".join(f"> {line}" if line else ">" for line in text.strip().splitlines())


def _titled(heading: str, body: str) -> str:
    return f"{heading}\n\n{body}" if body else heading


def _without_blank_edges(text: str) -> str:
    """The text without its leading and trailing blank lines; the lines between are kept as they are."""
    return LEADING_BLANK_LINES.sub("", text).rstrip()


def _expired(expires_at: object) -> bool:
    """True when an ISO expiry time has passed; a missing or unreadable one is not expired."""
    if not expires_at:
        return False
    try:
        expiry = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    return expiry <= datetime.now(timezone.utc)


def _last_stderr(transcript: Path) -> str:
    try:
        lines = transcript.read_text().splitlines()[-5:]
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "harness" and ev.get("event") == "stderr":
            return str(ev.get("text") or "")
    return ""


def _failure(res: Any, stderr: str, timeout_s: float | None = None) -> str:
    """Why a session failed, as the task shows it: a time-out, the usage limit, or what claude said."""
    if res.timed_out:
        return f"no answer within {timeout_s:g} s"
    if res.rate_limited:
        when = _local_time(res.rate_limit_resets_at) if res.rate_limit_resets_at else "later"
        return f"usage limit reached; it resets {when}"
    return (res.result_text or stderr or f"claude exited with code {res.returncode}").strip()[-600:]


def _local_time(epoch: int) -> str:
    return "at " + datetime.fromtimestamp(epoch).strftime("%H:%M")
