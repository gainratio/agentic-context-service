"""Security docs name the supported release and record the CPU-torch audit limitation."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_security_policy_names_the_current_release_and_stale_tag() -> None:
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")

    assert "v0.1.1" in text
    assert "v0.1.0" in text
    assert "stale" in text
    assert "transformers" in text
    assert "wcmatch" in text


def test_security_policy_records_the_cpu_torch_pip_audit_limitation() -> None:
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")

    assert "pip-audit" in text
    assert "torch" in text
    assert "+cpu" in text
    assert "skipped" in text
    assert "do not add a blanket ignore" in text
