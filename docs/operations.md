# Operations

## Local lifecycle

```bash
make bootstrap
make up
make seed
make stack-demo
make eval
make down
```

To take a new version, run `git pull` and then `make up`, which builds it and keeps your data.
`make down` preserves named volumes. `make clean` removes only generated local artifacts. To erase
the synthetic local data intentionally, run `docker compose -f deploy/compose/docker-compose.yml
down --volumes` yourself; this destructive action is deliberately not hidden in a Make target.

## Health and inspection

- API liveness: `curl --fail http://localhost:8080/health/live`
- API readiness: `curl --fail http://localhost:8080/health/ready`
- OpenSearch: `curl --fail http://localhost:9200/_cluster/health`
- Debezium: `curl --fail http://localhost:8083/connectors/agentic-context-retail/status`
- OPA: `curl --fail http://localhost:8181/health`
- Prometheus: <http://localhost:9090>
- Traces in v1: `docker compose -f deploy/compose/docker-compose.yml logs otel-collector`

## Failure playbooks

**OPA unavailable:** API readiness must fail and governed endpoints must return the stable policy
dependency error. Do not bypass policy. Restore OPA/bundle and verify deny/allow probes.

**CDC lag:** compare PostgreSQL WAL, connector status, Redpanda offsets, indexer logs, control
checkpoint, and source freshness endpoint. Never manually advance a checkpoint. Replay only after
the write path is healthy.

**DLQ:** the Kafka topic `context.dlq` keeps each message the indexer couldn't use, exactly as it
arrived. The header `reason` says what is wrong with it, and `origin` says where it was
(`topic/partition/offset`). Correct the row in the source database, and it is copied again.

**Replay:** to apply everything Kafka still holds (seven days by default) once more, run a second
indexer under a group name that is new, and press Ctrl-C when it has caught up. A change that is
older than what search holds is ignored, so nothing goes back in time.

```bash
docker compose -f deploy/compose/docker-compose.yml run --rm \
  -e ACS_KAFKA_GROUP_ID=reread-once indexer
```

**OpenSearch incident:** keep ingestion offsets safe, avoid dual writes, restore from tested backup
or shadow-reindex source snapshots, validate counts/hashes, then atomically move aliases.

**Unauthorized result:** treat as Sev-1 and follow the threat-model incident procedure.

The canonical storage contract is `connectors/opensearch/index-template.json` with
`context-institutional-read/write`; memory uses `context-memory-read/write`. Adapters must not invent
another prefix or mix memory into institutional indices. `python -m scripts.validate_contracts`
guards template versions and alias names; adapter contract tests guard the code side.

## Backup, restore, and upgrade

The shipped logical backup/restore path and its runbook are in
[backup and recovery](backup-recovery.md). It exports every document in the institutional,
memory, and evidence families, including tombstones and external versions, verifies a manifest
digest before writing, restores only into an empty prefix, and re-verifies counts and digests.
A real-OpenSearch round-trip test runs in CI.

A restore is not complete until alias, policy, count/hash reconciliation, erasure tombstones,
and checkpoint consistency pass. PostgreSQL, Kafka/consumer offsets, and OPA policy are not in
the logical archive and must be protected separately. Mapping changes use shadow indices and
atomic read alias movement; workflows never reference physical indices. High availability and
cluster sizing remain Phase 2.
