"""CDC indexing order, validation, tombstone, and DLQ behavior."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock

import pytest
from opensearchpy.exceptions import ConnectionError as OpenSearchConnectionError
from opensearchpy.exceptions import TransportError

from agentic_context_service import indexer
from agentic_context_service.adapters.embedding import DeterministicEmbedder
from agentic_context_service.adapters.kafka import UnusableMessageError
from agentic_context_service.adapters.opensearch import (
    OpenSearchContextStore,
    RejectedDocumentError,
)
from agentic_context_service.api.models import RetrievalOptions
from agentic_context_service.indexer import (
    CdcNormalizer,
    IndexerProcessor,
    IndexerStore,
    KafkaDlqPublisher,
    KafkaShowcasePublisher,
    process_record,
)
from agentic_context_service.testing.kafka import FakeKafkaConsumer, RecordedMessage

ReadTopic = Callable[[str], list[RecordedMessage]]
RECORDED_TOPICS = (
    "pricing_rules-default",
    "pricing_rules-full",
    "pricing_rules-shipped",
    "fulfillment_rules-default",
    "fulfillment_rules-full",
    "fulfillment_rules-shipped",
)
# Stand-ins for whatever a broken or hostile producer could put in any one field.
# Read as a time in milliseconds, 10**14 is valid and far in the future.
ODD_NUMBERS = (-1, 0, 10**14, 10**20, 10**30, float("inf"))
ODD_VALUES: tuple[object, ...] = (None, "", " ", "x", "\ud800", True, *ODD_NUMBERS, [], [None], {})
LARGEST_KAFKA_MESSAGE = 1_048_576


def _debezium_event(*, operation: str = "u", lsn: int = 700) -> dict[str, Any]:
    row = {
        "sku": "NORTHSTAR-104",
        "brand": "NORTHSTAR",
        "market": "US",
        "title": "Promotional floor",
        "content": "The promotional floor is 20 percent below list.",
        "classification": "internal",
        "allowed_purposes": ["pricing-analysis"],
        "max_discount_percent": 20,
        "available_to_promise": 8,
        "carrier_cutoff_open": True,
        "address_hold": False,
        "risk_hold": False,
        "source_version": 7,
        "updated_at": "2026-09-19T12:00:00Z",
    }
    return {
        "before": row if operation == "d" else None,
        "after": None if operation == "d" else row,
        "source": {
            "connector": "postgresql",
            "table": "pricing_rules",
            "lsn": lsn,
            "ts_ms": 1_789_819_199_000,
        },
        "op": operation,
        "ts_ms": 1_789_819_200_000,
    }


def _cut_by_debezium(text: str) -> str:
    """Cut a text as the connectors ask for. Debezium counts an emoji as two, and can halve one."""
    return text.encode("utf-16-le")[: 2 * 128_001].decode("utf-16-le", "surrogatepass")


def _message(event: object) -> RecordedMessage:
    topic = "catalog.public.pricing_rules"
    return RecordedMessage(topic, 42, b'{"sku":"BOOT-1"}', json.dumps(event).encode())


def _processor(store: IndexerStore, embedder: AsyncMock | None = None) -> IndexerProcessor:
    return IndexerProcessor(
        store=store, normalizer=CdcNormalizer(tenant_id="demo-retail"), embedder=embedder
    )


class _TooLarge(Exception):
    """Stands in for aiokafka's MessageSizeTooLargeError."""


def _dlq(producer: AsyncMock) -> KafkaDlqPublisher:
    return KafkaDlqPublisher(producer, "context.dlq", too_large=_TooLarge)


@pytest.mark.asyncio
async def test_successful_upsert_is_acknowledged_before_checkpoint() -> None:
    store = AsyncMock()
    processor = IndexerProcessor(
        store=store,
        normalizer=CdcNormalizer(tenant_id="demo-retail"),
    )
    consumer = AsyncMock()
    dlq = AsyncMock()

    await process_record(
        _message(_debezium_event()), processor=processor, consumer=consumer, dlq=dlq
    )

    store.index_canonical.assert_awaited_once()
    consumer.commit.assert_awaited_once()
    assert store.index_canonical.await_count == 1
    dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_writes_durable_external_version_tombstone_then_checkpoints() -> None:
    store = AsyncMock()
    processor = IndexerProcessor(
        store=store,
        normalizer=CdcNormalizer(tenant_id="demo-retail"),
    )
    consumer = AsyncMock()

    await process_record(
        _message(_debezium_event(operation="d")),
        processor=processor,
        consumer=consumer,
        dlq=AsyncMock(),
    )

    request = store.tombstone_canonical.await_args.args[0]
    assert request.tenant_id == "demo-retail"
    assert request.source_version == 700
    consumer.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_event_is_bounded_in_dlq_before_checkpoint() -> None:
    order: list[str] = []
    consumer = AsyncMock()
    consumer.commit.side_effect = lambda: order.append("checkpoint")
    dlq = AsyncMock()
    dlq.publish.side_effect = lambda *_: order.append("dlq-ack")
    processor = IndexerProcessor(
        store=AsyncMock(),
        normalizer=CdcNormalizer(tenant_id="demo-retail"),
    )

    await process_record(
        _message({"op": "u", "after": {"sku": "missing-required-fields"}}),
        processor=processor,
        consumer=consumer,
        dlq=dlq,
    )

    assert order == ["dlq-ack", "checkpoint"]
    published = dlq.publish.await_args.args
    assert len(str(published[1])) <= 2_000


@pytest.mark.asyncio
async def test_unchanged_replays_reuse_the_embedding_and_keep_wal_order() -> None:
    store = AsyncMock()
    embedder = AsyncMock()
    embedder.embed.return_value = tuple(0.0 for _ in range(384))
    processor = IndexerProcessor(
        store=store,
        normalizer=CdcNormalizer(tenant_id="demo-retail"),
        embedder=embedder,
    )

    event = _debezium_event(lsn=900)
    await processor.process(event)
    await processor.process(event)
    await processor.process(event)
    await processor.process(_debezium_event(operation="d", lsn=901))

    embedder.embed.assert_awaited_once()
    assert store.index_canonical.await_count == 3
    tombstone = store.tombstone_canonical.await_args.args[0]
    assert tombstone.source_version == 901


def test_normalizer_preserves_the_independent_debezium_source_identity() -> None:
    event = _debezium_event()
    event["source"]["name"] = "fulfillment"

    normalized = CdcNormalizer(tenant_id="demo-retail").parse(event)

    assert normalized.source == "fulfillment"


@pytest.mark.asyncio
async def test_independent_source_identity_is_preserved_in_canonical_provenance() -> None:
    store = AsyncMock()
    processor = IndexerProcessor(
        store=store,
        normalizer=CdcNormalizer(tenant_id="demo-retail"),
    )
    event = _debezium_event()
    event["source"]["name"] = "fulfillment"
    event["source"]["table"] = "fulfillment_rules"

    await processor.process(event)

    document = store.index_canonical.await_args.args[0]
    assert document["source"]["system"] == "fulfillment"
    assert document["source"]["uri"] == "postgres://fulfillment/fulfillment_rules/NORTHSTAR-104"


@pytest.mark.asyncio
async def test_each_source_emits_its_own_typed_policy_fact() -> None:
    store = AsyncMock()
    processor = IndexerProcessor(
        store=store,
        normalizer=CdcNormalizer(tenant_id="demo-retail"),
    )

    await processor.process(_debezium_event())

    catalog_document = store.index_canonical.await_args.args[0]
    assert catalog_document["source_facts"] == {
        "kind": "retail_pricing_rule.v1",
        "sku": "NORTHSTAR-104",
        "max_discount_percent": 20,
        "source_version": 7,
    }

    event = _debezium_event()
    event["source"]["name"] = "fulfillment"
    event["source"]["table"] = "fulfillment_rules"
    await processor.process(event)

    fulfillment_document = store.index_canonical.await_args.args[0]
    assert fulfillment_document["domain"] == "fulfillment"
    assert fulfillment_document["entity_type"] == "fulfillment_rule"
    assert fulfillment_document["source_facts"] == {
        "kind": "fulfillment_promise.v1",
        "sku": "NORTHSTAR-104",
        "available_to_promise": 8,
        "carrier_cutoff_open": True,
        "address_hold": False,
        "risk_hold": False,
        "source_version": 7,
    }


@pytest.mark.asyncio
async def test_showcase_bundle_is_published_only_after_a_searchable_projection_ack() -> None:
    order: list[str] = []
    store = AsyncMock()
    store.index_canonical.side_effect = lambda *_args, **_kwargs: order.append("index-ack")
    publisher = AsyncMock()
    publisher.publish.side_effect = lambda _bundle: order.append("showcase-published")
    consumer = AsyncMock()
    consumer.commit.side_effect = lambda: order.append("checkpoint")
    event = _debezium_event()
    event["source"]["name"] = "fulfillment"
    event["source"]["table"] = "fulfillment_rules"
    event["after"]["showcase_run_id"] = "demo-fulfillment-001"
    event["after"]["showcase_correlation_id"] = "showcase:demo-fulfillment-001"

    await process_record(
        _message(event),
        processor=IndexerProcessor(store=store, normalizer=CdcNormalizer(tenant_id="demo-retail")),
        consumer=consumer,
        dlq=AsyncMock(),
        showcase_publisher=publisher,
    )

    assert order == ["index-ack", "showcase-published", "checkpoint"]
    store.index_canonical.assert_awaited_once_with(
        ANY,
        700,
        refresh="wait_for",
    )
    bundle = publisher.publish.await_args.args[0]
    assert bundle.run_id == "demo-fulfillment-001"
    assert bundle.source.system == "fulfillment"
    assert bundle.source.version == 7


@pytest.mark.asyncio
async def test_showcase_publisher_failure_does_not_advance_the_cdc_checkpoint() -> None:
    publisher = AsyncMock()
    publisher.publish.side_effect = RuntimeError("redpanda unavailable")
    event = _debezium_event()
    event["after"]["showcase_run_id"] = "demo-fulfillment-001"
    event["after"]["showcase_correlation_id"] = "showcase:demo-fulfillment-001"
    consumer = AsyncMock()

    with pytest.raises(RuntimeError, match="redpanda unavailable"):
        await process_record(
            _message(event),
            processor=IndexerProcessor(
                store=AsyncMock(), normalizer=CdcNormalizer(tenant_id="demo-retail")
            ),
            consumer=consumer,
            dlq=AsyncMock(),
            showcase_publisher=publisher,
        )

    consumer.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECORDED_TOPICS)
async def test_every_recorded_message_around_a_delete_is_applied_and_checkpointed(
    name: str, recorded_topic: ReadTopic
) -> None:
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()
    processor = _processor(store)

    for message in recorded_topic(name):
        await process_record(message, processor=processor, consumer=consumer, dlq=dlq)

    indexed = [call.args[0] for call in store.index_canonical.await_args_list]
    assert [document["content"] for document in indexed] == [
        "Boots ship in two days.",
        "Socks ship in three days.",
        "Socks ship the same day.",
        "Boots ship in one week.",
    ]
    embed = DeterministicEmbedder().embed
    own_vectors = [list(await embed(document["content"])) for document in indexed]
    assert [document["content_vector"] for document in indexed] == own_vectors
    store.tombstone_canonical.assert_awaited_once()
    assert store.tombstone_canonical.await_args.args[0].chunk_id == indexed[0]["chunk_id"]
    assert consumer.commit.await_count == 6
    dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECORDED_TOPICS)
async def test_a_delete_marker_names_the_record_and_keeps_nothing_it_said(
    name: str, recorded_topic: ReadTopic
) -> None:
    message, store = recorded_topic(name)[2], AsyncMock()
    delete = json.loads(message.value or b"")

    await process_record(
        message, processor=_processor(store), consumer=AsyncMock(), dlq=AsyncMock()
    )

    request = store.tombstone_canonical.await_args.args[0]
    assert request.source_version == delete["source"]["lsn"]
    assert set(request.document) == {
        "document_id",
        "chunk_id",
        "tenant_id",
        "domain",
        "entity_type",
        "source",
        "validity",
        "lineage",
    }
    assert request.document["source"]["record_id"] == "BOOT-1"
    assert request.document["source"]["resource"] == delete["source"]["table"]
    assert request.document["validity"]["is_deleted"] is True
    deleted_at = datetime.fromtimestamp(delete["source"]["ts_ms"] / 1_000, UTC)
    assert request.document["validity"]["valid_to"] == deleted_at.isoformat()
    kept = json.dumps(request.document)
    assert not [text for text in ("Boots", "Rule for", "EXAMPLE") if text in kept]


@pytest.mark.asyncio
async def test_a_delete_during_the_first_snapshot_outranks_the_row_it_removes(
    recorded_topic: ReadTopic,
) -> None:
    # Debezium gives the snapshot row and the delete the same WAL position.
    read_boot, _, delete_boot, _ = recorded_topic("pricing_rules-deleted-during-snapshot")
    store = AsyncMock()
    processor = _processor(store)

    await processor.process(json.loads(read_boot.value or b""))
    await processor.process(json.loads(delete_boot.value or b""))

    _, snapshot_version = store.index_canonical.await_args.args
    assert store.tombstone_canonical.await_args.args[0].source_version > snapshot_version


@pytest.mark.asyncio
async def test_a_deleted_record_is_forgotten_by_the_embedding_cache(
    recorded_topic: ReadTopic,
) -> None:
    insert_boot, _, delete_boot, *_ = recorded_topic("pricing_rules-default")
    embedder = AsyncMock()
    embedder.embed.return_value = tuple(0.5 for _ in range(384))
    processor = _processor(AsyncMock(), embedder)

    for message in (insert_boot, delete_boot, insert_boot):
        await processor.process(json.loads(message.value or b""))

    assert embedder.embed.await_count == 2


@pytest.mark.asyncio
async def test_the_worker_knows_the_vectors_of_the_last_2000_rows_and_no_more() -> None:
    embedder = AsyncMock()
    embedder.embed.return_value = tuple(0.5 for _ in range(384))
    processor = _processor(AsyncMock(), embedder)

    async def texts_embedded_for(*rows: int) -> int:
        before = embedder.embed.await_count
        for row in rows:
            event = _debezium_event()
            event["after"]["sku"] = f"ROW-{row}"
            await processor.process(event)
        return int(embedder.embed.await_count - before)

    assert await texts_embedded_for(*range(2_000)) == 2_000
    assert await texts_embedded_for(*range(1, 2_000), 0) == 0
    assert await texts_embedded_for(2_000) == 1  # Row 1 was not used for longest: it has to go.
    assert await texts_embedded_for(0) == 0
    assert await texts_embedded_for(1) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (b"not json", "not a JSON object"),
        (b"[]", "not a JSON object"),
        (b"{}", "unsupported Debezium operation"),
        (b'{"op":"u"}', "sku must be the table's primary key"),
        (b'{"op":"d","before":{"sku":""},"source":{}}', "sku must be the table's primary key"),
        (b'{"op":"c","after":{"sku":"BOOT-1"},"source":{}}', "missing fields: allowed_purposes"),
    ],
)
async def test_a_message_that_can_never_be_applied_is_set_aside_with_the_reason(
    value: bytes, reason: str
) -> None:
    message = replace(_message({}), value=value)
    consumer, dlq = AsyncMock(), AsyncMock()

    await process_record(message, processor=_processor(AsyncMock()), consumer=consumer, dlq=dlq)

    set_aside, why = dlq.publish.await_args.args
    assert set_aside is message
    assert reason in why
    consumer.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "reason"),
    [
        (None, "sku must be the table's primary key"),
        (b'{"id":7}', "sku must be the table's primary key"),
        (b'{"sku":null}', "sku must be the table's primary key"),
        (b"not json", "not a JSON object"),
    ],
)
async def test_a_delete_that_does_not_name_its_row_is_set_aside(
    key: bytes | None, reason: str, recorded_topic: ReadTopic
) -> None:
    delete = replace(recorded_topic("pricing_rules-shipped")[2], key=key)
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()

    await process_record(delete, processor=_processor(store), consumer=consumer, dlq=dlq)

    store.tombstone_canonical.assert_not_awaited()
    set_aside, why = dlq.publish.await_args.args
    assert set_aside is delete
    assert reason in why
    consumer.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_row_nested_too_deeply_to_read_is_set_aside() -> None:
    nested = "[" * 100_000 + "]" * 100_000
    value = json.dumps(_debezium_event()).replace('"Promotional floor"', nested).encode()
    message = replace(_message({}), value=value)
    consumer, dlq = AsyncMock(), AsyncMock()

    await process_record(message, processor=_processor(AsyncMock()), consumer=consumer, dlq=dlq)

    dlq.publish.assert_awaited_once()
    consumer.commit.assert_awaited_once()


def _damaged(event: dict[str, Any]) -> Iterator[bytes]:
    """Yield the event with one field at a time missing, then holding each odd value."""
    for part in ("source", "before", "after", None):
        fields = event if part is None else event.get(part) or {}
        for name in fields:
            others = {key: value for key, value in fields.items() if key != name}
            for damage in (others, *(others | {name: odd} for odd in ODD_VALUES)):
                yield json.dumps(damage if part is None else event | {part: damage}).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", RECORDED_TOPICS)
async def test_no_damaged_message_can_stop_the_worker(name: str, recorded_topic: ReadTopic) -> None:
    messages = recorded_topic(name)
    insert, delete = (json.loads(messages[index].value or b"") for index in (0, 2))
    insert["after"] |= {"showcase_run_id": "run-1", "showcase_correlation_id": "showcase:run-1"}
    values = [value for event in (insert, delete) for value in _damaged(event)]
    consumer, producer = AsyncMock(), AsyncMock()

    for value in values:
        await process_record(
            replace(messages[0], value=value),
            processor=_processor(OpenSearchContextStore(AsyncMock())),
            consumer=consumer,
            dlq=_dlq(producer),
            showcase_publisher=KafkaShowcasePublisher(producer, "context.showcase.events"),
        )

    assert consumer.commit.await_count == len(values)


@pytest.mark.asyncio
async def test_a_showcase_id_too_long_to_publish_is_refused_before_anything_is_stored() -> None:
    event = _debezium_event()
    event["after"] |= {"showcase_run_id": "x" * 201, "showcase_correlation_id": "showcase:x"}
    store = AsyncMock()

    with pytest.raises(UnusableMessageError, match="showcase_run_id must be"):
        await _processor(store).process(event)

    store.index_canonical.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [0, 2], ids=["insert", "delete"])
@pytest.mark.parametrize(
    "failure",
    [
        OpenSearchConnectionError("N/A", "connection refused", OSError("connection refused")),
        TransportError(429, "cluster_block_exception", {}),
        TransportError(503, "no_shard_available_action_exception", {}),
    ],
    ids=["unreachable", "disk full", "no shard"],
)
async def test_a_temporary_index_failure_is_left_to_be_read_again(
    failure: TransportError, index: int, recorded_topic: ReadTopic
) -> None:
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()
    store.index_canonical.side_effect = failure
    store.tombstone_canonical.side_effect = failure
    message = recorded_topic("pricing_rules-default")[index]

    with pytest.raises(type(failure)):
        await process_record(message, processor=_processor(store), consumer=consumer, dlq=dlq)

    consumer.commit.assert_not_awaited()
    dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_broken_embedding_model_is_not_blamed_on_the_message(
    recorded_topic: ReadTopic,
) -> None:
    embedder = AsyncMock()
    embedder.embed.side_effect = ValueError("embedding model must return 384 dimensions")
    consumer, dlq = AsyncMock(), AsyncMock()

    with pytest.raises(ValueError, match="384 dimensions"):
        await process_record(
            recorded_topic("pricing_rules-default")[0],
            processor=_processor(AsyncMock(), embedder),
            consumer=consumer,
            dlq=dlq,
        )

    consumer.commit.assert_not_awaited()
    dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_document_the_index_refuses_is_set_aside_with_the_reason(
    recorded_topic: ReadTopic,
) -> None:
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()
    store.index_canonical.side_effect = RejectedDocumentError("failed to parse field [title]")
    message = recorded_topic("pricing_rules-default")[0]

    await process_record(message, processor=_processor(store), consumer=consumer, dlq=dlq)

    dlq.publish.assert_awaited_once_with(message, "failed to parse field [title]")
    consumer.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_change_without_its_long_text_is_set_aside_with_the_way_to_repair_it(
    recorded_topic: ReadTopic,
) -> None:
    _, change = recorded_topic("pricing_rules-long-default")
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()

    await process_record(change, processor=_processor(store), consumer=consumer, dlq=dlq)

    store.index_canonical.assert_not_awaited()
    set_aside, why = dlq.publish.await_args.args
    assert set_aside is change
    assert "content" in why
    assert "ALTER TABLE public.pricing_rules REPLICA IDENTITY FULL;" in why
    consumer.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("column", "stand_in"),
    [
        ("title", "__debezium_unavailable_value"),
        ("allowed_purposes", ["__debezium_unavailable_value"]),
    ],
)
async def test_a_stand_in_is_never_taken_for_the_value(
    column: str, stand_in: object, recorded_topic: ReadTopic
) -> None:
    event = json.loads(recorded_topic("pricing_rules-long-shipped")[1].value or b"")
    event["after"][column] = stand_in

    with pytest.raises(UnusableMessageError, match=f"did not send {column},"):
        await _processor(AsyncMock()).process(event)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    ["x" * 1_100_000, "😀" * 600_000, "x" + "😀" * 600_000],
    ids=["letters", "emoji", "half an emoji at the end"],
)
async def test_a_text_that_debezium_had_to_cut_is_never_taken_for_the_whole(
    text: str, recorded_topic: ReadTopic
) -> None:
    event = json.loads(recorded_topic("pricing_rules-long-shipped")[1].value or b"")
    event["after"]["content"] = _cut_by_debezium(text)
    assert len(json.dumps(event)) < LARGEST_KAFKA_MESSAGE

    with pytest.raises(UnusableMessageError, match="content must have at most 128,000 characters"):
        await _processor(AsyncMock()).process(event)


@pytest.mark.asyncio
async def test_a_text_is_used_as_long_as_an_answer_can_hold_it(recorded_topic: ReadTopic) -> None:
    answer = RetrievalOptions.model_json_schema()["properties"]["max_context_tokens"]
    event = json.loads(recorded_topic("pricing_rules-long-shipped")[1].value or b"")
    event["after"]["content"] = "x" * 4 * answer["maximum"]
    store = AsyncMock()

    await _processor(store).process(event)

    stored, _ = store.index_canonical.await_args.args
    assert stored["content"] == "x" * 128_000


@pytest.mark.asyncio
async def test_a_long_value_nobody_reads_may_be_missing(recorded_topic: ReadTopic) -> None:
    event = json.loads(recorded_topic("pricing_rules-long-shipped")[1].value or b"")
    event["after"]["notes"] = "__debezium_unavailable_value"
    store = AsyncMock()

    await _processor(store).process(event)

    store.index_canonical.assert_awaited_once()


def _without_jobs(event: dict[str, Any]) -> None:
    event["after"]["allowed_purposes"] = []


def _without_a_title(event: dict[str, Any]) -> None:
    del event["after"]["title"]


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [_without_jobs, _without_a_title])
async def test_a_row_leaves_search_when_its_newest_change_can_not_be_used(
    damage: Callable[[dict[str, Any]], None], recorded_topic: ReadTopic
) -> None:
    insert, change = recorded_topic("pricing_rules-long-shipped")
    event = json.loads(change.value or b"")
    damage(event)
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()
    processor = _processor(store)
    await process_record(insert, processor=processor, consumer=consumer, dlq=dlq)

    await process_record(
        replace(change, value=json.dumps(event).encode()),
        processor=processor,
        consumer=consumer,
        dlq=dlq,
    )

    stored, _ = store.index_canonical.await_args.args
    marker = store.tombstone_canonical.await_args.args[0]
    assert marker.chunk_id == stored["chunk_id"]
    assert marker.document["validity"]["is_deleted"] is True
    # It takes the place just before the change, so that the corrected change still fits.
    assert marker.source_version == event["source"]["lsn"] - 1
    dlq.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_row_leaves_search_when_the_index_refuses_its_newest_change(
    recorded_topic: ReadTopic,
) -> None:
    store, dlq = AsyncMock(), AsyncMock()
    store.index_canonical.side_effect = RejectedDocumentError("failed to parse field [title]")
    store.tombstone_canonical.side_effect = RejectedDocumentError("the key is too long as well")
    _, change = recorded_topic("pricing_rules-long-shipped")

    await process_record(change, processor=_processor(store), consumer=AsyncMock(), dlq=dlq)

    store.tombstone_canonical.assert_awaited_once()
    dlq.publish.assert_awaited_once_with(change, "failed to parse field [title]")


@pytest.mark.asyncio
async def test_a_row_that_can_not_be_hidden_yet_is_left_to_be_read_again(
    recorded_topic: ReadTopic,
) -> None:
    store, consumer, dlq = AsyncMock(), AsyncMock(), AsyncMock()
    store.tombstone_canonical.side_effect = TransportError(503, "no_shard_available", {})
    _, change = recorded_topic("pricing_rules-long-default")

    with pytest.raises(TransportError):
        await process_record(change, processor=_processor(store), consumer=consumer, dlq=dlq)

    consumer.commit.assert_not_awaited()
    dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_set_aside_message_keeps_its_bytes_and_says_why_and_where_it_came_from() -> None:
    producer = AsyncMock()
    message = replace(_message({}), value=b"\xff not json")

    await _dlq(producer).publish(message, "not a JSON object")

    producer.send_and_wait.assert_awaited_once_with(
        "context.dlq",
        value=b"\xff not json",
        key=b'{"sku":"BOOT-1"}',
        headers=[
            ("reason", b"not a JSON object"),
            ("origin", b"catalog.public.pricing_rules/0/42"),
        ],
    )


@pytest.mark.asyncio
async def test_a_message_too_large_to_set_aside_leaves_its_reason_and_origin() -> None:
    producer = AsyncMock()
    producer.send_and_wait.side_effect = [_TooLarge("1048698 bytes"), None]

    await _dlq(producer).publish(_message({}), "not a JSON object")

    producer.send_and_wait.assert_awaited_with(
        "context.dlq",
        value=b"",
        headers=[
            ("reason", b"not a JSON object"),
            ("origin", b"catalog.public.pricing_rules/0/42"),
        ],
    )


@pytest.mark.asyncio
async def test_a_reason_that_quotes_half_an_emoji_can_still_be_written() -> None:
    producer = AsyncMock()

    await _dlq(producer).publish(_message({}), "refused '\ud83d'")

    headers = dict(producer.send_and_wait.await_args.kwargs["headers"])
    assert headers["reason"] == b"refused '\\ud83d'"


@pytest.mark.asyncio
async def test_the_worker_reads_past_a_delete_and_past_bytes_that_are_not_json(
    monkeypatch: pytest.MonkeyPatch, recorded_topic: ReadTopic
) -> None:
    recorded = recorded_topic("pricing_rules-default")
    messages = [*recorded[:4], replace(recorded[0], value=b"not json"), *recorded[4:]]
    consumer, producer, client = FakeKafkaConsumer(messages), AsyncMock(), AsyncMock()
    kafka = SimpleNamespace(
        AIOKafkaConsumer=consumer.connect,
        AIOKafkaProducer=lambda **_: producer,
        errors=SimpleNamespace(MessageSizeTooLargeError=_TooLarge),
    )
    monkeypatch.setitem(sys.modules, "aiokafka", kafka)
    monkeypatch.setattr(indexer, "AsyncOpenSearch", lambda **_: client)
    monkeypatch.setattr(indexer, "SentenceTransformerEmbedder", lambda _: DeterministicEmbedder())
    monkeypatch.setenv("ACS_SIGNING_SECRET", "a sufficiently long test signing secret")

    await indexer.run()

    assert consumer.commits == len(messages)
    assert client.index.await_args.kwargs["body"]["content"] == "Boots ship in one week."
    producer.send_and_wait.assert_awaited_once()
    assert producer.send_and_wait.await_args.kwargs["value"] == b"not json"


def test_ctrl_c_ends_the_worker_without_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """docs/operations.md tells people to end a replay that way."""
    monkeypatch.setattr(indexer, "run", AsyncMock(side_effect=KeyboardInterrupt))

    indexer.main()
