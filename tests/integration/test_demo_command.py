"""Smoke test the demo command as a user runs it: a real process on a real port."""

from __future__ import annotations

import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).parents[2]
STARTUP_SECONDS = 20
STOP_SECONDS = 10


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _wait_until_live(base_url: str, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + STARTUP_SECONDS
    while time.monotonic() < deadline and process.poll() is None:
        try:
            if httpx.get(f"{base_url}/health/live").status_code == 200:
                return
        except httpx.TransportError:
            time.sleep(0.2)
    raise AssertionError("the demo server did not start")


@contextmanager
def _running_demo() -> Iterator[tuple[str, subprocess.Popen[bytes]]]:
    port = _free_port()
    command = [sys.executable, "-m", "agentic_context_service.demo"]
    arguments = [*command, "--no-browser", "--port", str(port)]
    base_url = f"http://127.0.0.1:{port}"
    with subprocess.Popen(arguments, cwd=ROOT, stderr=subprocess.PIPE) as process:
        try:
            _wait_until_live(base_url, process)
            yield base_url, process
        finally:
            process.terminate()
            process.wait(timeout=STOP_SECONDS)


@pytest.mark.integration
def test_should_serve_the_page_and_answer_when_the_demo_command_runs() -> None:
    # Given / When
    with _running_demo() as (demo_url, _):
        page = httpx.get(f"{demo_url}/demo/")
        answer = httpx.post(
            f"{demo_url}/demo/api/ask",
            json={
                "assistant": "pricing-assistant",
                "question": "What is the discount limit for NS-100?",
                "corpora": ["pricing", "product", "approved-decisions"],
            },
        ).json()

    # Then
    assert page.status_code == 200
    assert "Offline demo" in page.text
    assert answer["response"]["status"] == 200
    assert answer["response"]["body"]["results"][0]["citation"]["record_id"] == "NS-100"


@pytest.mark.integration
def test_should_stop_without_an_error_when_ctrl_c_is_pressed() -> None:
    # Given
    with _running_demo() as (_, process):
        # When
        process.send_signal(signal.SIGINT)
        _, errors = process.communicate(timeout=STOP_SECONDS)

    # Then
    assert process.returncode == 0
    assert b"Traceback" not in errors
