# Changelog

All notable changes follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and semantic
versioning.

## [Unreleased]

### Added

- Real-OpenSearch proofs now run in the canonical Dagger gate and in `make verify-ci`: the
  shipped CDC/tombstone integration test and a backup/restore round-trip run against a pinned
  OpenSearch service container. The local gate is `python -m scripts.opensearch_gate`.
- Verified logical backup and restore for the institutional, memory, and evidence index
  families (`scripts/backup_restore.py`), including tombstones and original external versions.
  Restores require an empty target prefix and re-check counts, tombstone counts, and a manifest
  SHA-256. The runbook covers what is backed up, what is not, restore procedure, and RPO/RTO
  expectations in `docs/backup-recovery.md`.
- Production-stack performance evidence: `scripts/benchmark_stack.py` projects CDC rows through
  `CdcNormalizer` and `IndexerProcessor` into real OpenSearch, runs the production API core
  against a real OPA server, and reports p50/p95/p99 latency, throughput, and API peak RSS.
  `make benchmark-stack` regenerates `reports/performance-stack.*`; a small measured guard runs
  in Dagger CI. The report is labeled local evidence, not a production SLO claim.
- Multi-assistant identity: `ACS_ASSISTANTS` accepts a JSON array of per-assistant bearer tokens,
  subjects, tenants, teams, and entitlements. The stock entry point resolves each token to its own
  principal; `ACS_DEMO_TOKEN` remains the single-assistant default.
- `make stack-demo` now also deletes a row, changes another one, and writes the deleted row again. It
  does this twice, and checks each time that search follows. It also takes a job off a row with a long
  text and gives it back, and checks that the text is still whole. Then it takes the job off while
  the text grows to more than 1 MB, and checks that the row leaves search. Last, it kills
  PostgreSQL and checks that a later change still arrives.
- CI runs `make stack-demo` on the whole Docker stack once a week, and on pull requests that touch the
  Docker setup, the policies, the code in `src`, or the demo. No check had ever started PostgreSQL,
  Debezium, and Redpanda, so a delete could stop the copying without anyone noticing.

### Changed

- **`context.dlq` has a new format.** A message the indexer can't use is now kept there exactly as it
  arrived. The Kafka header `reason` says what is wrong with it, and `origin` says where it was
  (`topic/partition/offset`). Before, it was wrapped in a JSON object with `event` and `reason`. A
  message that is already as large as Kafka allows leaves only the two headers.
- **A record leaves search when its newest change can't be used.** Before, the old version stayed,
  although the new one may forbid what it allows. Once you correct the row, it is back.
- **The connectors now change a setting of the tables they read.** They run
  `ALTER TABLE … REPLICA IDENTITY FULL`, so that PostgreSQL sends the whole row with every change. If
  other programs use your table all the time, run that command yourself first, at a quiet moment, as
  [the guide](docs/ARCHITECTURE.md#use-your-own-data) says.
- **A row whose `content` has more than 128,000 characters is refused.** It was in search before,
  but no answer could hold it.
- Debezium's messages no longer hold the row as it was before a change (`before`).
- The indexer keeps the vectors of the last 2,000 rows it has seen. Before, it kept every one, so it
  needed more and more memory.
- `packages/contracts/jsonschema/canonical-document.schema.json` now says what is kept of a deleted
  row: its key and when it was deleted, and none of its text.
- The showcase workflow's check context is now `Showcase UI` (was `Chromium showcase proof`), so
  branch protection can require the workflow's user-facing name.
- CI documentation records why this consumer does not add an advanced CodeQL workflow: every
  repository-authored workflow must remain checkout followed by one Dagger call, so a
  `github/codeql-action` job would fail the fleet workflow contract. CodeQL default setup stays
  disabled.
- Dagger CI and `make verify-ci` documentation now describe the real-OpenSearch and
  production-stack benchmark proofs.
- The products in the demo data have new names, such as `DEMO-104`. After an upgrade, run
  `make seed` once to add them. The old ones stay in your database.

### Fixed

- **A deleted row now leaves search, and the changes after it still arrive.** Deleting a row in the
  source database used to leave its text searchable and stop every later update:
  - Debezium sends an empty message after each delete. The indexer could not read it, and
    restarted on it for ever.
  - With PostgreSQL's default settings a delete carries only the row's key. The indexer refused it
    as incomplete.
  - With `REPLICA IDENTITY FULL`, OpenSearch refused the delete marker, because its vector was all
    zeros.
  - A row deleted while Debezium was still reading the table for the first time would have stayed.

  If you deleted rows with an earlier version, they may still be in search, and the copying may
  have stopped. These commands repair both. The last one reads everything Kafka still holds (seven
  days by default) once more. Press Ctrl-C when the rows are gone. [Here is how to see how far it
  is](docs/operations.md#failure-playbooks).

  ```sh
  make down
  git pull --autostash
  make up
  docker compose -f deploy/compose/docker-compose.yml run --rm \
    -e ACS_KAFKA_GROUP_ID=reread-$(date +%s) indexer
  ```
- **A long text stays whole when another column of its row changes.** PostgreSQL leaves a text of more
  than about 2 KB out of a change that doesn't touch it. Search then held
  `__debezium_unavailable_value` in place of the text. [Here is how to find such records and get their
  text back](docs/operations.md#failure-playbooks).
- **Copying goes on after PostgreSQL or your computer was restarted.** Debezium gives up when
  PostgreSQL is away for more than about ten seconds. From then on nothing was copied from that
  database, Docker still said "healthy", and `make up` didn't help. The Docker stack now starts
  Debezium's failed task again by itself, and doesn't call Debezium healthy until it runs. If you run
  Kafka Connect yourself, [here is what to watch](docs/operations.md#failure-playbooks).
- When Kafka Connect refuses a connector file, for example because of a wrong password, the log of
  `debezium-init` now says why. Docker Compose showed an empty one.
- **A row that outgrows a Kafka message, 1 MB, no longer stays in search as it was.** Debezium
  dropped such a change, and only its log said so. If the same change took a job off the row,
  assistants with that job still found the old version. Now Debezium cuts a long text, and the row
  leaves search. [One limit remains](docs/operations.md#failure-playbooks).
- After you take a new version of the code, `make up` now builds and starts it. Before, it went on
  with the old one.
- One message that can't be used no longer stops the indexer, or the reader behind the showcase page.
  The indexer sets it aside in `context.dlq` and goes on. While OpenSearch is down or full, or its
  index is closed, nothing is set aside: the same message is read again until it works, as before.
  A row that fails in an ingest pipeline you added yourself is set aside, though.
- **Good changes are no longer set aside after a crash.** Debezium sends its last changes once more
  when it or PostgreSQL was killed. The indexer took each for a contradiction and put it into
  `context.dlq`: 72 of them in one test. Search stayed right.
- A restored backup can be searched. `scripts/backup_restore.py` put back every document, but into an
  index with other field types than `connectors/opensearch/index-template.json`, so every question
  asked through the API found nothing.
- The production-stack benchmark timed searches that found nothing, for the same reason. It now fails
  when a search finds nothing, and `reports/performance-stack.*` has been measured again, on a busy
  machine. The report says how busy.
- `make up` no longer fails now and then on a fresh clone with "container
  agentic-context-service-api-1 is unhealthy". The API and the indexer make the same indexes when
  they start, and the slower one used to stop because an index was already there. Now it uses it.
- The optional `SentenceTransformerEmbedder` now loads its model once and serializes model
  encoding across concurrent requests. Concurrent lazy loads and concurrent `encode` calls from
  the API's thread pool could crash the server process, which the production-stack benchmark
  exposed.
- The real-OpenSearch test waits for cluster readiness without passing a string `timeout` that
  the async OpenSearch client treated as a numeric HTTP timeout.

## [0.1.1] - 2026-12-23

### Added

- Real measured query-path performance evidence: `scripts/benchmark.py` replays the checked-in
  evaluation corpus through the signed `POST /v1/context:retrieve` route using the production
  FastAPI app, HMAC verification, and `GovernedContextService` with `StaticPolicy`, then records
  p50/p95/p99 latency and process peak RSS. Generated evidence lives in `reports/performance.*`,
  `make benchmark` regenerates it, and a budget test runs in `make verify`.
- `make verify-ci`, `opa-test`, and `opa-parity` run the same pinned OPA image, Rego test suite,
  and 11,520-input real-OPA parity suite that Dagger runs. `make verify` now also runs
  `scripts.validate_contracts`, so the local checks cover the repository gate except those two
  OPA suites.
- `.env.example` and the architecture configuration table document every `ACS_*` setting plus
  `OPENROUTER_API_KEY` and `OTEL_EXPORTER_OTLP_ENDPOINT`, with safe defaults and purpose.

### Changed

- Renamed `AGENTS.md` to canonical `CLAUDE.md` and added `## Under the hood (for developers)`
  source-layout overview in `README.md`.
- The offline evaluation now labels its latency rows as corpus inputs
  (`corpus_latency_ms`, `p50_corpus_latency_ms`, `p95_corpus_latency_ms`) instead of presenting
  them as measurements.
- `README.md` and `docs/ARCHITECTURE.md` state that v0.1.1 is the current tagged release and
  that v0.1.0 is stale; the package and API version are now 0.1.1.
- Architecture-map links in the README point at the paths they name (`src/`, `policies/`,
  `connectors/`, `deploy/`).
- Documented the CPU-`torch` `pip-audit` limitation, recorded the reason for the `PLR0913`
  suppression in `showcase_events.py`, and aligned the developer/agent instructions with the
  new local check.

### Security

- v0.1.1 supersedes the v0.1.0 tag, whose lockfile pins vulnerable `transformers` 5.17.0 and
  `wcmatch` 11.0.1. Use v0.1.1 or later.

## [0.1.0] - 2026-11-10

### Added

- `make demo` opens an offline browser demo: three assistants from two companies ask questions
  through the real API, signature check, and policy enforcement, with no API key or Docker. The
  page shows each signed request, the cited answer, and why every other record stayed hidden.
- `examples/client/ask_the_service.py`, the README's "Use it in your own code" client, run by a
  test against the service so the snippet and its output cannot drift.
- `testing.InMemorySearchStore` and `testing.StaticPolicy`, offline stand-ins for OpenSearch and
  OPA for consumer tests. The Dagger gate now runs `opa test policies/` (the Rego tests never ran
  in CI before) and checks `StaticPolicy` against a real OPA server on 11,520 inputs.
- Initial governed context-plane contracts, deterministic retail fixtures, OPA policy, local
  Compose topology, evaluation evidence, threat model, operations guide, and architecture ADRs.
- Offline quickstart example (`examples/quickstart/governed_retrieval.py`) and a README contract
  test that pins the first screen, links, and the example's real output.

### Changed

- **Breaking for local scripts:** the Docker walkthrough formerly run by `make demo` is now
  `make stack-demo`; `make demo` is the browser demo.
- README follows the portfolio template; the package description is now the README tagline.

### Fixed

- The local quickstart (`make up && make seed && make demo`) works again on Apple silicon: OPA
  now runs the multi-arch `openpolicyagent/opa:1.8.0-static` image natively instead of the
  amd64-only image under emulation, where it crashed with SIGSEGV and stayed unhealthy.
- `make demo` step 6 no longer creates a memory that has already expired, and step 1 waits
  through the API's cold first query instead of failing on a 10-second socket timeout.
- `make` targets ignore another project's activated `VIRTUAL_ENV`.
- The test suite ignores a developer's local `.env`, so `make verify` passes after the
  quickstart's `cp .env.example .env`.

### Changed

- `POST /v1/memories` rejects an `expires_at` that is not a future, timezone-qualified ISO 8601
  string (including one equal to now, or a bare epoch number) with `400 INVALID_REQUEST`. It
  previously stored the memory, answered `created`, and then never returned it from search.
- The OPA image is pinned by the digest of its multi-arch index.
- README and getting-started docs state the 4 GiB Docker memory minimum and drop the stale
  "run `make verify` without a `.env`" workaround.
