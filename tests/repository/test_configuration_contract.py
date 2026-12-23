"""Runtime settings stay discoverable and the local full check mirrors CI."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from agentic_context_service.config.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
OTEL_ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"
ENV_KEY = re.compile(r"^#?\s*([A-Z][A-Z0-9_]+)=", re.MULTILINE)


def _documented_keys() -> set[str]:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    return set(ENV_KEY.findall(text))


def _expected_keys() -> set[str]:
    expected = {OTEL_ENDPOINT}
    for name, field in Settings.model_fields.items():
        alias = field.validation_alias
        expected.add(alias if isinstance(alias, str) else f"ACS_{name.upper()}")
    return expected


def test_env_example_documents_every_setting_with_its_safe_default() -> None:
    expected = _expected_keys()
    documented = _documented_keys()

    missing = sorted(expected - documented)
    unknown = sorted(documented - expected)
    assert not missing, f"missing from .env.example: {missing}"
    assert not unknown, f"unknown in .env.example: {unknown}"
    assert "ACS_SHOWCASE_DATABASE_DSN" in documented
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in documented


def test_architecture_links_every_setting() -> None:
    architecture = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    missing = sorted(key for key in _expected_keys() if key not in architecture)

    assert not missing, f"missing from the architecture configuration table: {missing}"


def test_verify_and_verify_ci_cover_the_ci_checks() -> None:
    tasks = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["poe"][
        "tasks"
    ]

    assert "contracts" in tasks["verify"]
    assert tasks["verify-ci"] == ["verify", "opa-test", "opa-parity", "opensearch-test"]
    assert tasks["opa-test"] == "python -m scripts.opa_gate opa-test"
    assert tasks["opa-parity"] == "python -m scripts.opa_gate opa-parity"
    assert tasks["opensearch-test"] == "python -m scripts.opensearch_gate"
