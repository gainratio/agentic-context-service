# Getting started for developers

This takes you from a fresh clone to the browser demo, a green local build, and your first
change. Every command here was run on macOS (Apple silicon) from a fresh clone of the branch on
2026-10-15. Times are from that run, with uv and Playwright caches already warm; a first run on a
new machine downloads Python (3.13 or newer), the packages, and Chromium, which takes a few minutes.

## 1. Prerequisites

| Tool | Version | How to get it |
| --- | --- | --- |
| `git` and `make` | any | Preinstalled on macOS and most Linux systems. Every `make` target is a thin wrapper around `uv run poe <task>`. |
| [uv](https://docs.astral.sh/uv/) | 0.8 or later | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| Python | 3.13+ (`>=3.13`) | You do not need to install it. `uv` downloads a compatible Python on first sync if your system Python is different. |
| Node.js + npm | Node 22 or later | Only for the browser tests (`make ui`). |
| Docker with Compose v2 | recent, with at least 4 GiB of memory | Only for the full local stack (`make up`). Redpanda reserves 768 MiB and OpenSearch about 1 GiB; give Docker Desktop 4 GiB under Settings > Resources. `make up` refuses a smaller Docker VM; `ACS_SKIP_MEMORY_CHECK=1 make up` skips that check. |
| [Dagger](https://docs.dagger.io/) | 0.21.8 | Optional. Only to run the exact CI container locally. |

Local traps we actually hit:

- **Plain `uv sync` is not enough for the full check.** It skips the optional `agent` extra, and
  one unit test then fails with `ModuleNotFoundError: No module named 'pydantic_ai'`. Use
  `make bootstrap` (which runs `uv sync --all-extras --all-groups`).
- **Ports.** `make demo` uses 8090 (if it is busy, the demo says so; run `uv run acs-demo --port 8095`), and `make ui` starts its own servers on 8081 and 8091. The
  Docker stack binds 8080, 5432, 9200, 19092 and others, and its Compose project is always named
  `agentic-context-service`, so only one checkout's stack can run at a time. Stop another one with
  `make down` in that checkout.
- **Run `make` from the repository root.** The demo reads the policy tables from
  `policies/context/data.json` relative to where you start it.

## 2. Clone, install, and see it work

```bash
git clone https://github.com/gainratio/agentic-context-service.git
cd agentic-context-service
make bootstrap
make demo
```

`make bootstrap` took under a second with a warm cache. `make demo` was serving 3 seconds later
and opened http://127.0.0.1:8090/demo/ in the default browser. The terminal shows:

```text
Demo running at http://127.0.0.1:8090/demo/ (press Ctrl+C to stop)
```

Press Ctrl+C in the terminal to stop it. On a machine with no browser, such as a server or a
container, open the printed address yourself. On a bare Linux image, install `curl` and
`ca-certificates` first; without them the uv download and `git clone` fail.

The page tells a short story. Demo Retail is a made-up shoe shop with two AI assistants: one
helps its pricing team, one answers customers at the help desk. A second shop, Other Retailer,
uses the same service. Between them the service holds seven records: pricing rules, a product
fact, a return policy, an approved sale, a finance note, and a board plan. Click the buttons:

1. **The pricing assistant asks for a discount limit.** The 20% rule comes back first, with where
   it came from: record `NS-100` in the catalog database, version 7, two hours old. The finance
   note and the board plan are set aside.
2. **The customer help assistant asks the same discount question.** It does not get the internal 20% rule. It
   gets the approved 15% sale, which the help desk may quote.
3. **Another shop's assistant asks the same discount question.** It gets only its own shop's rule.
4. **The customer help assistant asks about returns.** It gets the return policy, which only the
   help desk may read.
5. **The customer help assistant tries to open pricing rules.** Refused with `403
   POLICY_DENIED`. Asking for more than its job allows never gets it more.

With the demo still running, call the API from a second terminal the way an assistant would:

```bash
uv run python examples/client/ask_the_service.py
```

It prints three cited passages, starting with
`NS-100 discount limit: at most 20% off list price without pricing-lead approval.`
Stop the demo with Ctrl+C.

There is also a smaller version of the same check that runs in the terminal, with no browser and no
server:

```bash
uv run python examples/quickstart/governed_retrieval.py
```

```text
published 3 records: a pricing rule, a finance-only note, another company's rule
pricing-analysis asks "What is the discount limit for NS-100?" -> 1 result(s)
  NS-100 may be discounted at most 20% without pricing-lead approval.
  source: postgres://catalog/NS-100 v7, 90s old, trust: verified
customer-support asks "What is the discount limit for NS-100?" -> 0 result(s)
```

## 3. The full check (what CI runs)

```bash
make verify
```

CI runs the same checks inside a Dagger container: it checks the exact commit, runs
`python -m scripts.validate_contracts`, then `uv run poe verify`, then `opa test policies/` and
the 11,520-input real-OPA parity suite. `make verify` runs formatting and lint (Ruff), strict type
checks (mypy), a complexity limit (xenon, grade A), contract validation, unit and contract tests
with at least 90% line and branch coverage (including the measured query-path latency and peak-RSS
budget test), integration tests (one starts the demo command on a real port; the OPA comparison is
skipped unless `ACS_OPA_PARITY_URL` is set), BDD scenarios, security scans (Bandit and pip-audit),
and the offline retrieval evaluation. It takes about 20 seconds and needs no Docker. With Docker,
`make verify-ci` adds the two OPA suites and the real-OpenSearch integration proofs (CDC
tombstones plus a backup/restore round-trip); those are the checks `make verify` omits and they
need Docker.
`make benchmark` regenerates the measured performance report, and `make benchmark-stack` does the
same against real OPA and OpenSearch containers. The tests ignore any `.env` file, so it is safe to
run them after trying the Docker stack.

The test lines in a passing run look like this:

```text
====================== 342 passed, 5 deselected in 3.45s =======================
================= 1 passed, 2 skipped, 55 deselected in 0.98s ==================
============================== 2 passed in 0.71s ===============================
Evaluation PASS: 3 queries -> .../reports/evaluation.json
```

The browser tests are a separate check (CI runs them as their own workflow). They drive the demo
page and the full-stack dashboard in Chromium; the demo tests also fail on any browser console
error:

```bash
make ui-install   # once: npm ci + Playwright's Chromium
make ui
```

`make ui-install` took 1 second with Chromium already downloaded, and `make ui` took 3 seconds,
ending in `5 passed`.

## 4. Map of the code

| Path | What it is |
| --- | --- |
| `src/agentic_context_service/domain/models.py` | The core data types: documents, change events, queries, results, citations. No vendor imports. |
| `src/agentic_context_service/application/` | The behavior: `retrieval.py` (permission filtering, hybrid ranking, freshness), `ingestion.py` (applying change events), `memory.py` (assistant memory). |
| `src/agentic_context_service/ports/` | Small `Protocol` interfaces the application depends on. |
| `src/agentic_context_service/adapters/` | Real implementations: OpenSearch, OPA, embeddings, telemetry, and `service.py`, which applies the policy decision before every storage call. |
| `src/agentic_context_service/api/` | The FastAPI routes (`app.py`), request signing (`request_context.py`), and the full-stack dashboard. |
| `src/agentic_context_service/demo/` | The offline browser demo: `scenario.py` (the made-up company, its records and assistants), `app.py` (wiring plus the small signing gateway the page calls), `cli.py` (`make demo`), and `static/` (the page). |
| `src/agentic_context_service/testing/` | Offline stand-ins used by tests, the demo, and the quickstart: `search_store.py` (for OpenSearch), `policy.py` (for OPA), and the in-memory store and fixed clock. |
| `src/agentic_context_service/bootstrap.py`, `indexer.py` | Where the API and the indexer are wired together from real adapters. |
| `policies/` | The OPA policy (`authz.rego`) and its data tables (`data.json`) that decide what each caller may see. |
| `examples/` | `client/` (the client shown in [Architecture](ARCHITECTURE.md#use-it-in-your-own-code)), `quickstart/` (terminal check), and two AI agent examples. |
| `deploy/compose/`, `connectors/` | The local Docker stack and the Debezium/OpenSearch configuration. |
| `tests/` | `unit/`, `integration/`, `contract/`, `security/`, `repository/` (README and repo rules), `bdd/` (with `features/`), and `e2e/` (Playwright). |

## 5. Make your first change

A typical small change is a retrieval rule. Today a record whose age is exactly the caller's
`max_age_seconds` still counts as fresh (`age > max_age_seconds` drops it only after that).
Say you want the limit to be exclusive instead.

1. Create a branch: `git checkout -b fix/exclusive-freshness-limit`.
2. Write the failing test first, in `tests/unit/test_retrieval.py`. The file has a `doc(...)`
   helper that builds a document of a given `age_seconds`, a `seed(...)` helper that stores it, and
   a `query(...)` helper that builds the question.
   Follow `test_retriever_enforces_tenant_corpus_purpose_filters_and_freshness`: seed a document
   with `age_seconds=300`, query with `max_age_seconds=300`, and expect no result.
3. Run just that file and watch the new test fail:

   ```bash
   uv run pytest tests/unit/test_retrieval.py -q
   ```

   It runs 6 tests in under a second before you add yours.
4. Change the rule in `src/agentic_context_service/application/retrieval.py`. Freshness is
   decided in `_too_old`, and the other visibility rules are in `_eligible` just above it.
5. Run the file again until it passes, then run `make verify` before you push.

If the change touches the API contract, also update
[`packages/contracts/openapi.yaml`](../packages/contracts/openapi.yaml). If it changes a
significant design decision, add an ADR under [`docs/adr/`](adr/). If it changes what the demo
page shows, update `tests/e2e/demo.spec.mjs` and run `make ui`.

## 6. Open a pull request

- **Branch names** follow the commit type: `feat/...`, `fix/...`, `docs/...`, `ci/...`,
  `chore/...`. Commit messages use the same prefixes (`fix: require deep agent tool calls ...`).
- **CI checks** on every pull request: `Dagger` (it checks the exact commit, runs
  `python -m scripts.validate_contracts`, then `make verify` in a container, then `opa test
  policies/` and a check that the offline policy stand-in answers exactly like a real OPA server),
  `Showcase UI` (the `make ui` browser tests), `Security evidence` (an SBOM and Bandit), and
  `GitGuardian Security Checks` (secret scanning). Run `make verify-ci` locally with
  Docker to mirror the complete set. A pull request that touches the Docker setup, the policies,
  the code in `src`, or the demo also gets `Full stack`, which runs `make stack-demo`.
- **Reviewers look for** a test that failed before the change, no drop below 90% coverage, thin
  API routes with logic in `application/`, no new way for a caller's filters to widen what policy
  allows, and no tokens, secrets, or raw sensitive queries in logs. Use synthetic data only.

See [CONTRIBUTING.md](../CONTRIBUTING.md) for the short version, and the
[specification](specification.md) for the full engineering contract.
