# PostgreSQL / Debezium connector

The local showcase captures two independently owned synthetic PostgreSQL 17 sources: catalog
`public.pricing_rules` and fulfillment `public.fulfillment_rules`. Each uses `pgoutput`, an initial
snapshot, a separate stable replication slot, JSON payloads without embedded schemas, and heartbeat
events.

Each message holds the whole row as it is now, and only that:

- `replica.identity.autoset.values` makes Debezium run `ALTER TABLE … REPLICA IDENTITY FULL` on the
  tables it reads. Otherwise PostgreSQL leaves out a long text that hasn't changed.
- `transforms.sendEachRowOnce` drops the old row that comes with it, so that a row can be almost as
  large as a Kafka message, 1 MB. A deleted row is named by the message's key.

A row that is larger is skipped, and [only Debezium's log says so](../../docs/operations.md#failure-playbooks).

`scripts/seed_demo.py` uses Debezium's idempotent `PUT /connectors/{name}/config` endpoint. The
indexer consumes `catalog.public.pricing_rules` and `fulfillment.public.fulfillment_rules` with
manual checkpoints. Connector acknowledgement
does not prove OpenSearch durability; the indexer's consumer offset advances only after an index or
durable DLQ acknowledgement.

Production credentials belong in a secrets manager, not this file. The checked-in password is a
local-only synthetic default shared with Compose.
