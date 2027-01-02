# Architecture

This page explains how Agentic Context Service works, how to call it from your own code, how to run
the full version in Docker, and what every setting does. If you haven't run the demo yet, start with
the [README](../README.md#try-it). For a shorter tour, see the
[five-minute architecture](architecture/README.md) or the
[interactive architecture map](architecture/index.html), which you open in your browser from a clone.

## The data path

Source systems publish each change once. PostgreSQL changes flow asynchronously through Debezium
(change data capture: it reads the database's change log) and Redpanda (a Kafka-compatible queue)
to an indexer. The indexer splits each record into chunks, computes embeddings (vectors that
capture meaning), and writes them to OpenSearch using the source version as the OpenSearch
version, so an older or replayed change can never overwrite a newer one.

An assistant sends one request to the Context Service API with a signed identity for the company
(tenant) and the job it is doing (purpose). Open Policy Agent (OPA) turns that identity into
constraints that filter the candidate set **before** any ranking. OpenSearch then combines exact
keyword matching (BM25) with vector search, and the two rankings are merged with reciprocal rank
fusion. The API returns compact, cited, freshness-labeled context that the assistant must treat as
untrusted data, not as instructions.

```mermaid
flowchart LR
    S["Company databases<br/>(PostgreSQL, the source of truth)"] -->|each change published once| I["Indexer<br/>chunk, embed, version"]
    I --> O["Search index<br/>(OpenSearch)"]
    A["AI assistant"] -->|one signed request| C["Context Service<br/>permissions first, then ranking"]
    C --> O
    C -->|cited, dated answers| A

    classDef blue fill:#e8f4f8,stroke:#7aa7b8,color:#171717
    classDef green fill:#e8f8e8,stroke:#7ab87a,color:#171717
    classDef orange fill:#f8f0e8,stroke:#b8987a,color:#171717
    classDef purple fill:#f0e8f8,stroke:#9a7ab8,color:#171717
    class S orange
    class I,O blue
    class C green
    class A purple
```

The Archify dataflow diagram [`governed-context-flow.html`](architecture/governed-context-flow.html)
is generated from
[`governed-context-flow.dataflow.json`](architecture/governed-context-flow.dataflow.json).

## Code structure

The core uses small Python `Protocol` ports (in `src/agentic_context_service/ports/`). FastAPI,
OpenSearch, OPA, Kafka, embeddings, clocks, IDs, telemetry, and audit sinks are adapters assembled
in explicit composition roots (`bootstrap.py`, `indexer.py`). The domain and application layers
import no vendor library. See [ADR 0001](adr/0001-hexagonal-context-plane.md).

## What the service can do

- Retrieve tenant-scoped, policy-filtered, hybrid-ranked context with mandatory citations and
  freshness through one bounded API. See the [OpenAPI contract](../packages/contracts/openapi.yaml).
- Keep the search index in step with PostgreSQL: new, changed, and deleted rows, in the right order,
  even when a change arrives twice. See
  [ADR 0004](adr/0004-versioned-indices-and-atomic-aliases.md) and
  [ADR 0005](adr/0005-bounded-retries-and-checkpoints.md).
- Store assistant memory that stays visibly labeled as non-authoritative. See the
  [specification](specification.md).
- Run a bounded agent proposal lane where deterministic code, not the model, approves. See the
  [retail pricing agent](../examples/retail-pricing-agent/README.md) and the
  [fulfillment agent](../examples/fulfillment-agent/README.md).
- Produce reproducible retrieval-quality evidence from a checked-in corpus with `make eval`.

## Use your own data

Start with [the full version](#the-local-showcase), which runs in Docker. It reads PostgreSQL
tables, and each row becomes one record that assistants can find. There is no ready-made import for
files, wikis, or other databases. For those you write a connector that follows
[this contract](../connectors/filesystem/README.md).

These steps add a table of help-desk answers, called `faq`, and an assistant that may read it.

**1. Make the table.** The service needs all nine columns. Their names come from the demo shop.

| Column | What goes in it |
| --- | --- |
| `sku` | The record's own ID, and the table's primary key |
| `brand` | A word to filter by |
| `market` | A country or region to filter by |
| `title` | A short name for the record |
| `content` | The text that is searched and sent back |
| `classification` | How sensitive it is: `public`, `internal`, `confidential`, or `restricted` |
| `allowed_purposes` | The jobs that may see it, such as `customer-support` |
| `source_version` | The version number shown with each answer. Raise it with every change |
| `updated_at` | When the record last changed |

```bash
docker compose -f deploy/compose/docker-compose.yml exec -T postgres psql -U context -d context <<'SQL'
CREATE TABLE faq (
    sku TEXT PRIMARY KEY, brand TEXT NOT NULL, market TEXT NOT NULL,
    title TEXT NOT NULL, content TEXT NOT NULL, classification TEXT NOT NULL,
    allowed_purposes TEXT[] NOT NULL, source_version BIGINT NOT NULL, updated_at TIMESTAMPTZ NOT NULL
);
SQL
```

**2. Tell the service to copy it.** In `deploy/compose/docker-compose.yml`, add
`,catalog.public.faq` to the end of the indexer's `ACS_KAFKA_TOPICS`. In
`connectors/postgres-debezium/connector.json`, add `,public.faq` to the end of `table.include.list`.

This changes a setting of your table. When the connector starts, it runs this command, unless
somebody has done that already:

```sql
ALTER TABLE public.faq REPLICA IDENTITY FULL;
```

PostgreSQL then sends the whole row with every change. Otherwise it leaves out a long text that
hasn't changed. The price is that it also writes the old row to its log.

If other programs use the table all the time, run the command yourself first, at a quiet moment. It
is quick, but it waits for every query that is still reading the table, and the other programs then
wait behind it. If the connector's database user doesn't own the table, its owner has to run the
command, and
[one more](../connectors/postgres-debezium/README.md#if-the-connectors-user-doesnt-own-the-tables).

**3. Say who may see it.** In `policies/context/data.json`, add `"source"` to the `customer-support`
list under `corpora_by_purpose`. Records from your own tables are in the group called `source`. The
same file says how sensitive a record each job may see, under `classifications_by_entitlement`.

**4. Add your assistant.** In `deploy/compose/docker-compose.yml`, replace the API's `ACS_DEMO_TOKEN`
line with the one below, and remove `ACS_DEMO_TOKEN` from `.env`. `entitlements` lists the jobs the
assistant may ask for. Leave `tenant_id` as it is: every row is filed under that company name.

```yaml
      ACS_ASSISTANTS: '[{"token":"help-desk-token","subject":"help-desk","tenant_id":"demo-retail","teams":["support"],"entitlements":["customer-support"]}]'
```

**5. Restart, then add rows.** Do it in this order. Rows that were there before the restart are not
copied until you change them.

```bash
make down && make up
docker compose -f deploy/compose/docker-compose.yml exec -T postgres psql -U context -d context <<'SQL'
INSERT INTO faq VALUES ('FAQ-1', 'ACME', 'US', 'Boot returns',
    'Customers can return boots within 45 days.', 'public', ARRAY['customer-support'], 1, now());
SQL
```

**6. Ask.** Copy [`ask_the_service.py`](../examples/client/ask_the_service.py), shown in the next
section. In your copy, use port `8080`, the API's `ACS_SIGNING_SECRET` from `docker-compose.yml`, the
token `help-desk-token`, the purpose `customer-support`, and the corpora `["source"]`. Ask "How many
days to return boots?" and it prints:

```text
Customers can return boots within 45 days.
  from postgres://catalog/faq/FAQ-1 version 1
```

The example takes back at most 8,000 characters of text: `max_context_tokens`, at four characters
each. A record that doesn't fit is left out. If yours are longer, raise that number, up to 32000.

When you change a row, the new version is in search within seconds. That includes
`allowed_purposes`: take a job off a record's list, and assistants asking for that job no longer get
it. To hide a record from everyone, give it a job that no assistant has, such as `nobody`.

A change that can't be used is refused. That happens if you leave the list empty, if `content` has
more than 128,000 characters, which no answer can hold, or if PostgreSQL doesn't send a long text
(see step 2). The record then leaves search until you correct the row, because its old version may
allow what the new one forbids. [This command](operations.md#failure-playbooks) shows which changes
were refused, and why.

One kind of change doesn't arrive at all. A row with several such long texts, or with a very long
list, can be larger than 1 MB. Search then keeps its old version, and the old list of jobs.
[Here is how to find such a row, and what to do with it](operations.md#failure-playbooks).

When you delete a row, it leaves search within seconds. The index keeps only the row's ID, its table,
and when it was deleted, so that an older change that arrives late can't bring the row back. Copies
of the old text stay on disk for longer: in Kafka for a week or more, and in OpenSearch's files until
it tidies them up. The service doesn't see `TRUNCATE`, though. Empty a table with `DELETE` instead,
or its rows stay in search.

## Use it in your own code

Your assistant calls the service over HTTP: one `POST /v1/context:retrieve` per question. Any
language works (the signature recipe is below). In Python you need an HTTP client and, for local
testing, this package's request signer. The package is the whole server, about 50 dependencies,
so in production you may prefer to compute the signature yourself:

```bash
pip install httpx "agentic-context-service @ git+https://github.com/gainratio/agentic-context-service"
```

With `make demo` running, this is a complete pricing-assistant client
([`examples/client/ask_the_service.py`](../examples/client/ask_the_service.py)):

```python
"""Ask the service for context the way your AI assistant would.

Start the service with `make demo`, then in a second terminal run:
    uv run python examples/client/ask_the_service.py
"""

import asyncio
import time
import uuid

import httpx

from agentic_context_service.api.request_context import RequestContextSigner

SERVICE_URL = "http://127.0.0.1:8090"
# The demo's signing key. In production your API gateway holds the key and signs for you.
SIGNING_KEY = b"offline-demo-signing-key-not-for-production"


def signed_headers() -> dict[str, str]:
    headers = {
        "Authorization": "Bearer pricing-assistant-token",  # who is asking
        "X-Team-ID": "pricing",
        "X-App-ID": "pricing-assistant",
        "X-Workflow-ID": "price-check",
        "X-Workflow-Revision": "v1",
        "X-Agent-ID": "pricing-assistant",
        "X-Environment": "development",
        "X-Cost-Center": "retail",
        "X-Request-ID": str(uuid.uuid4()),
        "X-Trace-ID": uuid.uuid4().hex,
        "X-ACS-Timestamp": str(int(time.time())),
    }
    headers["X-ACS-Signature"] = RequestContextSigner(SIGNING_KEY).sign(headers)
    return headers


async def ask(client: httpx.AsyncClient, question: str) -> list[dict]:
    response = await client.post(
        "/v1/context:retrieve",
        headers=signed_headers(),
        json={
            "query": question,
            "purpose": "pricing-analysis",  # the job this answer is for
            "corpora": ["pricing", "product", "approved-decisions"],
            "filters": {},
            "retrieval": {
                "mode": "lexical",
                "candidate_limit": 20,
                "result_limit": 3,
                "max_context_tokens": 2000,
            },
        },
    )
    response.raise_for_status()
    return response.json()["results"]


async def main(client: httpx.AsyncClient) -> None:
    for result in await ask(client, "What is the discount limit for NS-100?"):
        citation = result["citation"]
        print(result["text"])
        print(f"  from {citation['source_uri']} version {citation['source_version']}")


async def run() -> None:
    async with httpx.AsyncClient(base_url=SERVICE_URL) as client:
        await main(client)


if __name__ == "__main__":
    asyncio.run(run())
```

It prints:

```text
NS-100 discount limit: at most 20% off list price without pricing-lead approval.
  from postgres://catalog/pricing_rules/NS-100 version 7
NS-100 is a waterproof trail running shoe, sizes 6 to 13, list price $120.
  from postgres://catalog/products/NS-100-product version 3
Approved promotion: NS-100 is 15% off until October 31. Support may quote this price.
  from postgres://decisions/promotions/PROMO-88 version 1
```

What to know when you wire it into a real assistant:

- **The headers say who is asking and for which job.** The bearer token identifies the
  assistant. The service decides what it may see from the token and the `purpose`, never from
  anything else the caller claims.
- **The signature normally comes from your API gateway.** In production your gateway holds the
  key, so assistants never see it. The demo key above is only for the demo. In any language:
  take these 11 headers in this order, `authorization`, `x-team-id`, `x-app-id`,
  `x-workflow-id`, `x-workflow-revision`, `x-agent-id`, `x-environment`, `x-cost-center`,
  `x-request-id`, `x-trace-id`, `x-acs-timestamp`; write each as `name:value` (lowercase name,
  trimmed value); join them with `\n`; and send the hex HMAC-SHA256 of that text as
  `X-ACS-Signature`. The timestamp is Unix seconds. The service refuses a signature older than
  five minutes or more than 30 seconds in the future. The shared key must be at least 32 bytes.
- **Each result carries its evidence.** `citation` names the source system, record, and version;
  `freshness` gives its age; `trust_class` says how much to trust it. Put these in the
  assistant's prompt so its answer can cite them.
- **Refusals are explicit.** Every refusal is
  `{"code": ..., "message": ..., "request_id": ..., "retryable": ...}`. `400 INVALID_REQUEST`
  means the body did not match the contract, `401 UNAUTHENTICATED` means the identity or
  signature failed, `403 POLICY_DENIED` means the assistant asked for something its job does not
  allow, and `409 CONTEXT_STALE` means you set `stale_behavior: "fail"` and a match was older
  than your `max_age_seconds`.

The [API contract](../packages/contracts/openapi.yaml) lists every route and field, and
[API shape](#api-shape) below explains them. The service can also store
and search assistant memory (`/v1/memories`), but not in the offline demo. A test runs this exact
file against the service, so the code and output above cannot drift.

## API shape

Workflows call a bounded contract. They cannot submit raw OpenSearch DSL or choose a tenant.

```http
POST /v1/context:retrieve
Authorization: Bearer <delegated identity>
X-Workflow-ID: pricing-assistant
X-Workflow-Revision: 4f2d9e1
X-Environment: development
X-Request-ID: req_demo_001
X-Trace-ID: trace_demo_001
Content-Type: application/json

{
  "query": "Why did item NS-100 miss its pricing target?",
  "corpora": ["pricing", "product", "approved-decisions"],
  "filters": {"brand": ["NORTHSTAR"], "market": ["US"]},
  "retrieval": {
    "mode": "hybrid",
    "candidate_limit": 100,
    "result_limit": 12,
    "rerank": false,
    "max_context_tokens": 6000,
    "max_age_seconds": 300
  },
  "purpose": "pricing-analysis",
  "session_id": "sess_demo"
}
```

The response includes bounded untrusted context, component ranks, stable citations, source and
index timestamps, age, trust class, policy decision ID, ranking version, and partial/degradation
status. Other routes: `POST /v1/context:batchRetrieve`, `POST /v1/memories`,
`POST /v1/memories:search`, `POST /v1/feedback`, `GET /v1/sources/{source}/freshness`,
`GET /health/live`, `GET /health/ready`, and `GET /metrics`.

## Security and trust model

- **Verified:** tenant and entitlement scope come only from a verified identity and a signed
  workload context (HMAC over the request headers with `ACS_SIGNING_SECRET`). User filters may
  narrow that scope but can never widen it. CDC writes use deterministic IDs and OpenSearch
  external versioning.
- **Assistant identity:** the stock entry point accepts either one demo token or an
  `ACS_ASSISTANTS` JSON array with a bearer token, subject, tenant, teams, and entitlements per
  assistant. Each token maps to its own `AuthenticatedPrincipal`; the request signature still
  comes from the trusted gateway. For SSO, rotating tokens, or an external identity provider,
  implement `BearerAuthenticator` and pass it to `create_app(authenticator=...)`.
- **Refuses rather than warns:** if OPA is unavailable or undecided, the retrieval endpoints refuse
  the request and readiness fails. An older change that arrives late never replaces a newer one or
  brings back a deleted record, and an equal-version conflict is reported rather than resolved by
  last-write-wins. In the agent examples, a missing tool call, stale or conflicting evidence, or a
  provider failure refuses to reserve.
- **Not protected:** a compromised host or operator, and anything the model provider you opt into
  does with the data sent to it. The local Compose stack disables some production controls (TLS,
  private networking, OpenSearch document/field security) to stay runnable on a laptop.
- **Verify a release:** v0.1.1 is the current tagged release and v0.1.0 is stale (it pins
  vulnerable `transformers` 5.17.0 and `wcmatch` 11.0.1). Check out a tagged commit, then run
  `make verify` and, with Docker, `make verify-ci` to add the OPA Rego tests, the 11,520-input
  parity suite, and the real-OpenSearch CDC and backup/restore proofs CI runs.

Read the [threat model](threat-model/README.md). See [SECURITY.md](../SECURITY.md) for reporting a
vulnerability.

## What the tests prove, and what they do not

- Permission filtering, citation, freshness, replay, ordering, and deletion rules: the unit,
  contract, and security suites under [`tests/`](../tests/), run by `make verify` with at least 90%
  line and branch coverage.
- Real OpenSearch and CDC behavior: the real-OpenSearch tests run in Dagger CI and locally in
  `make verify-ci`; `ACS_TEST_OPENSEARCH_URL` points them at a cluster, and without it they are
  skipped during a plain `make verify`.
- Retrieval quality: `make eval` writes JSON and Markdown evidence under [`reports/`](../reports/)
  and fails on unauthorized results, missing citations, or a relevance regression. The latency
  rows in that report aggregate checked-in corpus inputs; they are not measurements. Real measured
  latency (p50/p95/p99) and process peak RSS for the signed query path are in
  [`reports/performance.md`](../reports/performance.md), regenerated by `make benchmark` and
  enforced by a budget test in `make verify`. [`reports/performance-stack.md`](../reports/performance-stack.md)
  is the same measurement against real OPA and OpenSearch containers over the CDC projection
  path, regenerated by `make benchmark-stack`; it is labeled local evidence and makes no
  production SLO claim.
- The browser showcase: a Chromium Playwright test (`make ui`) against the real FastAPI app.
- The whole Docker stack, from a change in PostgreSQL to the answer an assistant gets:
  `make stack-demo`. CI runs it once a week, and on pull requests that touch the Docker setup, the
  policies, the indexer, or the demo.

They do **not** prove live CDC from the offline evaluator (that corpus records deterministic
results and never contacts OpenSearch), production capacity or SLOs, or the behavior of any real
model provider. The README quickstart uses the in-memory store, whose semantic search is a
deterministic stand-in, so it runs in exact-match (lexical) mode.

## CI ownership and code scanning

Repository-authored workflows stay thin: checkout of the exact commit followed by one Dagger
call. Dagger owns the quality, security, OpenSearch, OPA, browser, and full-stack gates. The central
CI policy also requires CodeQL's managed default setup to stay disabled, and it rejects independent
non-advisory check applications.

A pinned advanced CodeQL workflow would not fit that contract: it would add a repository-authored
job that runs `github/codeql-action` steps instead of the reviewed checkout→Dagger ingress, so the
fleet scan would report a non-Dagger workflow. The check application identity is not the blocker
(it is GitHub Actions, which the policy allows); the workflow ownership rule is. This repository
therefore does not add `.github/workflows/codeql.yml`, and CodeQL default setup remains disabled.
If a future central Dagger module adds a CodeQL gate, it can be called from the same thin ingress
like the OPA and OpenSearch proofs.

## The offline demo

`make demo` starts the real FastAPI app (`agentic_context_service.demo`) on
http://127.0.0.1:8090 and opens its page in your browser. It swaps exactly two dependencies:
OpenSearch becomes `testing.search_store.InMemorySearchStore`, which reuses the OpenSearch
adapter's own visibility check and ranks by shared words, and the OPA server becomes
`testing.policy.StaticPolicy`, which reads OPA's own data file
([`policies/context/data.json`](../policies/context/data.json)) and applies the rules in
`authz.rego`; `tests/unit/test_static_policy.py` replays the Rego test cases against it, and
the Dagger gate starts the pinned OPA image and checks that both give the same answer on 11,520
generated inputs (`tests/integration/test_policy_parity.py`). The same gate runs
`opa test policies/`. The
routes, signature check, and `GovernedContextService` are the production code. The page talks to
a small built-in gateway route (`POST /demo/api/ask`) that signs each request with a demo-only
key and forwards it to `POST /v1/context:retrieve`, then shows both the request and the response.

## The local showcase

This runs PostgreSQL, Debezium, Redpanda, OpenSearch, OPA, the API, and the indexer in Docker.
You need Docker with Compose v2, at least 4 GiB of memory for Docker, and `make`. `make up`
checks Docker's memory first and stops with a clear message if it is too small; set
`ACS_SKIP_MEMORY_CHECK=1` to try anyway. Every image is published for amd64 and arm64, so Apple
silicon runs it without emulation.

```bash
cp .env.example .env
make bootstrap
make up
make seed
make stack-demo
```

The deterministic `demo-retail` story (the demo brand is called `NORTHSTAR`) shows:

1. hybrid-ranked pricing context with citations;
2. a PostgreSQL update, a delete, a re-insert, and a change after PostgreSQL was killed, all flowing
   through real CDC;
3. the new source version and freshness becoming searchable;
4. a denied or filtered unauthorized persona;
5. session memory retrieved later as non-authoritative context;
6. trace, metrics, audit, and evaluation evidence.

`make stack-demo` exits nonzero if an expectation is not met. Stop the stack without deleting named
volumes with `make down`. See [operations](operations.md) for health checks and playbooks.

The dashboard at `http://localhost:8080/showcase/` is an observation surface; see the
[showcase boundary](architecture/README.md#showcase-boundary).

### Browser test

```bash
make ui-install
make ui
```

This browser test is separate from `make verify`, so a normal library or CDC check does not
download a browser. CI runs it for every pull request and push to `main`. To run the same flow
against the running Compose stack, including the idempotent fulfillment-promise mutation, its CDC
projection, a bounded proposal, explicit human approval, and a deterministic transaction trace:

```bash
PLAYWRIGHT_BASE_URL=http://127.0.0.1:8080 PLAYWRIGHT_LIVE_CDC=1 make ui
```

The local demo transaction adapter is a no-op; it never creates a real order.

## Configuration

Settings are environment variables loaded from an ignored `.env` (template:
[`.env.example`](../.env.example)). Secrets go only in `.env`, never in the repository. Most use
the `ACS_` prefix; `OPENROUTER_API_KEY` and `OTEL_EXPORTER_OTLP_ENDPOINT` keep their standard
names. The table lists every knob with its safe default.

| Variable | Default | What it changes |
| --- | --- | --- |
| `ACS_ENVIRONMENT` | `development` | Deployment environment label used in request identity and policy |
| `ACS_OPENSEARCH_URL` | `http://localhost:9200` | Search index endpoint |
| `ACS_OPA_URL` | `http://localhost:8181` | Policy decision endpoint |
| `ACS_OPENSEARCH_INDEX_PREFIX` | `context` | Index and alias prefix (lowercase letters, digits, hyphens) |
| `ACS_REQUEST_TIMEOUT_SECONDS` | `2.0` | OPA request timeout, at most 30 seconds |
| `ACS_EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | Embedding model for semantic search |
| `ACS_SIGNING_SECRET` | required (at least 32 characters) | HMAC key for signed workload-context headers |
| `ACS_DEMO_TOKEN` | required unless `ACS_ASSISTANTS` is set | Bearer token for the local demo principal |
| `ACS_ASSISTANTS` | unset | JSON array of per-assistant identities (token, subject, tenant_id, teams, entitlements); replaces `ACS_DEMO_TOKEN` |
| `ACS_DEMO_SUBJECT` | `demo-analyst` | Subject of the local demo principal |
| `ACS_DEMO_TENANT_ID` | `demo-retail` | Tenant of the demo principal |
| `ACS_DEMO_TEAM_ID` | `pricing` | Team of the demo principal |
| `ACS_DEMO_ENTITLEMENTS` | `pricing-analysis,fulfillment-analysis,customer-support,memory-management` | Comma-separated entitlements for the demo principal |
| `ACS_KAFKA_BOOTSTRAP_SERVERS` | `localhost:19092` | CDC event stream |
| `ACS_KAFKA_TOPICS` | `catalog.public.pricing_rules,fulfillment.public.fulfillment_rules` | Allowlisted CDC topics |
| `ACS_KAFKA_GROUP_ID` | `agentic-context-indexer-v1` | Indexer consumer group |
| `ACS_KAFKA_DLQ_TOPIC` | `context.dlq` | Dead-letter topic for failed CDC events |
| `ACS_SHOWCASE_EVENTS_TOPIC` | `context.showcase.events` | Display-safe showcase event topic |
| `ACS_SHOWCASE_KAFKA_GROUP_ID` | `agentic-context-showcase-v1` | Showcase consumer group |
| `ACS_SHOWCASE_DATABASE_DSN` | unset | Optional PostgreSQL DSN for showcase persistence; Compose sets it |
| `ACS_SHOWCASE_AGENT_MODE` | `deterministic` | `deep` enables the optional live model proposal |
| `ACS_AGENT_MODEL` | unset | `openrouter:` model identifier for `deep` mode |
| `OPENROUTER_API_KEY` | unset | Provider key for `deep` mode |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | Optional OTLP gRPC endpoint for traces |

All settings are defined in
[`settings.py`](../src/agentic_context_service/config/settings.py), except the standard-named
OTLP endpoint, which [`bootstrap.py`](../src/agentic_context_service/bootstrap.py) reads directly.

## What leaves your machines

Nothing by default. The offline demo makes no network calls (the test suite blocks network access).
In the Docker version, OPA and Redpanda would normally contact their makers; the Compose file turns
that off.
Only if you switch the optional live AI mode on (`ACS_SHOWCASE_AGENT_MODE=deep`) do the demo task
and the cited facts its two read-only lookup tools return go to the OpenRouter model you
configure, with your own key.

## Shipped and planned

**Shipped** (v0.1.1 and current `main`): hybrid retrieval with permissions, citations, and
freshness; the PostgreSQL → Debezium → Redpanda → OpenSearch projection; non-authoritative memory;
the local Compose showcase; offline fixture and measured query-path evidence; a measured
production-stack query path against real OPA and OpenSearch; verified logical backup and restore
for the index families; and the bounded agent examples.

**Planned (not shipped):** high availability and cluster sizing, automated snapshots to durable
storage and disaster recovery, a reranker (only if evaluation shows material gains), memory
correction and erasure, SDKs, signed policy bundles, and a production Helm example. See
[ROADMAP.md](../ROADMAP.md).

It does not turn OpenSearch into a transactional system of record, promise synchronous CDC
visibility, execute business transactions, promote memory autonomously, or require Kubernetes.

## All the docs

- **Understand it:** [five-minute version](architecture/README.md),
  [interactive map](architecture/index.html) (open it in your browser from a clone),
  [full specification](specification.md), and [design decisions](adr/).
- **Call it:** [API contract](../packages/contracts/openapi.yaml) and [examples](../examples/).
- **Run it:** [operations](operations.md), [backup and recovery](backup-recovery.md), and the
  [threat model](threat-model/README.md).
- **Measured speed:** [offline](../reports/performance.md) and
  [full version](../reports/performance-stack.md).
- **Work on it:** [getting started](GETTING_STARTED.md), [contributing](../CONTRIBUTING.md),
  [changelog](../CHANGELOG.md), and [roadmap](../ROADMAP.md).
- **Security and license:** [report a problem](../SECURITY.md), [license](../LICENSE), and
  [third-party notices](../THIRD_PARTY_NOTICES.md).
