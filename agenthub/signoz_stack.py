"""Start and stop a local SigNoz stack (docker compose) for the Claude bridge.

The harness copy never starts a collector: `harness/observability.py` only probes one. A harness
driven from a Claude Code session on the human's own computer has nobody else to start it, so the
Claude bridge does, with this module. The web app never imports it.

The stack folder holds `docker-compose.yml` and the files it mounts, and nothing that changes at
run time: the compose file binds its databases under `SIGNOZ_DATA_DIR`, which this module sets to
its data folder, and takes its ports, image tags and secrets from the env file this module names.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import time
from pathlib import Path

from harness.observability import Observability

# the bind-mounted data folders of the stack; compose would create them owned by root
DATA_FOLDERS = ("clickhouse", "zookeeper", "sqlite")


class SignozStack:
    docker_start_wait_s = 60
    port_wait_s = 90
    poll_s = 3.0

    def __init__(
        self,
        stack_dir: Path,
        obs: Observability,
        docker: str = "docker",
        data_dir: Path | None = None,
        env_file: Path | None = None,
    ):
        self.dir = stack_dir
        self.compose_file = stack_dir / "docker-compose.yml"
        self.data_dir = data_dir or stack_dir / "data"
        self.env_file = env_file  # None or missing: compose reads the `.env` next to the compose file
        self.obs = obs
        self.docker = docker

    def is_up(self) -> bool:
        return self.obs.collector_up() and self.obs.ui_up()

    def ensure_up(self) -> str | None:
        """Bring the stack up when it is down. None when the collector answers, else why it does not."""
        if self.is_up():
            return None
        if not self.compose_file.is_file():
            return f"no docker-compose.yml in {self.dir}"
        problem = self._start_docker()
        if problem:
            return problem
        for name in DATA_FOLDERS:
            (self.data_dir / name).mkdir(parents=True, exist_ok=True)
        print("signoz: docker compose up -d …", flush=True)
        up = self._compose("up", "-d")
        if up.returncode != 0:
            return f"docker compose up failed: {(up.stderr or up.stdout).strip()[-400:]}"
        if not self._wait(self.obs.collector_up):
            return f"the collector on port {self.obs.collector_port} did not answer within {self.port_wait_s}s"
        self._wait(self.obs.ui_up)  # the UI answers after the collector; telemetry does not need it
        return None

    def down(self) -> str | None:
        """Stop the containers; their data stays in the data folder. None when done, else why not."""
        if not self.compose_file.is_file():
            return f"no docker-compose.yml in {self.dir}"
        problem = self._docker_problem()
        if problem:
            return problem
        print("signoz: docker compose down (data kept)", flush=True)
        down = self._compose("down")
        if down.returncode != 0:
            return f"docker compose down failed: {(down.stderr or down.stdout).strip()[-400:]}"
        return None

    def _docker_problem(self) -> str | None:
        if not shutil.which(self.docker):
            return "docker is not installed"
        try:
            info = subprocess.run([self.docker, "info"], capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            return "docker info timed out"
        return None if info.returncode == 0 else "Docker is not running"

    def _start_docker(self) -> str | None:
        problem = self._docker_problem()
        if problem != "Docker is not running" or platform.system() != "Darwin":
            return problem
        print("signoz: starting Docker Desktop …", flush=True)
        subprocess.run(["open", "-a", "Docker"], check=False)
        self._wait(lambda: self._docker_problem() is None, self.docker_start_wait_s)
        return self._docker_problem()

    def _compose(self, *args: str) -> subprocess.CompletedProcess:
        cmd = [self.docker, "compose", "-f", str(self.compose_file)]
        if self.env_file and self.env_file.is_file():
            cmd += ["--env-file", str(self.env_file)]
        env = {**os.environ, "SIGNOZ_DATA_DIR": str(self.data_dir)}
        return subprocess.run([*cmd, *args], cwd=self.dir, env=env, capture_output=True, text=True, check=False)

    def _wait(self, answered, wait_s: float | None = None) -> bool:
        deadline = time.monotonic() + (self.port_wait_s if wait_s is None else wait_s)
        while not answered():
            if time.monotonic() >= deadline:
                return False
            time.sleep(self.poll_s)
        return True
