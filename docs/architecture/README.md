# How it works in five minutes

Your databases stay in charge. The service keeps a searchable copy of the records you choose, and
your AI assistants ask the service instead of the databases. Before it searches, it works out what
that assistant may see, and it searches only that. Every answer says which record it came from.

This page shows the parts and the rules that always hold. For the details, see
[Architecture](../ARCHITECTURE.md). To click through the same picture, open
[the map](governed-context-flow.html), which is generated from
[this file](governed-context-flow.dataflow.json).

In the diagram, Debezium copies each database change to Redpanda, a queue. The indexer prepares it
for search and stores it in OpenSearch, the search engine. Open Policy Agent (OPA) decides who may
see what.

```mermaid
flowchart TB
  subgraph Sources[Authoritative sources]
    PG[PostgreSQL 17]
    FD["Documents: planned, not built"]
  end
  subgraph Ingestion[Asynchronous ingestion]
    DBZ[Debezium]
    RP[Redpanda]
    IX[Validate / normalize / chunk / embed]
    DLQ[DLQ / replay]
  end
  subgraph Context[Governed context plane]
    API[FastAPI Context Service]
    OPA[OPA policy]
    OS[(OpenSearch)]
  end
  WF[Agentic workflow]
  PG --> DBZ --> RP --> IX --> OS
  FD -.-> IX
  RP --> DLQ --> IX
  WF -->|signed intent + identity| API
  API -->|authorization constraints| OPA
  API -->|filtered lexical + vector| OS
  API -->|compact cited context| WF
```

## Rules that always hold

- The access rules run first. A record the assistant may not see is never ranked.
- Filters in a request can narrow what the rules allow. They can never widen it.
- Every result carries its source record, version, and dates, and the rules that apply to it.
- Sending the same change twice has no effect, and an older version never replaces a newer one.
- Assistant memory is kept apart from company records and can't pass as one.
- Assistants don't need to know which database, search engine, or embedding model is behind the API.

## Ports and adapters

The application owns small Protocols for search, embeddings, policy, reranking, events, clocks,
IDs, and audit. OpenSearch, OPA, Redpanda, deterministic embeddings, sentence-transformers, and
telemetry are adapters composed at process entrypoints. FastAPI is transport only.

## Evidence path

A signed request receives an OPA decision, constrained lexical/vector candidates, deterministic
fusion, token/freshness budgeting, citations, a safe audit record, a connected trace, and
Prometheus measurements. `reports/evaluation.*` records offline fixture evidence and
`reports/performance.*` records measured query-path latency and peak RSS from
`scripts/benchmark.py`; container-backed tests and `make stack-demo` are required for live CDC
claims.

## Showcase boundary

The dashboard at `/showcase/` is an observation surface: it serves redacted snapshots and SSE
events and has no authority to execute arbitrary business work. Its fixed local controls start one
idempotent fulfillment-promise source update or resolve a pending approval for its exact source
version. The indexer publishes the display-safe bundle
only after OpenSearch acknowledges the correlated projection, and the API then renders the ordered
`source_changed → cdc_received → projection_applied` trace. It then retrieves the matching typed
fulfillment fact through the same governed API, records a bounded `reserve`/`decline` proposal,
then stops at a five-minute human approval checkpoint before showing deterministic reservation
transitions. The local demo transaction adapter is deliberately a
no-op: it demonstrates authority and compensation sequencing without creating an order. The browser
proof uses the same route; the live Compose proof is documented in [ARCHITECTURE.md](../ARCHITECTURE.md#browser-test).

The optional [fulfillment agent example](../../examples/fulfillment-agent/README.md) makes the
boundary explicit. Pydantic Deep may make a proposal using two read-only tools; deterministic fact
validation and the transaction adapter retain all decision and side-effect authority. The Deep
Agent is opt-in; incomplete read-only tool use or provider failure fails closed.
