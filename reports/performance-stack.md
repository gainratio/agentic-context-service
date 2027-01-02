# Production-stack query path

Status: **PASS**

These are measurements of the production API core against real OPA and real OpenSearch. The
benchmark starts the pinned containers (or uses `ACS_TEST_OPENSEARCH_URL` and `ACS_TEST_OPA_URL`),
projects synthetic Debezium rows with `CdcNormalizer` and `IndexerProcessor` into real OpenSearch
families, starts the production API composition over uvicorn, and sends signed requests over TCP.

**Scope:** single-node OPA and OpenSearch containers plus one API process on one machine; local performance evidence, not a production SLO claim. The workload is one assistant, one tenant, 40
synthetic documents, and a small set of repetitive queries; it does not measure capacity, HA
behavior, or a production SLO.

| Metric | Measured | Budget |
|---|---:|---:|
| p50_latency_ms | 274.565 | — |
| p95_latency_ms | 525.891 | 2000.0 |
| p99_latency_ms | 623.578 | 4000.0 |
| max_latency_ms | 636.289 | — |
| throughput_requests_per_second | 13.61 | ≥ 1.0 |
| api_peak_rss_mb | 669.719 | 2048.0 |

- Corpus: synthetic CDC rows projected into real OpenSearch
- Documents: 40
- Queries per iteration: 3
- Measured requests: 300
- Iterations: 100
- Warmup iterations: 3
- Concurrency: 4
- Path: `POST /v1/context:retrieve`
- Composition: production API core (FastAPI over uvicorn, HMAC request verification, GovernedContextService), real OPA server, real OpenSearch index families, embedder all-MiniLM-L6-v2; documents projected with CdcNormalizer + IndexerProcessor; showcase Kafka consumer omitted
- Reproduce: `make benchmark-stack` or `uv run python -m scripts.benchmark_stack`
- Environment: Python 3.14.9, macOS-27.3.1-arm64-arm-64bit-Mach-O, arm64
- Machine load: 83.0 on 18 cores (more load than
  cores means that other work on the machine made these times longer)
- Generated at: 2027-01-02T02:03:59.214558+00:00
