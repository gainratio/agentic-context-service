"""The measured query-path benchmark runs in the gate and enforces its budgets."""

from __future__ import annotations

import json
import subprocess
import sys
from importlib import import_module
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.performance
def test_real_query_path_stays_within_latency_and_memory_budgets(tmp_path: Path) -> None:
    # Given: the corpus is replayed through the real FastAPI/HMAC/policy path in a child process.
    result = subprocess.run(  # nosec B603 - fixed interpreter and repository module
        [
            sys.executable,
            "-m",
            "scripts.benchmark",
            "--iterations",
            "20",
            "--warmup",
            "2",
            "--output-dir",
            str(tmp_path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    # Then: every request passed and the measured p95, p99, and peak RSS stay under budget.
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"
    report = json.loads((tmp_path / "performance.json").read_text(encoding="utf-8"))
    metrics = report["metrics"]
    budgets = report["budgets"]
    assert report["status"] == "PASS"
    assert report["failed_budgets"] == []
    assert report["measured_requests"] == 60
    assert metrics["p50_latency_ms"] <= metrics["p95_latency_ms"]
    assert metrics["p95_latency_ms"] <= metrics["p99_latency_ms"]
    assert metrics["p95_latency_ms"] <= budgets["p95_latency_ms"]
    assert metrics["p99_latency_ms"] <= budgets["p99_latency_ms"]
    assert metrics["peak_rss_mb"] <= budgets["peak_rss_mb"]


@pytest.mark.performance
def test_committed_performance_report_is_green_within_its_budgets() -> None:
    report = json.loads((ROOT / "reports/performance.json").read_text(encoding="utf-8"))
    metrics = report["metrics"]
    budgets = report["budgets"]

    assert report["schema_version"] == "performance-benchmark.v1"
    assert report["status"] == "PASS"
    assert report["failed_budgets"] == []
    assert report["measured_requests"] == report["queries_per_iteration"] * report["iterations"]
    for name in ("p50_latency_ms", "p95_latency_ms", "p99_latency_ms"):
        assert metrics[name] > 0
    assert metrics["p95_latency_ms"] <= budgets["p95_latency_ms"]
    assert metrics["p99_latency_ms"] <= budgets["p99_latency_ms"]
    assert 0 < metrics["peak_rss_mb"] <= budgets["peak_rss_mb"]


@pytest.mark.performance
def test_committed_production_stack_report_is_green_within_its_budgets() -> None:
    report = json.loads((ROOT / "reports/performance-stack.json").read_text(encoding="utf-8"))
    metrics = report["metrics"]
    budgets = report["budgets"]

    assert report["schema_version"] == "performance-stack-benchmark.v1"
    assert report["mode"] == "live-stack-tcp-measured"
    assert report["status"] == "PASS"
    assert report["failed_budgets"] == []
    assert report["measured_requests"] == report["queries_per_iteration"] * report["iterations"]
    assert report["measured_requests"] >= 100
    assert "real OPA" in report["composition"]
    assert "real OpenSearch" in report["composition"]
    assert "CdcNormalizer" in report["composition"]
    assert "not a production SLO claim" in report["scope"]
    assert metrics["p50_latency_ms"] <= metrics["p95_latency_ms"] <= metrics["p99_latency_ms"]
    assert metrics["p95_latency_ms"] <= budgets["p95_latency_ms"]
    assert metrics["p99_latency_ms"] <= budgets["p99_latency_ms"]
    assert (
        metrics["throughput_requests_per_second"] >= (budgets["min_throughput_requests_per_second"])
    )
    assert 0 < metrics["api_peak_rss_mb"] <= budgets["api_peak_rss_mb"]


def test_the_report_says_how_busy_the_machine_was(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(ROOT)
    benchmark = import_module("scripts.benchmark_stack")
    monkeypatch.setattr("os.getloadavg", lambda: (59.47, 30.0, 10.0))
    monkeypatch.setattr("os.cpu_count", lambda: 18)
    options = benchmark.BenchmarkOptions(
        iterations=1, warmup=0, concurrency=1, documents=1, embedder="any", embedding_model="any"
    )

    report = benchmark._report([0.1], wall_seconds=1, api_peak_rss_mb=1, options=options)

    assert report["environment"]["load_average"] == 59.5
    assert "- Machine load: 59.5 on 18 cores" in benchmark._markdown(report)


def test_a_search_that_finds_nothing_is_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(ROOT)
    benchmark = import_module("scripts.benchmark_stack")

    with pytest.raises(benchmark.BenchmarkStackError, match="found nothing"):
        benchmark._validate(httpx.Response(200, json={"results": []}))
