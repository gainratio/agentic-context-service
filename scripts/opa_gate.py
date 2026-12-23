"""Run the OPA checks Dagger runs, against the same pinned Compose image.

Dagger starts the OPA image and runs the Rego test suite plus the 11,520-input parity suite.
This script uses local Docker to run the same image and the same checks, so `make gate` can
mirror the full CI gate on a developer machine.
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
PARITY_TEST: Final = ROOT / "tests/integration/test_policy_parity.py"
POLICIES: Final = ROOT / "policies"
READY_TIMEOUT_SECONDS: Final = 30.0
POLL_SECONDS: Final = 0.25
CONTAINER_PORT: Final = "8181/tcp"


class LocalOpaGateError(RuntimeError):
    """The local OPA gate cannot start or complete."""


def compose_opa_image() -> str:
    """Return the OPA image Compose, Dagger, and this gate all use."""
    document: Any = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise LocalOpaGateError(f"{COMPOSE} is not a Compose mapping")
    services = document.get("services")
    if not isinstance(services, dict):
        raise LocalOpaGateError(f"{COMPOSE} has no services mapping")
    opa = services.get("opa")
    if not isinstance(opa, dict) or not isinstance(opa.get("image"), str):
        raise LocalOpaGateError(f"{COMPOSE} has no OPA image")
    return str(opa["image"])


def _docker() -> str:
    executable = shutil.which("docker")
    if executable is None:
        raise LocalOpaGateError(
            "docker is not on PATH; install Docker or run the Dagger gate instead"
        )
    return executable


def _mount() -> str:
    return f"{POLICIES}:/policies:ro"


def _run(argv: Sequence[str], *, env: Mapping[str, str] | None = None) -> int:
    # Callers assemble fixed argv from the pinned image and repository check names.
    return subprocess.run(list(argv), check=False, env=env).returncode  # nosec B603


def _start_server(docker: str, image: str) -> tuple[str, str]:
    name = f"acs-opa-parity-{uuid.uuid4().hex[:12]}"
    # Fixed argv, with the image read from the repository's Compose pin.
    started = subprocess.run(  # nosec B603
        [
            docker,
            "run",
            "--rm",
            "-d",
            "--name",
            name,
            "--read-only",
            "-p",
            "127.0.0.1::8181",
            "-v",
            _mount(),
            image,
            "run",
            "--server",
            "--addr=0.0.0.0:8181",
            "/policies",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if started.returncode != 0:
        raise LocalOpaGateError(started.stderr.strip() or "could not start the OPA container")
    try:
        port = _published_port(docker, name)
        _wait_ready(port)
    except Exception:
        _stop(docker, name)
        raise
    return name, f"http://127.0.0.1:{port}"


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
        raise LocalOpaGateError(published.stderr.strip() or "OPA published no port")
    _, _, port = lines[0].rpartition(":")
    if not port.isdigit():
        raise LocalOpaGateError(f"unexpected OPA port mapping: {lines[0]!r}")
    return port


def _wait_ready(port: str) -> None:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            # Localhost health endpoint created by this script's own container.
            with urlopen(  # nosec B310
                f"http://127.0.0.1:{port}/health", timeout=1
            ) as response:
                if response.status == HTTPStatus.OK:
                    return
        except (URLError, OSError):
            time.sleep(POLL_SECONDS)
    raise LocalOpaGateError("the OPA container did not become healthy")


def _stop(docker: str, name: str) -> None:
    # Fixed argv: docker stop followed by the container name this script created.
    subprocess.run(  # nosec B603
        [docker, "stop", name], capture_output=True, text=True, check=False
    )


def run_opa_test(docker: str, image: str) -> int:
    print(f"Running opa test with {image}", flush=True)
    return _run([docker, "run", "--rm", "-v", _mount(), image, "test", "/policies", "-v"])


def run_opa_parity(docker: str, image: str) -> int:
    name, url = _start_server(docker, image)
    print(f"Running the parity suite against {url}", flush=True)
    try:
        env = {**os.environ, "ACS_OPA_PARITY_URL": url}
        return _run(
            [
                sys.executable,
                "-m",
                "pytest",
                str(PARITY_TEST),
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
    parser.add_argument("check", choices=("opa-test", "opa-parity"))
    args = parser.parse_args(argv)
    try:
        docker = _docker()
        image = compose_opa_image()
        if args.check == "opa-test":
            return run_opa_test(docker, image)
        return run_opa_parity(docker, image)
    except LocalOpaGateError as error:
        print(f"local OPA gate: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
