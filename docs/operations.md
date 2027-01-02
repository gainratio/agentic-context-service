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

`make down` preserves named volumes. `make clean` removes only generated local artifacts. To erase
the synthetic local data intentionally, run `docker compose -f deploy/compose/docker-compose.yml
down --volumes` yourself; this destructive action is deliberately not hidden in a Make target.

## Taking a new version

```bash
make down
git pull --autostash
make up
```

`--autostash` keeps what you have changed yourself, for example to add a table of your own. Without
it, Git can refuse the new version, and `make up` then starts the old one.

`make up` builds the new version, and your data stays. Don't skip `make down`: Debezium can hang when
the services around it are replaced while it runs. If you come from 0.1.1 or earlier and have deleted
rows, run the replay below as well. Without it, some of those rows can stay in search.

## Health and inspection

- API liveness: `curl --fail http://localhost:8080/health/live`
- API readiness: `curl --fail http://localhost:8080/health/ready`
- OpenSearch: `curl --fail http://localhost:9200/_cluster/health`
- Debezium: `curl --fail http://localhost:8083/connectors/agentic-context-retail/status`. No
  `state` in the answer may be `FAILED`.
- OPA: `curl --fail http://localhost:8181/health`
- Prometheus: <http://localhost:9090>
- Traces in v1: `docker compose -f deploy/compose/docker-compose.yml logs otel-collector`

## Failure playbooks

**OPA unavailable:** API readiness must fail and governed endpoints must return the stable policy
dependency error. Do not bypass policy. Restore OPA/bundle and verify deny/allow probes.

**CDC lag:** compare PostgreSQL WAL, connector status, Redpanda offsets, indexer logs, control
checkpoint, and source freshness endpoint. Never manually advance a checkpoint. Replay only after
the write path is healthy.

**PostgreSQL or the computer was restarted:** Debezium gives up when PostgreSQL is away for more than
about ten seconds, and nothing is copied until
[its connector is restarted](https://debezium.io/documentation/reference/3.2/connectors/postgresql.html#postgresql-becomes-unavailable).
In the Docker version, the service `debezium-restart` does that within about 30 seconds after
PostgreSQL is back. Until then `docker compose ps` doesn't call Debezium healthy.

If you run Kafka Connect yourself, watch the `state` of each task in
`GET /connectors/<name>/status`. When it says `FAILED`, this starts it again:

```bash
curl -X POST 'http://localhost:8083/connectors/agentic-context-retail/restart?includeTasks=true&onlyFailed=true'
```

**A connector file has a mistake:** if Kafka Connect refuses the file, `make up` fails and names
`debezium-init` or `fulfillment-debezium-init`. The log of that service says why:

```bash
docker compose -f deploy/compose/docker-compose.yml logs debezium-init fulfillment-debezium-init
```

Some mistakes show only when the connector starts, so `make up` can still succeed. Debezium is
unhealthy a moment later, and `trace` in the connector's status says why. Correct the file, and run
`make up`. If that still calls Debezium unhealthy, run it again, because Docker only looks every few
seconds.

**DLQ:** the Kafka topic `context.dlq` keeps each message the indexer couldn't use, exactly as it
arrived. The header `reason` says what is wrong with it, and `origin` says where it was
(`topic/partition/offset`). The record has left search, because its old version may allow what the
refused one forbids. Correct the row in the source database, and it is copied again. This lists the
row and the reason of each refused change. If none has been refused yet, it answers
`UNKNOWN_TOPIC_OR_PARTITION`:

```bash
docker compose -f deploy/compose/docker-compose.yml exec redpanda \
  rpk topic consume context.dlq --offset :end --format '%k %h{%k: %v  }\n'
```

**A change that is not in `context.dlq` either:** Debezium can't send more than 1 MB at once. It
cuts each long text to fit, but a row with several of them, or with a very long list, can still be
too large. Debezium then skips the change, and search keeps the version before it. Only its log says
so, and it doesn't name the row:

```bash
docker compose -f deploy/compose/docker-compose.yml logs debezium | grep RecordTooLarge
```

This lists the rows that may be too large. Make such a row smaller, or delete it to take it out of
search:

```bash
docker compose -f deploy/compose/docker-compose.yml exec postgres psql -U context -d context \
  -c 'SELECT sku FROM pricing_rules WHERE octet_length(pricing_rules::text) > 1000000'
```

**A text that reads `__debezium_unavailable_value`:** version 0.1.1 and earlier could put this in
place of a long text when another column of its row changed. List the records that have it, then
change each row once, for example with `UPDATE pricing_rules SET source_version = source_version + 1
WHERE sku = '…'`. Its text comes back.

```bash
curl -s 'http://localhost:9200/context-institutional-read/_search?size=100&q=content:__debezium_unavailable_value&filter_path=hits.hits._source.source.uri'
```

**Replay:** to apply everything Kafka still holds (seven days by default) once more, run a second
indexer, and press Ctrl-C when it has caught up. Each run needs a new group name, so the command
puts the time into it. A change that is older than what search holds is ignored, so nothing goes
back in time.

```bash
docker compose -f deploy/compose/docker-compose.yml run --rm \
  -e ACS_KAFKA_GROUP_ID=reread-$(date +%s) indexer
```

It says that it can't reach the Hugging Face Hub. That is harmless, because the model is in the
image. Once the model is loaded, it prints nothing more. In a second terminal, this shows how many
messages it still has to read, as `TOTAL-LAG`. With the demo's data, that is 0 after about half a
minute:

```bash
docker compose -f deploy/compose/docker-compose.yml exec redpanda \
  rpk group describe --print-summary --regex 'reread-.*'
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
