# PostgreSQL / Debezium connector

The local showcase captures two independently owned synthetic PostgreSQL 17 sources: catalog
`public.pricing_rules` and fulfillment `public.fulfillment_rules`. Each uses `pgoutput`, an initial
snapshot, a separate stable replication slot, JSON payloads without embedded schemas, and heartbeat
events.

Each message holds the whole row as it is now, and only that:

- `replica.identity.autoset.values` makes Debezium run `ALTER TABLE … REPLICA IDENTITY FULL` on the
  tables it reads, and on no others. Otherwise PostgreSQL leaves out a long text that hasn't
  changed.
- `transforms.sendEachRowOnce` drops the old row that comes with it. A deleted row is named by the
  message's key.
- `column.truncate.to.128001.chars` cuts every longer text, so that its row fits into a Kafka
  message, 1 MB. No answer can hold more than 128,000 characters, so the indexer refuses a row with a
  longer `content`, and the record leaves search.

[A row can still be too large](../../docs/operations.md#failure-playbooks) if it has several such
texts, or a very long list.

`scripts/seed_demo.py` uses Debezium's idempotent `PUT /connectors/{name}/config` endpoint. The
indexer consumes `catalog.public.pricing_rules` and `fulfillment.public.fulfillment_rules` with
manual checkpoints. Connector acknowledgement
does not prove OpenSearch durability; the indexer's consumer offset advances only after an index or
durable DLQ acknowledgement.

Production credentials belong in a secrets manager, not this file. The checked-in password is a
local-only synthetic default shared with Compose.

## If the connector's user doesn't own the tables

In the Docker version it does, so the connector sets everything up by itself. Anywhere else, a user
with `REPLICATION` and `SELECT` is enough if the owner runs this once, naming every table that the
connector reads:

```sql
CREATE PUBLICATION dbz_publication FOR TABLE public.faq;
ALTER TABLE public.faq REPLICA IDENTITY FULL;
```

Then set `publication.autocreate.mode` to `disabled` in the connector's file.
