"""Measure the real request path and record latency and peak-memory evidence.

The offline demo composes the production FastAPI app, HMAC request verification, and policy
enforcement with StaticPolicy and InMemorySearchStore. This script sends every query in the
checked-in evaluation corpus through the signed ``POST /v1/context:retrieve`` route for several
iterations, then records wall-clock latency and the benchmark process's peak RSS. Unlike the
fixture evaluation, these numbers are measurements of code that ran.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import resource
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from time import perf_counter_ns
from typing import Any, Final

import httpx

from agentic_context_service.demo.app import create_demo_app, retrieve_body, signed_headers
from agentic_context_service.demo.scenario import ASSISTANTS, Assistant
from scripts.evaluate import Corpus, QueryCase

ROOT: Final = Path(__file__).resolve().parents[1]
CORPUS_PATH: Final = ROOT / "examples/retail-pricing/evaluation-corpus.json"
POLICY_PATH: Final = ROOT / "policies/context/data.json"
REPORT_JSON: Final = "performance.json"
REPORT_MARKDOWN: Final = "performance.md"
RETRIEVE_PATH: Final = "/v1/context:retrieve"
SCHEMA_VERSION: Final = "performance-benchmark.v1"
DEFAULT_ITERATIONS: Final = 100
DEFAULT_WARMUP: Final = 5
P95_BUDGET_MS: Final = 100.0
P99_BUDGET_MS: Final = 250.0
PEAK_RSS_BUDGET_MB: Final = 256.0


def _percentile(values: Sequence[float], proportion: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * proportion
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _peak_rss_mb() -> float:
    """Return this process's peak resident set size in MiB."""
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB; macOS reports bytes.
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def _payloads(assistant: Assistant, queries: Sequence[QueryCase]) -> tuple[dict[str, Any], ...]:
    return tuple(retrieve_body(assistant, case.query, assistant.corpora) for case in queries)


def _validate(response: httpx.Response) -> None:
    if response.status_code != HTTPStatus.OK:
        raise RuntimeError(f"retrieval returned {response.status_code}: {response.text[:200]}")
    body = response.json()
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise RuntimeError("retrieval response did not match the public contract")


async def _timed_pass(
    client: httpx.AsyncClient,
    assistant: Assistant,
    payloads: Sequence[dict[str, Any]],
) -> list[float]:
    latencies: list[float] = []
    for payload in payloads:
        started = perf_counter_ns()
        response = await client.post(
            RETRIEVE_PATH,
            headers=signed_headers(assistant),
            json=payload,
        )
        latencies.append((perf_counter_ns() - started) / 1_000_000)
        _validate(response)
    return latencies


async def _measure(
    queries: Sequence[QueryCase],
    *,
    iterations: int,
    warmup: int,
) -> list[float]:
    assistant = ASSISTANTS[0]
    payloads = _payloads(assistant, queries)
    app = create_demo_app(POLICY_PATH)
    transport = httpx.ASGITransport(app=app)
    latencies: list[float] = []
    async with httpx.AsyncClient(transport=transport, base_url="http://acs.local") as client:
        for _ in range(warmup):
            await _timed_pass(client, assistant, payloads)
        for _ in range(iterations):
            latencies.extend(await _timed_pass(client, assistant, payloads))
    return latencies


def _metrics(latencies: Sequence[float]) -> dict[str, float]:
    return {
        "p50_latency_ms": round(_percentile(latencies, 0.50), 3),
        "p95_latency_ms": round(_percentile(latencies, 0.95), 3),
        "p99_latency_ms": round(_percentile(latencies, 0.99), 3),
        "max_latency_ms": round(max(latencies), 3),
        "peak_rss_mb": round(_peak_rss_mb(), 3),
    }


def _budgets() -> dict[str, float]:
    return {
        "p95_latency_ms": P95_BUDGET_MS,
        "p99_latency_ms": P99_BUDGET_MS,
        "peak_rss_mb": PEAK_RSS_BUDGET_MB,
    }


def _failed_budgets(metrics: dict[str, float], budgets: dict[str, float]) -> list[str]:
    return [name for name, budget in budgets.items() if metrics[name] > budget]


def _environment() -> dict[str, object]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
        "cpu_count": os.cpu_count(),
    }


def _report(
    latencies: Sequence[float],
    *,
    iterations: int,
    warmup: int,
    queries: int,
) -> dict[str, object]:
    metrics = _metrics(latencies)
    budgets = _budgets()
    failures = _failed_budgets(metrics, budgets)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "in-process-asgi-measured",
        "path": f"POST {RETRIEVE_PATH}",
        "composition": (
            "offline demo: production FastAPI API, HMAC request verification, "
            "GovernedContextService, StaticPolicy, InMemorySearchStore"
        ),
        "queries_per_iteration": queries,
        "iterations": iterations,
        "warmup_iterations": warmup,
        "measured_requests": len(latencies),
        "metrics": metrics,
        "budgets": budgets,
        "failed_budgets": failures,
        "status": "PASS" if not failures else "FAIL",
        "environment": _environment(),
    }


def _markdown(report: dict[str, object]) -> str:
    metrics = report["metrics"]
    budgets = report["budgets"]
    environment = report["environment"]
    if not isinstance(metrics, dict) or not isinstance(budgets, dict):
        raise TypeError("report metrics and budgets must be mappings")
    if not isinstance(environment, dict):
        raise TypeError("report environment must be a mapping")
    rows = "\n".join(
        f"| {name} | {value} | {budgets.get(name, '—')} |" for name, value in metrics.items()
    )
    return f"""# Query-path performance

Status: **{report["status"]}**

These are real measurements of the service's signed retrieval query path, not corpus inputs. The
benchmark builds the offline demo composition (the production FastAPI app, HMAC request
verification, and policy enforcement, with `StaticPolicy` and `InMemorySearchStore`), sends every
query in the retrieval corpus for {report["iterations"]} iterations, then records
wall-clock latency and the benchmark process's peak RSS.

| Metric | Measured | Budget |
|---|---:|---:|
{rows}

- Corpus: `examples/retail-pricing/evaluation-corpus.json`
- Queries per iteration: {report["queries_per_iteration"]}
- Measured requests: {report["measured_requests"]}
- Warmup iterations: {report["warmup_iterations"]}
- Path: `{report["path"]}`
- Composition: {report["composition"]}
- Reproduce: `make benchmark` or `uv run python -m scripts.benchmark`
- Environment: Python {environment["python"]}, {environment["platform"]}, {environment["machine"]}
- Generated at: {report["generated_at"]}
"""


def _write(report: dict[str, object], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / REPORT_JSON).write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output_dir / REPORT_MARKDOWN).write_text(_markdown(report), encoding="utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS)
    parser.add_argument("--warmup", type=int, default=DEFAULT_WARMUP)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports")
    args = parser.parse_args(argv)
    if args.iterations < 1:
        parser.error("--iterations must be at least 1")
    if args.warmup < 0:
        parser.error("--warmup must be at least 0")
    corpus = Corpus.model_validate_json(CORPUS_PATH.read_text(encoding="utf-8"))
    queries = corpus.queries
    if not queries:
        parser.error("the evaluation corpus has no queries")
    latencies = asyncio.run(_measure(queries, iterations=args.iterations, warmup=args.warmup))
    report = _report(
        latencies,
        iterations=args.iterations,
        warmup=args.warmup,
        queries=len(queries),
    )
    _write(report, args.output_dir)
    print(f"Performance {report['status']}: {len(latencies)} requests -> {args.output_dir}")
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
