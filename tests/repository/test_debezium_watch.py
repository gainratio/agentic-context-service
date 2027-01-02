"""Run the Docker stack's own commands that watch Debezium, with stand-ins for curl and sleep."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
SERVICES = yaml.safe_load((ROOT / "deploy/compose/docker-compose.yml").read_text())["services"]
REGISTERING = [name for name in SERVICES if name.endswith("debezium-init")]
ONE_ROUND = '[ "$(wc -l < "$0.calls")" -eq 1 ]'  # `sleep` fails the second time, so the loop ends.


@dataclass(frozen=True, slots=True)
class Shell:
    """A folder with programs that note how they were called, and then do what a test needs."""

    folder: Path

    def run(self, command: str, **programs: str) -> bool:
        for name, script in programs.items():
            program = self.folder / name
            program.write_text(f'#!/bin/sh\necho "$*" >> "$0.calls"\n{script}\n')
            program.chmod(0o755)
        path = f"{self.folder}:{os.environ['PATH']}"
        # In a compose file $$ stands for $.
        argv = ["/bin/sh", "-c", command.replace("$$", "$")]
        return subprocess.run(argv, env={"PATH": path}, check=False).returncode == 0

    def calls(self, name: str) -> list[str]:
        return (self.folder / f"{name}.calls").read_text().splitlines()


@pytest.fixture
def shell(tmp_path: Path) -> Shell:
    return Shell(tmp_path)


def _status(connector: str, task: str) -> str:
    """Answer as Kafka Connect 4.0 does when it is asked for the state of a connector."""
    return (
        f'{{"name":"any","connector":{{"state":"{connector}","worker_id":"172.19.0.5:8083"}},'
        f'"tasks":[{{"id":0,"state":"{task}","worker_id":"172.19.0.5:8083"}}],"type":"source"}}'
    )


@pytest.mark.parametrize(
    ("curl", "healthy"),
    [
        ("echo '{}'", True),  # It has started, and no connector is registered yet.
        (f"echo '{_status('RUNNING', 'RUNNING')}'", True),
        (f"echo '{_status('RUNNING', 'FAILED')}'", False),
        (f"echo '{_status('FAILED', 'RUNNING')}'", False),
        ("exit 7", False),  # It doesn't answer.
    ],
)
def test_docker_calls_debezium_healthy_only_while_nothing_has_failed(
    curl: str, healthy: bool, shell: Shell
) -> None:
    kind, command = SERVICES["debezium"]["healthcheck"]["test"]

    assert kind == "CMD-SHELL"
    assert shell.run(command, curl=curl) is healthy


def _registered() -> set[str]:
    commands = " ".join(SERVICES[name]["command"][-1] for name in REGISTERING)
    return set(re.findall(r"/connectors/([\w-]+)/config", commands))


def _watch(shell: Shell, curl: str) -> set[str]:
    """Let the watching service look once, and return the connectors it started again."""
    shell.run(SERVICES["debezium-restart"]["command"][-1], curl=curl, sleep=ONE_ROUND)
    restart = r"--request POST http://debezium:8083/connectors/([\w-]+)/restart\?(.*)"
    found = [re.search(restart, call) for call in shell.calls("curl")]
    assert {match[2] for match in found if match} <= {"includeTasks=true&onlyFailed=true"}
    return {match[1] for match in found if match}


def test_every_connector_that_has_failed_is_started_again(shell: Shell) -> None:
    assert _watch(shell, f"echo '{_status('RUNNING', 'FAILED')}'") == _registered()
    assert shell.calls("sleep") == ["30", "30"]


def test_a_connector_that_runs_is_left_alone(shell: Shell) -> None:
    failed, runs = _status("RUNNING", "FAILED"), _status("RUNNING", "RUNNING")
    curl = f"case $* in *retail/status) echo '{failed}' ;; *) echo '{runs}' ;; esac"

    assert _watch(shell, curl) == {"agentic-context-retail"}


def test_the_watching_service_comes_back_with_debezium_after_a_computer_restart() -> None:
    assert SERVICES["debezium-restart"]["restart"] == SERVICES["debezium"]["restart"]


@pytest.mark.parametrize("name", REGISTERING)
def test_a_corrected_connector_can_be_registered_while_debezium_is_not_healthy(name: str) -> None:
    # A wrong setting makes the task fail. Only registering the corrected file ends that.
    assert SERVICES[name]["depends_on"] == {"debezium": {"condition": "service_started"}}
    assert "--retry-all-errors" in SERVICES[name]["command"][-1]
