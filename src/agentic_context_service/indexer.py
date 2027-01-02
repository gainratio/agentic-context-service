"""Lean Debezium-to-OpenSearch CDC worker with ack-before-checkpoint ordering."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from importlib import import_module
from typing import Any, Protocol

from opensearchpy import AsyncOpenSearch

from agentic_context_service.adapters.embedding import (
    AsyncEmbedder,
    DeterministicEmbedder,
    SentenceTransformerEmbedder,
)
from agentic_context_service.adapters.kafka import (
    KafkaMessage,
    UnusableMessageError,
    decode_json_object,
)
from agentic_context_service.adapters.opensearch import (
    CanonicalTombstone,
    OpenSearchContextStore,
    Refresh,
    RejectedDocumentError,
)
from agentic_context_service.application.showcase_cdc import ShowcaseCdcBundle
from agentic_context_service.application.showcase_events import ShowcaseSourceVersion
from agentic_context_service.config import Settings
from agentic_context_service.domain.ids import (
    deterministic_chunk_id,
    deterministic_document_id,
)

_MAX_DLQ_REASON = 2_000
_MAX_DISCOUNT_PERCENT = 100
# Well above the longest id a showcase run can have, and far below what Kafka takes.
_MAX_SHOWCASE_ID = 200
_PIPELINE_VERSION = "retail-pricing.v1"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_COLUMNS = frozenset(
    {
        "sku",
        "brand",
        "market",
        "title",
        "content",
        "classification",
        "allowed_purposes",
        "source_version",
        "updated_at",
    }
)
# How many rows' vectors to keep, for changes that leave the text alone. They take about 25 MB.
_MAX_VECTORS = 2_000
# What Debezium writes in place of a long value that PostgreSQL did not send.
_NOT_SENT = "__debezium_unavailable_value"
# No answer can hold a longer text: at most 32,000 tokens, of four characters each. Debezium cuts a
# text one character later, because a row of more than 1 MB doesn't fit into a Kafka message.
_MAX_TEXT = 128_000
# What an event that can't be read raises, whichever of its fields is wrong.
_UNREADABLE = (KeyError, TypeError, ValueError, OverflowError, RecursionError)


class IndexerStore(Protocol):
    async def index_canonical(
        self,
        document: dict[str, Any],
        source_version: int,
        *,
        refresh: Refresh = False,
    ) -> None: ...

    async def tombstone_canonical(self, request: CanonicalTombstone) -> None: ...


class ConsumerCheckpoint(Protocol):
    async def commit(self) -> None: ...


class DlqPublisher(Protocol):
    async def publish(self, message: KafkaMessage, reason: str) -> None: ...


class ShowcasePublisher(Protocol):
    async def publish(self, bundle: ShowcaseCdcBundle) -> None: ...


@dataclass(frozen=True, slots=True)
class NormalizedSource:
    operation: str
    record: dict[str, Any]
    source: str
    resource: str
    record_id: str
    source_version: int
    ordering_version: int
    changed_at: str  # In the database.
    read_at: str  # By Debezium, which may have been away.


class CdcNormalizer:
    """Validate and normalize the pinned retail Debezium envelope."""

    def __init__(self, *, tenant_id: str) -> None:
        if not tenant_id:
            raise ValueError("tenant_id is required")
        self._tenant_id = tenant_id

    def parse(self, event: Mapping[str, Any]) -> NormalizedSource:
        """Read a change, or only the row's key when the row was deleted."""
        if event.get("op") == "d":
            return self.parse_key(event)
        row = self._row(event)
        self._validate_row(row)
        _require_long_values(row, self._source(event))
        version = int(row["source_version"])
        return replace(
            self.parse_key(event), operation="UPSERT", record=row, source_version=version
        )

    def parse_key(self, event: Mapping[str, Any]) -> NormalizedSource:
        """Read only which row an event is about, and its place in the order, as for a delete."""
        row, source = self._row(event), self._source(event)
        ordering_version = self._ordering_version(source, row, event["op"])
        return NormalizedSource(
            operation="DELETE",
            record={"sku": row["sku"]},
            source=self._source_name(source),
            resource=str(source["table"]),
            record_id=str(row["sku"]),
            # A deleted row has no version of its own, so its WAL position stands in.
            source_version=ordering_version,
            ordering_version=ordering_version,
            changed_at=_time(source),
            read_at=_time(event),
        )

    @staticmethod
    def _operation(event: Mapping[str, Any]) -> str:
        operation = str(event.get("op"))
        if operation not in {"c", "r", "u", "d"}:
            raise ValueError("unsupported Debezium operation")
        return operation

    def _row(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """Return the row as it is now. Of a deleted one, only the key is sure to be there."""
        row = event.get("before" if self._operation(event) == "d" else "after")
        if not isinstance(row, dict) or row.get("sku") in (None, ""):
            raise ValueError("Debezium named no row: sku must be the table's primary key")
        return row

    @staticmethod
    def _source(event: Mapping[str, Any]) -> dict[str, Any]:
        source = event.get("source")
        if not isinstance(source, dict):
            raise ValueError("Debezium source metadata is required")
        return source

    @staticmethod
    def _source_name(source: Mapping[str, Any]) -> str:
        """Keep independently owned Debezium sources distinct in context provenance."""
        name = source.get("name")
        if isinstance(name, str) and name:
            return name
        return str(source["connector"])

    @staticmethod
    def _validate_row(row: Mapping[str, Any]) -> None:
        missing = sorted(_COLUMNS - row.keys())
        if missing:
            raise ValueError(f"Debezium row missing fields: {', '.join(missing)}")
        if not isinstance(row["allowed_purposes"], list) or not row["allowed_purposes"]:
            raise ValueError("allowed_purposes must be a non-empty array")
        if _length(str(row["content"])) > _MAX_TEXT:
            raise ValueError(f"content must have at most {_MAX_TEXT:,} characters")

    @staticmethod
    def _ordering_version(source: Mapping[str, Any], row: Mapping[str, Any], operation: str) -> int:
        """Use Debezium's WAL position so deletes order after their prior row image."""
        lsn = source.get("lsn")
        if isinstance(lsn, int) and lsn > 0:
            # A snapshot row ("r") can share its position with the first change made after it,
            # and that change has to win.
            return lsn - 1 if operation == "r" else lsn
        # Test doubles and non-Postgres connectors can explicitly fall back to row order.
        return int(row["source_version"])

    @property
    def tenant_id(self) -> str:
        return self._tenant_id


class IndexerProcessor:
    """Normalize, embed, and durably acknowledge one source change."""

    def __init__(
        self,
        *,
        store: IndexerStore,
        normalizer: CdcNormalizer,
        embedder: AsyncEmbedder | None = None,
    ) -> None:
        self._store = store
        self._normalizer = normalizer
        self._embedder = embedder or DeterministicEmbedder()
        self._vectors: dict[str, tuple[str, tuple[float, ...]]] = {}

    async def process(self, event: Mapping[str, Any]) -> ShowcaseCdcBundle | None:
        """Store one change. If that can never work, take its row out of search and raise."""
        try:
            return await self._apply(event)
        except (UnusableMessageError, RejectedDocumentError):
            await self._withhold(event)
            raise

    async def _withhold(self, event: Mapping[str, Any]) -> None:
        """Hide a row, because the version in search may allow what the new one forbids."""
        try:
            change = self._normalizer.parse_key(event)
            # The marker goes just before the change, so that the corrected change still fits.
            marker = replace(change, ordering_version=change.ordering_version - 1)
            document = self._document(marker)
        except _UNREADABLE:
            return  # The event doesn't say which row it is about.
        with suppress(RejectedDocumentError):
            await self._process_delete(marker, document)

    async def _apply(self, event: Mapping[str, Any]) -> ShowcaseCdcBundle | None:
        try:
            # No I/O in here, so whatever fails is the fault of the event itself.
            source = self._normalizer.parse(event)
            document = self._document(source)
            showcase = _showcase_bundle(source, document["document_id"])
        except _UNREADABLE as error:
            raise UnusableMessageError(f"unusable Debezium event: {error!r}") from error
        if source.operation == "DELETE":
            await self._process_delete(source, document)
            return None
        return await self._process_upsert(source, document, showcase)

    async def _process_delete(self, source: NormalizedSource, document: dict[str, Any]) -> None:
        self._vectors.pop(document["document_id"], None)
        await self._store.tombstone_canonical(
            CanonicalTombstone(
                tenant_id=document["tenant_id"],
                document_id=document["document_id"],
                chunk_id=document["chunk_id"],
                source=source.source,
                source_version=source.ordering_version,
                document=document,
            )
        )

    async def _process_upsert(
        self,
        source: NormalizedSource,
        document: dict[str, Any],
        showcase: ShowcaseCdcBundle | None,
    ) -> ShowcaseCdcBundle | None:
        document["content_vector"] = list(await self._vector(document))
        await self._store.index_canonical(
            document,
            source.ordering_version,
            refresh="wait_for" if showcase is not None else False,
        )
        if showcase is None:
            return None
        # The source's clock may run ahead of ours.
        applied_at = max(datetime.now(UTC), showcase.cdc_occurred_at)
        return replace(showcase, projection_applied_at=applied_at)

    async def _vector(self, document: dict[str, Any]) -> tuple[float, ...]:
        """Embed the text, or reuse the last vector if the text has not changed."""
        document_id, content_hash = document["document_id"], document["lineage"]["content_hash"]
        known_hash, vector = self._vectors.pop(document_id, ("", ()))
        if known_hash != content_hash:
            vector = await self._embedder.embed(document["content"])
        self._vectors[document_id] = (content_hash, vector)  # The newest goes last.
        if len(self._vectors) > _MAX_VECTORS:
            del self._vectors[next(iter(self._vectors))]
        return vector

    def _document(self, source: NormalizedSource) -> dict[str, Any]:
        """Return what to store, still without the vector of a live document."""
        if source.operation == "DELETE":
            return self._identity(source) | _delete_marker(source)
        return self._identity(source) | self._live_fields(source)

    def _identity(self, source: NormalizedSource) -> dict[str, Any]:
        """Return the fields a live document and its delete marker have in common."""
        document_id = deterministic_document_id(source.source, source.resource, source.record_id)
        return {
            "document_id": document_id,
            "chunk_id": deterministic_chunk_id(document_id, 0, "stable-ordinal-v1"),
            "tenant_id": self._normalizer.tenant_id,
            "domain": _domain_for(source.resource),
            "entity_type": _entity_type_for(source.resource),
            "source": {
                "system": source.source,
                "resource": source.resource,
                "record_id": source.record_id,
                "uri": f"postgres://{source.source}/{source.resource}/{source.record_id}",
                "version": str(source.source_version),
            },
        }

    def _live_fields(self, source: NormalizedSource) -> dict[str, Any]:
        row = source.record
        content_hash = sha256(str(row["content"]).encode()).hexdigest()
        document = {
            "title": str(row["title"]),
            "content": str(row["content"]),
            "keywords": [str(row["sku"]), str(row["brand"]), str(row["market"])],
            "relationships": [],
            "validity": {
                "source_updated_at": str(row["updated_at"]),
                "indexed_at": source.read_at,
                "valid_from": str(row["updated_at"]),
                "valid_to": None,
                "is_deleted": False,
            },
            "governance": {
                "classification": str(row["classification"]),
                "policy_tags": [],
                "allowed_purposes": list(row["allowed_purposes"]),
                "region": str(row["market"]),
                "retention_class": "R1",
            },
            "lineage": {
                "event_id": _event_id(source),
                "pipeline_version": _PIPELINE_VERSION,
                "embedding_model": _embedding_model_name(self._embedder),
                "content_hash": f"sha256:{content_hash}",
            },
            "trust_class": "source-derived",
        }
        if source.resource == "pricing_rules":
            document["source_facts"] = _pricing_facts(row, source.source_version)
        if source.resource == "fulfillment_rules":
            document["source_facts"] = _fulfillment_facts(row, source.source_version)
        return document


async def process_record(
    message: KafkaMessage,
    *,
    processor: IndexerProcessor,
    consumer: ConsumerCheckpoint,
    dlq: DlqPublisher,
    showcase_publisher: ShowcasePublisher | None = None,
) -> None:
    """Checkpoint only after an index acknowledgement or durable DLQ acknowledgement.

    Any other failure, such as an unreachable index, is raised without a checkpoint, so the same
    message is read again.
    """
    try:
        event = _event(message)
        showcase = await processor.process(event) if event is not None else None
    except (UnusableMessageError, RejectedDocumentError) as error:
        await dlq.publish(message, str(error)[:_MAX_DLQ_REASON])
        await consumer.commit()
        return
    if showcase is not None and showcase_publisher is not None:
        await showcase_publisher.publish(showcase)
    await consumer.commit()


def _event(message: KafkaMessage) -> dict[str, Any] | None:
    """Return the change in a message, or None for the empty one that follows a delete.

    The connector sends a row only as it is now, so a deleted one is named by the message's key.
    """
    event = decode_json_object(message.value)
    if event is None or event.get("op") != "d" or event.get("before"):
        return event
    return event | {"before": decode_json_object(message.key)}


def _require_long_values(row: Mapping[str, Any], source: Mapping[str, Any]) -> None:
    """Refuse a row with a stand-in where PostgreSQL left a long value out."""
    left_out = sorted(name for name in _COLUMNS if row[name] in (_NOT_SENT, [_NOT_SENT]))
    if left_out:
        raise ValueError(
            f"PostgreSQL did not send {', '.join(left_out)}, a long value that has not changed. "
            f"Run ALTER TABLE {source['schema']}.{source['table']} REPLICA IDENTITY FULL; "
            "and then change the row again"
        )


def _length(text: str) -> int:
    """Count characters as Debezium does: an emoji is two, and the last one may be cut in half."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _delete_marker(source: NormalizedSource) -> dict[str, Any]:
    """Say when a record was deleted. Nothing it said is kept."""
    return {
        "validity": {
            "indexed_at": source.read_at,
            "valid_to": source.changed_at,
            "is_deleted": True,
        },
        "lineage": {"event_id": _event_id(source), "pipeline_version": _PIPELINE_VERSION},
    }


def _time(stamped: Mapping[str, Any]) -> str:
    """Return the time of an event, or of the change in the database that it is about."""
    timestamp = stamped.get("ts_ms")
    if not isinstance(timestamp, int):
        raise ValueError("Debezium ts_ms is required")
    return (_EPOCH + timedelta(milliseconds=timestamp)).isoformat()


def _event_id(source: NormalizedSource) -> str:
    framed = f"{source.source}:{source.resource}:{source.record_id}:{source.source_version}"
    return f"evt_{sha256(framed.encode()).hexdigest()[:24]}"


def _embedding_model_name(embedder: AsyncEmbedder) -> str:
    return str(getattr(embedder, "model_id", "deterministic-hash-v1"))


def _domain_for(resource: str) -> str:
    return {"pricing_rules": "pricing", "fulfillment_rules": "fulfillment"}.get(resource, "source")


def _entity_type_for(resource: str) -> str:
    return {"pricing_rules": "pricing_rule", "fulfillment_rules": "fulfillment_rule"}.get(
        resource, "source_record"
    )


def _pricing_facts(row: Mapping[str, Any], source_version: int) -> dict[str, str | int]:
    value = row.get("max_discount_percent")
    if not isinstance(value, int) or not 0 <= value <= _MAX_DISCOUNT_PERCENT:
        raise ValueError("pricing_rules max_discount_percent must be an integer from 0 to 100")
    return {
        "kind": "retail_pricing_rule.v1",
        "sku": str(row["sku"]),
        "max_discount_percent": value,
        "source_version": source_version,
    }


def _fulfillment_facts(row: Mapping[str, Any], source_version: int) -> dict[str, str | int | bool]:
    available = row.get("available_to_promise")
    if not isinstance(available, int) or isinstance(available, bool) or available < 0:
        raise ValueError("fulfillment_rules available_to_promise must be a non-negative integer")
    return {
        "kind": "fulfillment_promise.v1",
        "sku": str(row["sku"]),
        "available_to_promise": available,
        "carrier_cutoff_open": _fulfillment_flag(row, "carrier_cutoff_open"),
        "address_hold": _fulfillment_flag(row, "address_hold"),
        "risk_hold": _fulfillment_flag(row, "risk_hold"),
        "source_version": source_version,
    }


def _fulfillment_flag(row: Mapping[str, Any], name: str) -> bool:
    value = row.get(name)
    if not isinstance(value, bool):
        raise ValueError(f"fulfillment_rules {name} must be a boolean")
    return value


def _showcase_id(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise ValueError(f"{name} must be printable text")
    if not 0 < len(value) <= _MAX_SHOWCASE_ID:
        raise ValueError(f"{name} must be 1 to {_MAX_SHOWCASE_ID} characters long")
    return value


def _showcase_bundle(source: NormalizedSource, document_id: str) -> ShowcaseCdcBundle | None:
    """Describe a change made by a showcase run, or return None for an ordinary one."""
    run_id = source.record.get("showcase_run_id")
    correlation_id = source.record.get("showcase_correlation_id")
    if run_id is None and correlation_id is None:
        return None
    occurred_at = datetime.fromisoformat(source.read_at)
    return ShowcaseCdcBundle(
        run_id=_showcase_id(run_id, "showcase_run_id"),
        correlation_id=_showcase_id(correlation_id, "showcase_correlation_id"),
        source=ShowcaseSourceVersion(
            system=source.source,
            record_id=source.record_id,
            version=source.source_version,
        ),
        event_id=_event_id(source),
        document_id=document_id,
        cdc_occurred_at=occurred_at,
        projection_applied_at=occurred_at,
    )


class KafkaDlqPublisher:
    """Set a message aside unchanged, with the reason and its origin in Kafka headers."""

    def __init__(self, producer: Any, topic: str, *, too_large: type[Exception]) -> None:
        self._producer = producer
        self._topic = topic
        self._too_large = too_large

    async def publish(self, message: KafkaMessage, reason: str) -> None:
        origin = f"{message.topic}/{message.partition}/{message.offset}"
        headers = [
            ("reason", reason.encode(errors="backslashreplace")),
            ("origin", origin.encode()),
        ]
        send = partial(self._producer.send_and_wait, self._topic, headers=headers)
        try:
            await send(value=message.value, key=message.key)
        except self._too_large:
            # The headers took it over Kafka's size limit. The origin says where to read it.
            await send(value=b"")


class KafkaShowcasePublisher:
    """Publish one redacted bundle after the correlated projection is searchable."""

    def __init__(self, producer: Any, topic: str) -> None:
        self._producer = producer
        self._topic = topic

    async def publish(self, bundle: ShowcaseCdcBundle) -> None:
        await self._producer.send_and_wait(
            self._topic,
            json.dumps(bundle.payload(), separators=(",", ":")).encode(),
            key=bundle.run_id.encode(),
        )


async def run() -> None:
    """Run the bounded, manual-checkpoint Kafka consumer."""
    settings = Settings()
    kafka = import_module("aiokafka")
    client = AsyncOpenSearch(hosts=[settings.opensearch_url])
    store = OpenSearchContextStore(client, index_prefix=settings.opensearch_index_prefix)
    consumer = kafka.AIOKafkaConsumer(
        *settings.cdc_topics,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=settings.kafka_group_id,
        enable_auto_commit=False,
        auto_offset_reset="earliest",
    )
    producer = kafka.AIOKafkaProducer(bootstrap_servers=settings.kafka_bootstrap_servers)
    await store.ensure_schema()
    await consumer.start()
    await producer.start()
    try:
        processor = IndexerProcessor(
            store=store,
            normalizer=CdcNormalizer(tenant_id=settings.demo_tenant_id),
            embedder=SentenceTransformerEmbedder(settings.embedding_model),
        )
        dlq = KafkaDlqPublisher(
            producer, settings.kafka_dlq_topic, too_large=kafka.errors.MessageSizeTooLargeError
        )
        showcase = KafkaShowcasePublisher(producer, settings.showcase_events_topic)
        async for message in consumer:
            await process_record(
                message,
                processor=processor,
                consumer=consumer,
                dlq=dlq,
                showcase_publisher=showcase,
            )
    finally:
        await producer.stop()
        await consumer.stop()
        await client.close()


def main() -> None:
    with suppress(KeyboardInterrupt):  # Ctrl-C is how a replay is ended.
        asyncio.run(run())


if __name__ == "__main__":
    main()
