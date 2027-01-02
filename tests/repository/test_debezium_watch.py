"""Run the Docker stack's own commands that watch Debezium, with stand-ins for curl and sleep."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
SERVICES = yaml.safe_load((ROOT / "deploy/compose/docker-compose.yml").read_text())["services"]
ONE_ROUND = '[ "$(wc -l < "$0.calls")" -eq 1 ]'  # `sleep` fails the second time, so the loop ends.
# The curl image has the small tools of BusyBox. Its grep knows -q, but no --quiet.
BUSYBOX_GREP = f'case $1 in --*) exit 2 ;; esac; exec {shutil.which("grep")} "$@"'


@dataclass(frozen=True, slots=True)
class Shell:
    """A folder with programs that note how they were called, and then do what a test needs."""

    folder: Path

    def run(self, command: str, **programs: str) -> subprocess.CompletedProcess[str]:
        for name, script in programs.items():
            program = self.folder / name
            program.write_text(f'#!/bin/sh\necho "$*" >> "$0.calls"\n{script}\n')
            program.chmod(0o755)
        path = f"{self.folder}:{os.environ['PATH']}"
        # In a compose file $$ stands for $.
        argv = ["/bin/sh", "-c", command.replace("$$", "$")]
        return subprocess.run(argv, env={"PATH": path}, check=False, capture_output=True, text=True)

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
    assert (shell.run(command, curl=curl).returncode == 0) is healthy


def _connect(**states: str) -> str:
    """Answer as Kafka Connect does when its connectors have a task in these states."""
    names = ",".join(f'"{name}"' for name in states)
    answers = [
        f"*/{name}/status) echo '{_status('RUNNING', state)}' ;;" for name, state in states.items()
    ]
    return f"case $* in */connectors) echo '[{names}]' ;; {' '.join(answers)} esac"


def _started_again(shell: Shell) -> set[str]:
    restart = r"--request POST http://debezium:8083/connectors/([\w-]+)/restart\?(.*)"
    found = [match for call in shell.calls("curl") if (match := re.search(restart, call))]
    assert {match[2] for match in found} <= {"includeTasks=true&onlyFailed=true"}
    return {match[1] for match in found}


def test_every_connector_that_has_failed_is_started_again_and_no_other(shell: Shell) -> None:
    command = SERVICES["debezium-restart"]["command"][-1]
    curl = _connect(retail="FAILED", fulfillment="RUNNING", added_by_you="FAILED")

    shell.run(command, curl=curl, sleep=ONE_ROUND, grep=BUSYBOX_GREP)

    assert _started_again(shell) == {"retail", "added_by_you"}
    assert shell.calls("sleep") == ["30", "30"]


def test_the_watching_service_comes_back_with_debezium_after_a_computer_restart() -> None:
    assert SERVICES["debezium-restart"]["restart"] == SERVICES["debezium"]["restart"]


def test_a_corrected_connector_can_be_registered_while_debezium_is_not_healthy() -> None:
    # A wrong setting makes the task fail. Only registering the corrected file ends that.
    first, second = SERVICES["debezium-init"], SERVICES["fulfillment-debezium-init"]

    assert first["depends_on"] == {"debezium": {"condition": "service_started"}}
    assert "--retry-all-errors" in first["command"][-1]
    assert second["depends_on"] == {
        "debezium-init": {"condition": "service_completed_successfully"}
    }


@pytest.mark.parametrize("service", ["debezium-init", "fulfillment-debezium-init"])
def test_the_log_says_why_kafka_connect_refused_a_connector(service: str, shell: Shell) -> None:
    command = SERVICES[service]["command"][-1]
    refuse = "case $* in *PUT*) printf 400 ;; esac"

    done = shell.run(command, curl=refuse, cat="printf 'wrong password'")

    assert done.returncode == 1
    # Kafka Connect's answer has no line break, and Docker Compose leaves such a last line out.
    assert done.stdout == "wrong password\n"
