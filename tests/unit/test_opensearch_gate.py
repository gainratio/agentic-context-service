"""The local real-OpenSearch gate uses the same pinned image as Compose and Dagger."""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/opensearch_gate.py"
MULTI_ARCH_OPENSEARCH = re.compile(
    r"opensearchproject/opensearch:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}"
)


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("acs_local_opensearch_gate", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load the local OpenSearch gate")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load()


def test_local_checks_use_the_multi_arch_compose_pin() -> None:
    image = gate.compose_opensearch_image()

    assert MULTI_ARCH_OPENSEARCH.fullmatch(image)
    assert "opensearchproject/opensearch" in image


def test_missing_docker_is_an_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda _name: None)

    with pytest.raises(gate.LocalOpenSearchGateError, match="docker is not on PATH"):
        gate._docker()


def test_published_port_parses_docker_port_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[1:] == ["port", "acs-opensearch-it-test", "9200/tcp"]
        return subprocess.CompletedProcess(argv, 0, stdout="127.0.0.1:49231\n", stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)

    assert gate._published_port("docker", "acs-opensearch-it-test") == "49231"
