# AgentHub

A board where one human user, Pablo, works with three AI users — Data Scientist, Engineer and
DevOps — through tickets and tasks instead of a terminal. Assigning a ticket to an AI user,
@mentioning one in a comment, or starting a task from the Tasks page starts a Claude session with
that AI user's role prompt. What the AI user needs from Pablo comes back as a ticket comment, listed
in the Activity tab. An AI user can also give a piece of work to another AI user as a child task
(`agenthub task create`); the child's questions, gates and result go back to the task that asked,
which answers them itself or asks Pablo. An AI user can file a finding as a ticket for Pablo
(`agenthub ticket create`), which starts no work until he assigns it; every ticket shows on its card
and in its dialog whether Pablo or an AI user created it. An open ticket has its own address
(`/tickets/AH-<number>`), which opens that ticket again in whatever stage it is by then. A ticket
leaves the board for the archive 7 days after it entered Done, or at once when Pablo archives it from
its card; the Board tab lists the archived tickets under "Archived", and one can be moved back to a
stage. Tasks are saved in a database, so they stop and continue later; the Tasks page shows each
task's status, title, model, working time, token use, parent and child tasks.

Each AI user has a knowledge base, and a shared one is loaded into every task of every AI user (md
files in `private/knowledge/`, edited in Settings). When a task becomes done, a memory flush — one
short session with no tools — reads what Pablo said since the task's last flush and saves the lasting
facts as `learned_*.md` files of the task's own knowledge base or the shared one; a fact about
another AI user's role is never saved, only shown as handed over or not saved. Every knowledge base
change, by the flush or by an AI user's own turn, is a highlighted line on the task and one comment
by AgentHub on its ticket. Settings has the flush's switch, its model (`opus` at first) and its
sessions, tokens and facts added for the last 7 days and for all time; the page "Memory flushes"
(`/settings/memory-flushes`) lists every flush session with what it changed.

At its core AgentHub has its own copy of a coding harness (`agenthub-harness`): an AI user starts a
harness run (context, spec, plan, build, tests, reviews, report) when a ticket's work needs it, and
the run's gates reach Pablo as comments.

## Layout

| path | what it is |
|---|---|
| `agenthub/` | the web server (FastAPI + SQLite): tickets, comments, tasks, AI turns, Activity, harness runs, reports |
| `agenthub/ui_bridge.py`, `agenthub/claude_bridge.py` | the two ways into the harness copy: `ui_bridge` starts and watches the runs of the web app's tasks; `claude_bridge` is the `claude-bridge` command for a Claude Code session on your own computer (see Claude bridge), with `signoz_stack.py` to start its telemetry stack |
| `agenthub/prompts/` | the AI users' rules, their starting role prompts, the first-message templates, the texts that open the knowledge-base and other-AI-users sections of their instructions, and the memory flush session's instructions (`memory_flush.md`) |
| `agenthub/tests/` | pytest suite with a fake `claude` and a fake `gh`; `serve_fake.py` starts the app in fake mode |
| `web/` | the UI (React, Vite, TypeScript), built to `web/dist` and served by the server |
| `harness/`, `workflows/`, `skills/general/`, `agentmds/GENERAL.md`, `docs/WORKFLOW_SPEC.md`, `observability/otel.env` | the harness copy: orchestrator, workflows `feature-v1`, `regression-v1` and `research-v1`, the harness skills and rules |
| `skills/agents/` | the AI users' shared skills: `search-history` (search tickets, comments and task chats, archived ones included), `coding-harness`, `ask-ai-user` (give work to another AI user as a child task) and `create-ticket` (file a ticket for Pablo) |
| `scripts/check_public_tree.py` | fails when a tracked file holds private content; run it before every commit |
| `deploy/`, `.github/workflows/deploy.yml` | tests on every push, and the deploy of a copy installed on a server on every push to `main` (see Deployment) |
| `private/` | git submodule `AgentHub-private` (private): `agents.md`, `.env`, the harness manifest `harness.yaml`, every project's `AGENTS.md` and skills, the knowledge bases (`knowledge/<AI user id>/` for each AI user and `knowledge/shared/` for all of them), the Claude bridge's instructions, settings and SigNoz stack (`claude_bridge/`). Its `README.md` describes it. Nothing of it is tracked here, and it follows the latest `main` of that repository, not a recorded commit |
| `prototype/Main.dc.html` | the interface prototype the UI follows (a claude.ai Design artboard; it does not render on its own) |
| `data/` | created at run time, never committed: `agenthub.db`, `tasks/<id>/` (workspace, turn and memory flush transcripts), `reports/<task id>/`, `orchestrator/` (the harness copy's tickets, runs, logs, worktrees), `signoz/` (the databases of the Claude bridge's SigNoz stack) |

## Install

Needs Python 3.11+, `uv`, Node 22 with npm, `git`, and the `claude` CLI logged in on this machine
(`claude auth login`). `gh` logged in on `github.com` is needed only to let "New project" create a
repository; without it the form asks for the URL of an existing repository and says why. Docker is
needed only for the telemetry stack of the Claude bridge.

```bash
# --remote-submodules checks private/ out at the latest main of its repository
git clone --recurse-submodules --remote-submodules <this repo's URL>   # or, in a clone: git submodule update --init --remote
uv sync
npm --prefix web ci
npm --prefix web run build
```

## Start and stop

```bash
uv run agenthub serve            # http://127.0.0.1:8787 (another port: --port <n> or AGENTHUB_PORT)
```

Open `http://127.0.0.1:8787`. Ctrl+C stops the server; a task that was running is shown as waiting
on the user after the next start, and a message continues it. The server listens on 127.0.0.1 only.
At every start, and then every 10 minutes (`AGENTHUB_ARCHIVE_CHECK_S`, in seconds, default 600), the
server archives the tickets that have been in Done for 7 days.

Tasks use the Claude login stored on this machine; the Settings page shows whether it is valid. A
task session ignores the settings and skills in `~/.claude`, and AgentHub never writes there.

## Claude bridge

The harness copy can also be driven without the web app, from a Claude Code session opened in this
folder on your own computer. `claude-bridge` passes every `agenthub-harness` command on with the
three roots set. Around `run` and `resume` it also starts the SigNoz stack named in
`private/claude_bridge/config.yaml` (and stops it when no run of the bridge is left), makes the run
pause on every question, releases a gate once its decision file says `answered: true`, and commits
and pushes the private folder when the run's process exits.

```bash
uv run claude-bridge setup                      # once per machine: writes the git-ignored CLAUDE.md
uv run claude-bridge run feature-v1 <feature>   # its ticket: data/orchestrator/tickets/<feature>.md
uv run claude-bridge status [<run-id>]
uv run claude-bridge resume <run-id>            # after the answer is recorded in the decision file
uv run claude-bridge obs up | down | open       # the SigNoz stack by hand; `up` keeps it up after a run
```

The stack is a Docker Compose folder: `signoz_stack` in `private/claude_bridge/config.yaml` names
it, and a relative path there starts at that file's folder (`private/claude_bridge/signoz/`). The
bridge passes `private/.env` to it as its env file (ports, image tags, secrets) and makes it keep
its databases in `data/signoz/`, so a new clone needs only Docker to start it; that folder's
`README.md` has the first start on a computer. After a start the bridge asks the collector whether
it takes telemetry: on an empty database it does so only once the schema is created and the first
SigNoz user exists, and the bridge says when that user is missing. A stack that does not start, or
takes no telemetry, does not stop a run: the bridge says why and the run goes on without telemetry.

`setup` makes Claude Code load `private/claude_bridge/CLAUDE_BRIDGE.md`, the rules of that session.
No session of the web app reads them: its tasks and harness steps exclude the root `CLAUDE.md`. The
command refuses inside an AgentHub task or a harness step, and the web app does not use it.

## Tests

```bash
uv run pytest                    # the server and the harness copy, with fake claude and fake gh
npm --prefix web test            # the UI's unit tests
uv run python scripts/check_public_tree.py
```

Fake mode runs the whole app without Claude, GitHub or the private repo — fake `claude`, fake `gh`,
a temp data folder and a temp clone of `private/`, all deleted on Ctrl+C:

```bash
uv run python -m agenthub.tests.serve_fake --port 8799
```

`--gh logged-out` or `--gh missing` starts it with a fake `gh` that is not logged in or not
installed, to see the "New project" form of a machine that cannot create a repository.

After the first fake turn the header shows the usage left of a `fable` session, `Week 78%` and
`Fable week 63%`; edit `fake-claude/scenario.json` in the printed temp folder to try other figures
(keys in `agenthub/tests/fake_claude.py`). The key `flush` scripts what every memory flush session
answers (by default nothing to save), for example
`"flush": {"changes": [{"action": "save", "knowledge_base": "engineer", "file": "learned_reports.md", "content": "Reports are written in HTML.", "sentence": "Reports in HTML.", "contradicts": ""}], "other_roles": []}`.

## Data

Everything the app writes is under `data/` (`AGENTHUB_DATA_DIR` moves it). To start over, stop the
server and delete `data/agenthub.db`, `data/tasks/`, `data/reports/` and `data/orchestrator/`.

Not undone by a reset: a project registered with "New project" stays in `private/harness.yaml`, and
a "New project" without a repo URL creates a **private GitHub repository** of that name on the
account `gh` is logged in with. A repository given by URL may be empty: AgentHub then pushes its
first commit, a `README.md` naming the project, on `main`. AgentHub never deletes a repository or
that commit; delete them on GitHub by hand.

## Observability

When the shared SigNoz collector answers (ports from `private/.env`), every AI turn and every harness
step sends telemetry with `app=agenthub`, `task_id` and `ai_user`; filter on `app = agenthub` to see
AgentHub alone. The web app never starts, stops or configures the instance, and tasks run the same when
it is down. Only the Claude bridge starts and stops a stack, for the runs it drives; those runs carry
no `task_id` or `ai_user`.

## Deployment

A copy installed on a server is kept on `main` by `.github/workflows/deploy.yml`. Every push runs
the UI tests and build and the server tests; on `main` it then sends the built `web/dist` over SSH
to the server, with a key that may run only the server's copy of `deploy/deploy_app.sh`. That script
deploys only the commit `origin/main` points at: it fast-forwards the checkout (`~/AgentHub`),
installs the uploaded UI and, when the push changed more than `web/`, `.github/`, `deploy/` or
`README.md`, runs `uv sync --locked` and restarts the pm2 app. It then checks that the app answers
and serves the new page, and goes back to the commit and the UI that were running when it does not
(the workflow run then fails). It logs to `~/agenthub-deploy/deploy.log`.

- A restart interrupts the tasks that are running: each is shown as waiting on the user, and a
  message continues it. A push that changes only the UI does not restart the app.
- The private folder is fast-forwarded to the latest `main` of its repository. A copy that cannot be
  fast-forwarded (it holds commits or edits the app has not pushed yet) is left as it is, with a
  line in the log: the app brings it up to date at its next push.
- Commits or edits made in the server's checkout stop the deploy; they are never overwritten.
- To go back to an older version, revert the commit on `main`: the push deploys the revert.

One-time setup, from a clone on your own computer, with the app already installed on the server (a
clone in `~/AgentHub` on `main`, run by pm2 from `~/agenthub-deploy/ecosystem.config.js`):
`deploy/setup_deploy.sh <user@host>`. It creates the deploy key, installs the script on the server
and stores the three repository secrets. Run it again after changing `deploy/deploy_app.sh`: a
deploy never replaces the script it runs.

The harness's UI test step (13b) drives the app in a headless browser through the Playwright MCP
server. `deploy/setup_browser.sh`, run on the server from the checkout as the user that runs the
app, sets that browser up under the user's home, without sudo: the `chromium-headless-shell` build
the pinned `@playwright/mcp` version expects (`~/.cache/ms-playwright/`), the system libraries it
misses, fetched with `apt-get download` only when `ldd` reports some
(`~/.local/share/chromium-deps/`), a wrapper that starts the browser with them
(`~/.local/bin/chromium-headless-shell`) and a colour emoji font (`~/.local/share/fonts/`). It
ends by starting the browser and saving a screenshot, and prints two variables,
`PLAYWRIGHT_MCP_BROWSER` and `PLAYWRIGHT_MCP_EXECUTABLE_PATH`: set them in the environment of the
app process (the script changes no process manager config) and restart the app. It is safe to run
again and leaves alone what is in place; run it again after the pinned `@playwright/mcp` version
changes. Fetching libraries needs Ubuntu 24.04 or later (or Debian 13) on x86_64; elsewhere the
script stops and names what is missing.
