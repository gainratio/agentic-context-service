"""Run the real-OpenSearch proofs against the same pinned Compose image Dagger uses.

Dagger starts the OpenSearch image and runs the CDC/tombstone and backup/restore
integration proofs against it. This script starts that image with local Docker and runs
the same tests, so `make verify-ci` mirrors the container-backed CI gate on a developer
machine.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess  # nosec B404
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from http import HTTPStatus
from pathlib import Path
from typing import Any, Final
from urllib.error import URLError
from urllib.request import urlopen

import yaml

ROOT: Final = Path(__file__).resolve().parents[1]
COMPOSE: Final = ROOT / "deploy/compose/docker-compose.yml"
TESTS: Final = (
    ROOT / "tests/integration/test_real_opensearch.py",
    ROOT / "tests/integration/test_backup_restore.py",
)
READY_TIMEOUT_SECONDS: Final = 180.0
POLL_SECONDS: Final = 0.5
CONTAINER_PORT: Final = "9200/tcp"
# Fixed OpenSearch single-node settings for this throwaway local container. It carries only
# the test's unique random prefix and is stopped by this script.
CONTAINER_ENV: Final = (
    "discovery.type=single-node",
    "DISABLE_SECURITY_PLUGIN=true",
    "OPENSEARCH_JAVA_OPTS=-Xms512m -Xmx512m",
)


class LocalOpenSearchGateError(RuntimeError):
    """The local OpenSearch gate cannot start or complete."""


def compose_opensearch_image() -> str:
    """Return the OpenSearch image Compose, Dagger, and this gate all use."""
    document: Any = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise LocalOpenSearchGateError(f"{COMPOSE} is not a Compose mapping")
    services = document.get("services")
    if not isinstance(services, dict):
        raise LocalOpenSearchGateError(f"{COMPOSE} has no services mapping")
    opensearch = services.get("opensearch")
    if not isinstance(opensearch, dict) or not isinstance(opensearch.get("image"), str):
        raise LocalOpenSearchGateError(f"{COMPOSE} has no OpenSearch image")
    return str(opensearch["image"])


def _docker() -> str:
    executable = shutil.which("docker")
    if executable is None:
        raise LocalOpenSearchGateError(
            "docker is not on PATH; install Docker or run the Dagger gate instead"
        )
    return executable


def _run(argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> int:
    # Callers assemble fixed argv from the pinned image and repository test paths.
    return subprocess.run(list(argv), check=False, env=env).returncode  # nosec B603


def _start(docker: str, image: str) -> tuple[str, str]:
    name = f"acs-opensearch-it-{uuid.uuid4().hex[:12]}"
    # Fixed argv, with the image read from the repository's Compose pin.
    started = subprocess.run(  # nosec B603
        _start_argv(docker, name, image),
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        raise LocalOpenSearchGateError(started.stderr.strip() or "could not start OpenSearch")
    try:
        port = _published_port(docker, name)
        _wait_ready(port)
    except Exception:
        _stop(docker, name)
        raise
    return name, f"http://127.0.0.1:{port}"


def _start_argv(docker: str, name: str, image: str) -> list[str]:
    argv = [docker, "run", "--rm", "-d", "--name", name, "-p", "127.0.0.1::9200"]
    for setting in CONTAINER_ENV:
        argv.extend(["-e", setting])
    argv.append(image)
    return argv


def _published_port(docker: str, name: str) -> str:
    # Fixed argv: docker port followed by the container name this script created.
    published = subprocess.run(  # nosec B603
        [docker, "port", name, CONTAINER_PORT],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = published.stdout.strip().splitlines()
    if published.returncode != 0 or not lines:
        raise LocalOpenSearchGateError(published.stderr.strip() or "OpenSearch published no port")
    _, _, port = lines[0].rpartition(":")
    if not port.isdigit():
        raise LocalOpenSearchGateError(f"unexpected OpenSearch port mapping: {lines[0]!r}")
    return port


def _wait_ready(port: str) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    health = f"http://127.0.0.1:{port}/_cluster/health?wait_for_status=yellow&timeout=5s"
    while time.monotonic() < deadline:
        try:
            # Localhost health endpoint created by this script's own container.
            with urlopen(health, timeout=6) as response:  # nosec B310
                if response.status == HTTPStatus.OK:
                    return
        except (URLError, OSError):
            time.sleep(POLL_SECONDS)
    raise LocalOpenSearchGateError("the OpenSearch container did not become healthy")


def _stop(docker: str, name: str) -> None:
    # Fixed argv: docker stop followed by the container name this script created.
    subprocess.run(  # nosec B603
        [docker, "stop", name], capture_output=True, text=True, check=False
    )


def run_real_opensearch(docker: str, image: str) -> int:
    name, url = _start(docker, image)
    print(f"Running the real-OpenSearch proofs against {url}", flush=True)
    try:
        env = {**os.environ, "ACS_TEST_OPENSEARCH_URL": url}
        return _run(
            [
                sys.executable,
                "-m",
                "pytest",
                *map(str, TESTS),
                "-m",
                "integration",
                "--force-enable-socket",
            ],
            env=env,
        )
    finally:
        _stop(docker, name)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        docker = _docker()
        image = compose_opensearch_image()
        return run_real_opensearch(docker, image)
    except LocalOpenSearchGateError as error:
        print(f"local OpenSearch gate: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
