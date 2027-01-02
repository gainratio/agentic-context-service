"""Measure the production retrieval path against real OPA and OpenSearch.

Unlike `scripts.benchmark`, this does not substitute an in-memory store or a static policy.
It starts (or accepts) the pinned OPA and OpenSearch containers, projects synthetic Debezium
rows through CdcNormalizer and IndexerProcessor into a real OpenSearch index family, starts the
production API composition (FastAPI, HMAC request verification, GovernedContextService), then
sends signed retrieval requests over TCP. The report is local evidence, not a production SLO
claim: both services are single-node containers on one machine.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import resource
import socket
import subprocess  # nosec B404
import sys
import tempfile
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http import HTTPStatus
from pathlib import Path
from time import perf_counter, perf_counter_ns
from typing import Any, Final

import httpx
from fastapi import FastAPI
from opensearchpy import AsyncOpenSearch

from agentic_context_service.adapters.embedding import (
    AsyncEmbedder,
    DeterministicEmbedder,
    SentenceTransformerEmbedder,
)
from agentic_context_service.adapters.opensearch import OpenSearchContextStore
from agentic_context_service.api.request_context import RequestContextSigner
from agentic_context_service.bootstrap import create_context_app
from agentic_context_service.config import Settings
from agentic_context_service.indexer import CdcNormalizer, IndexerProcessor
from agentic_context_service.testing.opensearch import wait_for_opensearch
from scripts.opa_gate import (
    _docker as _docker_executable,
)
from scripts.opa_gate import (
    _start_server as _start_opa,
)
from scripts.opa_gate import (
    _stop as _stop_container,
)
from scripts.opa_gate import (
    compose_opa_image,
)
from scripts.opensearch_gate import _start as _start_opensearch
from scripts.opensearch_gate import compose_opensearch_image

ROOT: Final = Path(__file__).resolve().parents[1]
REPORT_JSON: Final = "performance-stack.json"
REPORT_MARKDOWN: Final = "performance-stack.md"
SCHEMA_VERSION: Final = "performance-stack-benchmark.v1"
RETRIEVE_PATH: Final = "/v1/context:retrieve"
DEFAULT_ITERATIONS: Final = 100
DEFAULT_WARMUP: Final = 3
DEFAULT_CONCURRENCY: Final = 4
DEFAULT_DOCUMENTS: Final = 40
DEFAULT_EMBEDDER: Final = "sentence-transformer"
DEFAULT_EMBEDDING_MODEL: Final = "all-MiniLM-L6-v2"
P95_BUDGET_MS: Final = 2000.0
P99_BUDGET_MS: Final = 4000.0
API_PEAK_RSS_BUDGET_MB: Final = 2048.0
MIN_THROUGHPUT_RPS: Final = 1.0
BENCHMARK_TENANT: Final = "demo-retail"
BENCHMARK_TOKEN: Final = "benchmark-stack-token"  # noqa: S105  # nosec B105
BENCHMARK_SUBJECT: Final = "benchmark-pricing-assistant"
SIGNING_SECRET: Final = b"benchmark-stack-signing-secret-not-for-production"
_QUERIES: Final = tuple(
    f"What is the promotional floor for NORTHSTAR-{index:03d}?" for index in (1, 10, 20)
)


class BenchmarkStackError(RuntimeError):
    """The production-stack benchmark could not start or complete."""


@dataclass(frozen=True, slots=True)
class BenchmarkOptions:
    """Validated options for one production-stack measurement."""

    iterations: int
    warmup: int
    concurrency: int
    documents: int
    embedder: str
    embedding_model: str


def _percentile(values: Sequence[float], proportion: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * proportion
    lower = math.floor(position)
    upper = math.ceil(position)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def _environment(embedder: str) -> dict[str, object]:
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor() or "unknown",
        "cpu_count": os.cpu_count(),
        "load_average": round(os.getloadavg()[0], 1),
        "embedder": embedder,
    }


def _retrieve_bodies() -> tuple[dict[str, Any], ...]:
    bodies: list[dict[str, Any]] = []
    for query in _QUERIES:
        record_id = query.rsplit(" ", 1)[-1].rstrip("?")
        bodies.append(
            {
                "query": query,
                "purpose": "pricing-analysis",
                "corpora": ["pricing"],
                "filters": {
                    "brand": ["NORTHSTAR"],
                    "market": ["US"],
                    "record_id": [record_id],
                },
                "retrieval": {
                    "mode": "hybrid",
                    "candidate_limit": 50,
                    "result_limit": 5,
                    "max_context_tokens": 6000,
                },
            }
        )
    return tuple(bodies)


def _signed_headers() -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {BENCHMARK_TOKEN}",
        "X-Team-ID": "pricing",
        "X-App-ID": "benchmark-assistant",
        "X-Workflow-ID": "pricing-analysis",
        "X-Workflow-Revision": "v1",
        "X-Agent-ID": "benchmark-assistant",
        "X-Environment": "production",
        "X-Cost-Center": "oss",
        "X-Request-ID": f"req-{uuid.uuid4().hex[:12]}",
        "X-Trace-ID": uuid.uuid4().hex,
        "X-ACS-Timestamp": str(int(time.time())),
    }
    headers["X-ACS-Signature"] = RequestContextSigner(SIGNING_SECRET).sign(headers)
    return headers


def _validate(response: httpx.Response) -> None:
    if response.status_code != HTTPStatus.OK:
        raise BenchmarkStackError(
            f"retrieval returned {response.status_code}: {response.text[:200]}"
        )
    body = response.json()
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise BenchmarkStackError("retrieval response did not match the public contract")
    if not body["results"]:
        raise BenchmarkStackError("retrieval found nothing, so its time says nothing")


async def _seed(
    opensearch_url: str,
    prefix: str,
    *,
    documents: int,
    embedder: AsyncEmbedder,
) -> None:
    client = AsyncOpenSearch(hosts=[opensearch_url])
    try:
        store = OpenSearchContextStore(client, index_prefix=prefix, embedder=embedder)
        await store.ensure_schema()
        processor = IndexerProcessor(
            store=store,
            normalizer=CdcNormalizer(tenant_id=BENCHMARK_TENANT),
            embedder=embedder,
        )
        now = datetime.now(UTC)
        for index in range(1, documents + 1):
            await processor.process(_debezium_event(index, now))
        await client.indices.refresh(index=f"{prefix}-institutional-read")
        count = await client.count(index=f"{prefix}-institutional-read")
        if int(count.get("count", 0)) != documents:
            raise BenchmarkStackError("OpenSearch did not index the expected CDC documents")
    finally:
        await client.close()


def _debezium_event(index: int, now: datetime) -> dict[str, Any]:
    sku = f"NORTHSTAR-{index:03d}"
    row = {
        "sku": sku,
        "brand": "NORTHSTAR",
        "market": "US",
        "title": f"Promotional floor for {sku}",
        "content": f"SKU {sku} has a promotional price floor of 20 percent below list price.",
        "classification": "internal",
        "allowed_purposes": ["pricing-analysis"],
        "max_discount_percent": 20,
        "source_version": 1,
        "updated_at": now.isoformat(),
    }
    time_ms = int(now.timestamp() * 1_000)
    return {
        "before": None,
        "after": row,
        "source": {
            "connector": "postgresql",
            "table": "pricing_rules",
            "lsn": 1_000 + index,
            "ts_ms": time_ms,
        },
        "op": "c",
        "ts_ms": time_ms,
    }


async def _wait_ready(client: httpx.AsyncClient) -> None:
    deadline = time.monotonic() + 90.0
    while time.monotonic() < deadline:
        try:
            response = await client.get("/health/ready", timeout=5.0)
        except httpx.HTTPError:
            await asyncio.sleep(0.5)
            continue
        if response.status_code == HTTPStatus.OK:
            return
        await asyncio.sleep(0.5)
    raise BenchmarkStackError("the API did not become ready within 90 seconds")


async def _run_load(
    client: httpx.AsyncClient,
    bodies: Sequence[dict[str, Any]],
    *,
    requests: int,
    concurrency: int,
) -> tuple[list[float], float]:
    latencies: list[float] = []

    async def worker(offset: int) -> None:
        for index in range(offset, requests, concurrency):
            body = bodies[index % len(bodies)]
            headers = _signed_headers()
            started = perf_counter_ns()
            response = await client.post(RETRIEVE_PATH, headers=headers, json=body)
            latency = (perf_counter_ns() - started) / 1_000_000
            latencies.append(latency)
            _validate(response)

    started_wall = perf_counter()
    await asyncio.gather(*(worker(offset) for offset in range(concurrency)))
    return latencies, perf_counter() - started_wall


async def _measure(
    *,
    opensearch_url: str,
    opa_url: str,
    prefix: str,
    options: BenchmarkOptions,
) -> tuple[list[float], float, float]:
    embedder_instance = _embedder(options.embedder, options.embedding_model)
    await wait_for_opensearch(opensearch_url)
    await _seed(
        opensearch_url,
        prefix,
        documents=options.documents,
        embedder=embedder_instance,
    )
    process, log_path, port = _start_api(
        opensearch_url=opensearch_url,
        opa_url=opa_url,
        prefix=prefix,
        embedder=options.embedder,
        embedding_model=options.embedding_model,
    )
    bodies = _retrieve_bodies()
    try:
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            timeout=60.0,
            limits=httpx.Limits(max_connections=options.concurrency + 2),
        ) as client:
            await _wait_ready(client)
            await _run_load(
                client,
                bodies,
                requests=options.warmup * len(bodies),
                concurrency=options.concurrency,
            )
            latencies, wall_seconds = await _run_load(
                client,
                bodies,
                requests=options.iterations * len(bodies),
                concurrency=options.concurrency,
            )
    except Exception as error:
        log = log_path.read_text(encoding="utf-8", errors="replace")[-2000:]
        raise BenchmarkStackError(f"{error}\nAPI server log:\n{log}") from error
    finally:
        _stop_api(process)
    return latencies, wall_seconds, _peak_rss_mb()


def _embedder(name: str, embedding_model: str) -> AsyncEmbedder:
    if name == "deterministic":
        return DeterministicEmbedder()
    return SentenceTransformerEmbedder(embedding_model)


def create_benchmark_app() -> FastAPI:
    """Uvicorn factory for the production API core without the showcase Kafka consumer."""
    settings = Settings()
    embedder = (
        DeterministicEmbedder()
        if os.environ.get("ACS_BENCHMARK_EMBEDDER") == "deterministic"
        else None
    )
    return create_context_app(settings, embedder=embedder)


def _start_api(
    *,
    opensearch_url: str,
    opa_url: str,
    prefix: str,
    embedder: str,
    embedding_model: str,
) -> tuple[subprocess.Popen[str], Path, int]:
    port = _free_port()
    descriptor, name = tempfile.mkstemp(prefix="acs-benchmark-", suffix=".log")
    os.close(descriptor)
    log_path = Path(name)
    env = _server_environment(
        opensearch_url=opensearch_url,
        opa_url=opa_url,
        prefix=prefix,
        embedder=embedder,
        embedding_model=embedding_model,
    )
    argv = [
        sys.executable,
        "-m",
        "uvicorn",
        "scripts.benchmark_stack:create_benchmark_app",
        "--factory",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--log-level",
        "warning",
    ]
    with log_path.open("w", encoding="utf-8") as log:
        # Fixed argv and repository-owned uvicorn factory; no shell expansion.
        process = subprocess.Popen(  # nosec B603
            argv,
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
    return process, log_path, port


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _server_environment(
    *,
    opensearch_url: str,
    opa_url: str,
    prefix: str,
    embedder: str,
    embedding_model: str,
) -> dict[str, str]:
    env = {
        **os.environ,
        "ACS_OPENSEARCH_URL": opensearch_url,
        "ACS_OPA_URL": opa_url,
        "ACS_OPENSEARCH_INDEX_PREFIX": prefix,
        "ACS_SIGNING_SECRET": SIGNING_SECRET.decode(),
        "ACS_DEMO_TOKEN": BENCHMARK_TOKEN,
        "ACS_DEMO_SUBJECT": BENCHMARK_SUBJECT,
        "ACS_DEMO_TENANT_ID": BENCHMARK_TENANT,
        "ACS_DEMO_TEAM_ID": "pricing",
        "ACS_DEMO_ENTITLEMENTS": "pricing-analysis",
        "ACS_ENVIRONMENT": "production",
        "ACS_EMBEDDING_MODEL": embedding_model,
        "ACS_BENCHMARK_EMBEDDER": embedder,
    }
    env.pop("ACS_ASSISTANTS", None)
    return env


def _stop_api(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


def _start_services(
    opensearch_arg: str | None,
    opa_arg: str | None,
) -> tuple[str, str, list[str]]:
    opensearch_url = _resolved_url(opensearch_arg, "ACS_TEST_OPENSEARCH_URL")
    opa_url = _resolved_url(opa_arg, "ACS_TEST_OPA_URL")
    names: list[str] = []
    if _is_missing(opensearch_url, opa_url):
        try:
            opensearch_url, opa_url = _start_missing(opensearch_url, opa_url, names)
        except Exception:
            _stop_services(names)
            raise BenchmarkStackError("could not start the OPA/OpenSearch containers") from None
    return _require_url(opensearch_url), _require_url(opa_url), names


def _resolved_url(argument: str | None, variable: str) -> str | None:
    return argument if argument else os.environ.get(variable)


def _is_missing(opensearch_url: str | None, opa_url: str | None) -> bool:
    return opensearch_url is None or opa_url is None


def _require_url(url: str | None) -> str:
    if url is None:
        raise BenchmarkStackError("a service URL was not resolved")
    return url


def _start_missing(
    opensearch_url: str | None,
    opa_url: str | None,
    names: list[str],
) -> tuple[str, str]:
    docker = _docker_executable()
    if not opensearch_url:
        name, opensearch_url = _start_opensearch(docker, compose_opensearch_image())
        names.append(name)
    if not opa_url:
        name, opa_url = _start_opa(docker, compose_opa_image())
        names.append(name)
    return opensearch_url or "", opa_url or ""


def _stop_services(names: Sequence[str]) -> None:
    if not names:
        return
    docker = _docker_executable()
    for name in names:
        _stop_container(docker, name)


async def _cleanup(opensearch_url: str, prefix: str) -> None:
    client = AsyncOpenSearch(hosts=[opensearch_url])
    try:
        await client.indices.delete(index=f"{prefix}-*", ignore=[404])
        for family in ("institutional", "memory", "evidence"):
            await client.indices.delete_index_template(
                name=f"{prefix}-{family}-v1",
                ignore=[404],
            )
        await client.transport.perform_request(
            "DELETE",
            f"/_search/pipeline/{prefix}-hybrid-rrf-v1",
            params={"ignore_unavailable": "true"},
        )
    except Exception:  # noqa: S110 - best-effort cleanup of a benchmark-owned prefix
        pass  # nosec B110
    finally:
        await client.close()


def _metrics(
    latencies: Sequence[float], wall_seconds: float, api_peak_rss_mb: float
) -> dict[str, float]:
    requests = len(latencies)
    return {
        "p50_latency_ms": round(_percentile(latencies, 0.50), 3),
        "p95_latency_ms": round(_percentile(latencies, 0.95), 3),
        "p99_latency_ms": round(_percentile(latencies, 0.99), 3),
        "max_latency_ms": round(max(latencies), 3),
        "throughput_requests_per_second": round(requests / wall_seconds, 3),
        "api_peak_rss_mb": round(api_peak_rss_mb, 3),
    }


def _budgets() -> dict[str, float]:
    return {
        "p95_latency_ms": P95_BUDGET_MS,
        "p99_latency_ms": P99_BUDGET_MS,
        "api_peak_rss_mb": API_PEAK_RSS_BUDGET_MB,
        "min_throughput_requests_per_second": MIN_THROUGHPUT_RPS,
    }


def _failed_budgets(metrics: dict[str, float], budgets: dict[str, float]) -> list[str]:
    failures: list[str] = []
    for name, budget in budgets.items():
        if name.startswith("min_"):
            failed = metrics[name.removeprefix("min_")] < budget
        else:
            failed = metrics[name] > budget
        if failed:
            failures.append(name)
    return failures


def _composition(embedder: str, embedding_model: str) -> str:
    model = "deterministic-hash-v1" if embedder == "deterministic" else embedding_model
    return (
        "production API core (FastAPI over uvicorn, HMAC request verification, "
        "GovernedContextService), real OPA server, real OpenSearch index families, "
        f"embedder {model}; documents projected with CdcNormalizer + IndexerProcessor; "
        "showcase Kafka consumer omitted"
    )


def _report(
    latencies: Sequence[float],
    *,
    wall_seconds: float,
    api_peak_rss_mb: float,
    options: BenchmarkOptions,
) -> dict[str, object]:
    metrics = _metrics(latencies, wall_seconds, api_peak_rss_mb)
    budgets = _budgets()
    failures = _failed_budgets(metrics, budgets)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "live-stack-tcp-measured",
        "path": f"POST {RETRIEVE_PATH}",
        "composition": _composition(options.embedder, options.embedding_model),
        "scope": (
            "single-node OPA and OpenSearch containers plus one API process on one machine; "
            "local performance evidence, not a production SLO claim"
        ),
        "documents": options.documents,
        "queries_per_iteration": len(_QUERIES),
        "iterations": options.iterations,
        "warmup_iterations": options.warmup,
        "concurrency": options.concurrency,
        "measured_requests": len(latencies),
        "metrics": metrics,
        "budgets": budgets,
        "failed_budgets": failures,
        "status": "PASS" if not failures else "FAIL",
        "environment": _environment(options.embedder),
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
        f"| {name} | {value} | {_budget_label(name, budgets)} |" for name, value in metrics.items()
    )
    return f"""# Production-stack query path

Status: **{report["status"]}**

These are measurements of the production API core against real OPA and real OpenSearch. The
benchmark starts the pinned containers (or uses `ACS_TEST_OPENSEARCH_URL` and `ACS_TEST_OPA_URL`),
projects synthetic Debezium rows with `CdcNormalizer` and `IndexerProcessor` into real OpenSearch
families, starts the production API composition over uvicorn, and sends signed requests over TCP.

**Scope:** {report["scope"]}. The workload is one assistant, one tenant, {report["documents"]}
synthetic documents, and a small set of repetitive queries; it does not measure capacity, HA
behavior, or a production SLO.

| Metric | Measured | Budget |
|---|---:|---:|
{rows}

- Corpus: synthetic CDC rows projected into real OpenSearch
- Documents: {report["documents"]}
- Queries per iteration: {report["queries_per_iteration"]}
- Measured requests: {report["measured_requests"]}
- Iterations: {report["iterations"]}
- Warmup iterations: {report["warmup_iterations"]}
- Concurrency: {report["concurrency"]}
- Path: `{report["path"]}`
- Composition: {report["composition"]}
- Reproduce: `make benchmark-stack` or `uv run python -m scripts.benchmark_stack`
- Environment: Python {environment["python"]}, {environment["platform"]}, {environment["machine"]}
- Machine load: {environment["load_average"]} on {environment["cpu_count"]} cores (more load than
  cores means that other work on the machine made these times longer)
- Generated at: {report["generated_at"]}
"""


def _budget_label(name: str, budgets: dict[str, object]) -> object:
    if name == "throughput_requests_per_second":
        return f"≥ {budgets['min_throughput_requests_per_second']}"
    return budgets.get(name, "—")


def _write(report: dict[str, object], output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / REPORT_JSON).write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (output_dir / REPORT_MARKDOWN).write_text(_markdown(report), encoding="utf-8")


async def _execute(args: argparse.Namespace) -> int:
    opensearch_url, opa_url, names = _start_services(args.opensearch_url, args.opa_url)
    prefix = f"acs-bench-{uuid.uuid4().hex[:10]}"
    options = BenchmarkOptions(
        iterations=args.iterations,
        warmup=args.warmup,
        concurrency=args.concurrency,
        documents=args.documents,
        embedder=args.embedder,
        embedding_model=args.embedding_model,
    )
    try:
        latencies, wall, peak = await _measure(
            opensearch_url=opensearch_url,
            opa_url=opa_url,
            prefix=prefix,
            options=options,
        )
        await _cleanup(opensearch_url, prefix)
        report = _report(
            latencies,
            wall_seconds=wall,
            api_peak_rss_mb=peak,
            options=options,
        )
        _write(report, args.output_dir)
        print(f"Production-stack performance {report['status']}: {args.output_dir}")
        return 0 if report["status"] == "PASS" else 1
    finally:
        _stop_services(names)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS)
    parser.add_argument("--warmup", type=int, default=DEFAULT_WARMUP)
    parser.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--documents", type=int, default=DEFAULT_DOCUMENTS)
    parser.add_argument(
        "--embedder", choices=("sentence-transformer", "deterministic"), default=DEFAULT_EMBEDDER
    )
    parser.add_argument("--embedding-model", default=DEFAULT_EMBEDDING_MODEL)
    parser.add_argument("--opensearch-url", default=None)
    parser.add_argument("--opa-url", default=None)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports")
    args = parser.parse_args(argv)
    for name in ("iterations", "documents", "concurrency"):
        if getattr(args, name) < 1:
            parser.error(f"--{name} must be at least 1")
    if args.warmup < 0:
        parser.error("--warmup must be at least 0")
    return args


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_execute(args))
    except BenchmarkStackError as error:
        print(f"production-stack benchmark: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
