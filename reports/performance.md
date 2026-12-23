# Query-path performance

Status: **PASS**

These are real measurements of the service's signed retrieval query path, not corpus inputs. The
benchmark builds the offline demo composition (the production FastAPI app, HMAC request
verification, and policy enforcement, with `StaticPolicy` and `InMemorySearchStore`), sends every
query in the retrieval corpus for 100 iterations, then records
wall-clock latency and the benchmark process's peak RSS.

| Metric | Measured | Budget |
|---|---:|---:|
| p50_latency_ms | 0.234 | — |
| p95_latency_ms | 0.33 | 100.0 |
| p99_latency_ms | 0.433 | 250.0 |
| max_latency_ms | 0.642 | — |
| peak_rss_mb | 98.422 | 256.0 |

- Corpus: `examples/retail-pricing/evaluation-corpus.json`
- Queries per iteration: 3
- Measured requests: 300
- Warmup iterations: 5
- Path: `POST /v1/context:retrieve`
- Composition: offline demo: production FastAPI API, HMAC request verification, GovernedContextService, StaticPolicy, InMemorySearchStore
- Reproduce: `make benchmark` or `uv run python -m scripts.benchmark`
- Environment: Python 3.14.9, macOS-27.3.1-arm64-arm-64bit-Mach-O, arm64
- Generated at: 2026-12-23T16:59:52.249189+00:00
