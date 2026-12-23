"""Keep the fixture evaluation and the measured performance evidence honestly labeled."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_fixture_evaluation_labels_latency_as_corpus_inputs() -> None:
    report = json.loads((ROOT / "reports/evaluation.json").read_text(encoding="utf-8"))
    metrics = report["metrics"]
    markdown = (ROOT / "reports/evaluation.md").read_text(encoding="utf-8")
    prose = " ".join(markdown.split())

    assert "p50_corpus_latency_ms" in metrics
    assert "p95_corpus_latency_ms" in metrics
    assert "p50_latency_ms" not in metrics
    assert "p95_latency_ms" not in metrics
    assert "p95_corpus_latency_ms" in report["thresholds"]
    assert "| Metric | Measured |" not in markdown
    assert "corpus inputs, not measurements" in prose
    assert "[`performance.md`](performance.md)" in markdown


def test_measured_performance_report_records_latency_and_peak_rss() -> None:
    report = json.loads((ROOT / "reports/performance.json").read_text(encoding="utf-8"))
    markdown = (ROOT / "reports/performance.md").read_text(encoding="utf-8")
    metrics = report["metrics"]

    assert report["schema_version"] == "performance-benchmark.v1"
    assert report["mode"] == "in-process-asgi-measured"
    assert report["path"] == "POST /v1/context:retrieve"
    assert report["status"] == "PASS"
    for name in ("p50_latency_ms", "p95_latency_ms", "p99_latency_ms", "peak_rss_mb"):
        assert name in metrics
        assert metrics[name] > 0
    assert metrics["p95_latency_ms"] <= report["budgets"]["p95_latency_ms"]
    assert metrics["p99_latency_ms"] <= report["budgets"]["p99_latency_ms"]
    assert metrics["peak_rss_mb"] <= report["budgets"]["peak_rss_mb"]
    assert "These are real measurements" in markdown
    assert "peak RSS" in markdown
