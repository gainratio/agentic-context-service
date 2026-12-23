# Backup, restore, and recovery

This runbook covers the service's durable search state. The databases behind CDC remain the
system of record; the index is a derived, rebuildable projection. The shipped path is a verified
**logical** backup and restore for the three OpenSearch index families.

## What is backed up

`python -m scripts.backup_restore backup` exports every document from:

- the institutional family (CDC canonical projections, including redacted delete tombstones);
- the memory family (assistant memory, including tombstones);
- the evidence family (feedback-derived evidence).

The archive is JSON Lines with one manifest line followed by one record per document. Each
record keeps the original document ID, `_source`, and OpenSearch external `_version`, so a
restore does not weaken replay/out-of-order protection. Tombstones are ordinary exported
documents and their counts are recorded separately. The manifest records per-family document
and tombstone counts and a SHA-256 digest over the canonical record payloads; a restore refuses
an archive whose manifest does not match its records.

Index templates, aliases, and the search pipeline are rebuilt by the service's normal schema
provisioning during restore. They are not stored in the archive.

## What is not backed up

The archive deliberately excludes:

- PostgreSQL source tables (the system of record; back these up with your normal database
  tooling);
- Redpanda/Kafka topics and consumer-group offsets, including the indexer checkpoint;
- the OPA policy bundle and policy data;
- API configuration, signing secrets, bearer tokens, TLS material;
- the local showcase ledger, which is derived display state.

A restore is complete only after the source databases are available, the indexer can resume, and
the restored index passes the verification described below. Replaying CDC is safe because writes
use deterministic IDs and external versions, and tombstones are retained.

## Backup procedure

```bash
uv run python -m scripts.backup_restore \
  --url http://localhost:9200 \
  backup --prefix context --output backups/context-$(date -u +%Y%m%dT%H%M%SZ).jsonl
```

`--url` may be omitted when `ACS_OPENSEARCH_URL` is set; `--prefix` defaults to
`ACS_OPENSEARCH_INDEX_PREFIX` (`context`). The command refuses malformed catalogue documents,
prints document and tombstone totals, and exits non-zero if it cannot complete.

The logical export scrolls each read alias at its own snapshot per family. It is not a
cross-family point-in-time snapshot of a busy cluster. For a consistent recovery point under
heavy writes, quiesce ingestion or use an OpenSearch snapshot repository; the logical archive is
suited to the service's reference deployment and small/medium clusters.

Store archives in encrypted, access-controlled storage with a retention policy and periodically
restore one into a scratch cluster. No scheduler ships with the repository yet.

## Restore procedure

1. Confirm the target OpenSearch cluster is reachable and the target prefix is empty.
2. Run a restore into that empty prefix:

   ```bash
   uv run python -m scripts.backup_restore \
     --url http://localhost:9200 \
     restore --archive backups/context-20260101T000000Z.jsonl \
     --target-prefix context-restore
   ```

   The command creates templates and aliases for the target prefix, refuses a non-empty target,
   writes every document with its original external version, then re-reads the families and
   compares counts, tombstone counts, and SHA-256 against the archive manifest.
3. Verify search and authorization against the restored prefix: query a known live record,
   confirm a known deleted record is still hidden, and check `/health/ready`.
4. Point the API at the restored prefix with `ACS_OPENSEARCH_INDEX_PREFIX`, then restart the API
   and inspect `/health/ready` and retrieval traces. Keep the old prefix until validation passes.
5. Resume CDC. Restore the source databases first if they were lost; then let the indexer resume
   from its committed consumer offset. Never advance a checkpoint by hand. If offsets were lost,
   replay retained source events and let deterministic IDs, external versions, and tombstones
   resolve duplicates and late events.

The integration suite performs the same backup → restore → verification round-trip against a
real OpenSearch container (`tests/integration/test_backup_restore.py`). `make verify-ci` runs it
through the local Docker gate; Dagger CI runs it inside its canonical gate.

## RPO and RTO expectations

- **RPO:** the age of the last verified archive, bounded by how often you take one. There is no
  shipped backup scheduler or continuous backup. Because PostgreSQL is the system of record, a
  restored index can replay retained CDC and catch up; if source or Kafka retention has expired,
  events after the last archive are lost. Retention and backup cadence are operator decisions.
- **RTO:** not measured at production scale. It includes locating and validating the archive,
  provisioning OpenSearch, the restore itself, verification, API restart with the restored
  prefix, and CDC catch-up. The round-trip test proves correctness on a single node, not a timing
  guarantee.
- **Disaster recovery:** the same procedure applies to a replacement cluster. HA, multi-node
  replica placement, shard sizing, automated snapshot repositories, cross-region copies, and
  restore rehearsals remain Phase 2.

## What remains for production

High availability and cluster sizing are not shipped: the reference Compose stack runs a
single-node OpenSearch with security disabled. Production still needs a replicated OpenSearch
topology, TLS and workload identity, a durable snapshot repository and retention schedule,
capacity-scaled shards and replicas, and a measured restore rehearsal. The logical backup path
above is the first tested step; it does not make the single-node reference stack highly
available.
