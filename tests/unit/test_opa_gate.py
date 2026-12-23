"""The local OPA checks use the same pinned image as the Compose and Dagger gates."""

from __future__ import annotations

import importlib.util
import re
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/opa_gate.py"
MULTI_ARCH_OPA = re.compile(r"openpolicyagent/opa:\d+\.\d+\.\d+-static@sha256:[0-9a-f]{64}")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("acs_local_opa_gate", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load the local OPA gate")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate = _load()


def test_local_checks_use_the_multi_arch_compose_pin() -> None:
    image = gate.compose_opa_image()

    assert MULTI_ARCH_OPA.fullmatch(image)
    assert "openpolicyagent/opa" in image


def test_missing_docker_is_an_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate.shutil, "which", lambda _name: None)

    with pytest.raises(gate.LocalOpaGateError, match="docker is not on PATH"):
        gate._docker()


def test_published_port_parses_docker_port_output(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert argv[1:] == ["port", "acs-opa-parity-test", "8181/tcp"]
        return subprocess.CompletedProcess(argv, 0, stdout="127.0.0.1:49231\n", stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)

    assert gate._published_port("docker", "acs-opa-parity-test") == "49231"
