"""The public tree holds nothing private, and the private folder has its required content (AC35, AC36)."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = ROOT / "scripts" / "check_public_tree.py"
PRIVATE = ROOT / "private"
ENV_KEYS = ["SIGNOZ_UI_PORT", "OTLP_GRPC_PORT", "OTLP_HTTP_PORT", "SIGNOZ_TAG", "OTELCOL_TAG", "CLICKHOUSE_TAG",
            "ZOOKEEPER_TAG", "SIGNOZ_JWT_SECRET", "RETENTION_TRACES", "SIGNOZ_API_KEY", "SIGNOZ_MCP_BIN"]

needs_private = pytest.mark.skipif(not (PRIVATE / ".git").exists(), reason="the private submodule is not initialised")


def _guard(root: Path, private: Path | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, str(GUARD), "--root", str(root)]
    if private:
        args += ["--private", str(private)]
    return subprocess.run(args, capture_output=True, text=True)


@needs_private
def test_the_guard_passes_on_this_tree():
    r = _guard(ROOT)
    assert r.returncode == 0, r.stdout


def _planted_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "private").mkdir()
    (repo / "private" / "public_guard.txt").write_text("# test patterns\nForbiddenCorpName\n")
    (repo / "private" / ".env").write_text("SOME_API_KEY=s3cr3t-value-123456\nPLAIN=not-a-secret-value\n")
    (repo / ".gitignore").write_text("private/\n")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    return repo


@pytest.mark.parametrize("rel, text, rule", [
    ("notes.md", "made by ForbiddenCorpName\n", "public_guard.txt"),
    ("config/.env", "A=b\n", ".env file"),
    ("paths.md", "see " + "/" + "Users" + "/someone/project\n", "home-folder path"),
    ("obs.md", "SIGNOZ_" + "API_KEY=abc\n", "SIGNOZ_"),
    ("leak.py", "token = 's3cr3t-" + "value-123456'\n", "the value of SOME_API_KEY"),
])
def test_the_guard_fails_on_planted_content_without_printing_a_secret(tmp_path, rel, text, rule):
    repo = _planted_repo(tmp_path, {"clean.md": "nothing here\n", rel: text})
    r = _guard(repo)
    assert r.returncode == 1
    assert rule in r.stdout
    assert "s3cr3t" not in r.stdout
    assert "clean.md" not in r.stdout


def test_the_guard_passes_a_clean_planted_repo(tmp_path):
    repo = _planted_repo(tmp_path, {"clean.md": "SIGNOZ_API_KEY=<from private/.env>\nPLAIN is fine\n"})
    assert _guard(repo).returncode == 0


@needs_private
def test_private_env_has_the_eleven_keys_and_the_two_secrets():
    # the values are the coding harness's own; it leaves RETENTION_TRACES empty, so only the secrets must be set
    values = {}
    for line in (PRIVATE / ".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    assert sorted(values) == sorted(ENV_KEYS)
    assert values["SIGNOZ_JWT_SECRET"] and values["SIGNOZ_API_KEY"]
    assert sum(1 for k in ENV_KEYS if values[k]) >= 10


@needs_private
def test_private_folder_content():
    agents = (PRIVATE / "agents.md").read_text()
    assert re.search(r"committed and pushed", agents)
    assert (PRIVATE / "README.md").is_file() and "## Structure" in (PRIVATE / "README.md").read_text()
    projects = sorted(p.name for p in (PRIVATE / "agentmds").iterdir() if (p / "AGENTS.md").is_file())
    assert "AgentHub" in projects
    assert all((PRIVATE / "skills" / "projects" / p).is_dir() for p in projects)
    assert (PRIVATE / "harness.yaml").is_file() and (PRIVATE / "public_guard.txt").is_file()


@needs_private
def test_the_dashboards_of_the_orchestrators_spans_read_only_attributes_it_sends():
    # Constraint: AC16, the part a machine without SigNoz can check: the three dashboards over the orchestrator's
    #             spans are dashboard files of the same shape as the existing ones, and every `harness.*` attribute
    #             they name is one run_telemetry sends.
    # Input: dashboards 01 and 06 to 08 of the private folder; run_telemetry.SPAN_ATTRIBUTES
    # Expected output: each new file parses, has the top-level keys of 01 and only traces queries filtered on the
    #                  orchestrator's service name; the attributes they name are a subset of SPAN_ATTRIBUTES
    import json

    from harness.run_telemetry import SPAN_ATTRIBUTES

    folder = PRIVATE / "claude_bridge" / "signoz" / "dashboards"
    keys = set(json.loads((folder / "01-cost-per-run.json").read_text()))
    for name in ("06-wall-clock-per-step.json", "07-agent-vs-human-wait.json", "08-cost-from-state.json"):
        text = (folder / name).read_text()
        board = json.loads(text)
        assert set(board) == keys, name
        queries = [q for w in board["widgets"] for q in w["query"]["builder"]["queryData"]]
        assert queries and all(q["dataSource"] == "traces" for q in queries), name
        assert all("service.name = 'agenthub-harness'" in q["filter"]["expression"] for q in queries), name
        assert set(re.findall(r"harness\.[a-z_]+", text)) <= SPAN_ATTRIBUTES, name


def test_the_submodule_url_names_no_account():
    text = (ROOT / ".gitmodules").read_text()
    assert "url = ../AgentHub-private.git" in text


def test_the_private_folder_follows_the_latest_main_of_its_repository():
    # Constraint: a clone gets the private folder at the latest main, never at the commit this repo records
    # Input: .gitmodules, and the clone command and the deploy script of the repo
    # Expected output: the submodule names branch main and is not reported as modified; the clone command
    #                  and the deploy's first fetch both take the remote branch
    settings = subprocess.run(
        ["git", "config", "-f", str(ROOT / ".gitmodules"), "--get-regexp", r"^submodule\.private\."],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()
    assert "submodule.private.branch main" in settings
    assert "submodule.private.ignore all" in settings
    readme = (ROOT / "README.md").read_text()
    assert "git clone --recurse-submodules --remote-submodules " in readme
    assert "git submodule update --init --remote" in readme
    deploy = (ROOT / "deploy" / "deploy_app.sh").read_text()
    assert "git submodule update --quiet --init --remote private" in deploy
    assert 'git -C private pull --quiet --ff-only origin "$PRIVATE_BRANCH"' in deploy
