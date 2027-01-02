"""Real OpenSearch proof, enabled by ACS_TEST_OPENSEARCH_URL."""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from opensearchpy import AsyncOpenSearch
from opensearchpy.exceptions import RequestError

from agentic_context_service.adapters.opensearch import (
    OpenSearchContextStore,
    SearchRequest,
    TombstoneRequest,
    UpsertRequest,
)
from agentic_context_service.indexer import CdcNormalizer, IndexerProcessor, process_record
from agentic_context_service.testing.kafka import RecordedMessage
from agentic_context_service.testing.opensearch import wait_for_opensearch

URL = os.getenv("ACS_TEST_OPENSEARCH_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.filterwarnings("ignore:enable_cleanup_closed ignored:DeprecationWarning"),
    pytest.mark.skipif(
        not URL,
        reason="set ACS_TEST_OPENSEARCH_URL to run the real OpenSearch integration proof",
    ),
]

ReadTopic = Callable[[str], list[RecordedMessage]]
TENANT = "demo-retail"
WAYS_TO_ASK: dict[str, dict[str, Any]] = {
    "by words": {"mode": "lexical"},
    "by meaning": {"mode": "semantic"},
    "by both": {"mode": "hybrid"},
    "by record id": {"metadata_filters": {"record_id": ("BOOT-1", "SOCK-1", "LONG-1")}},
}


@dataclass(frozen=True, slots=True)
class RealIndex:
    """An index of its own, the worker that fills it, and every way to ask it a question."""

    client: AsyncOpenSearch
    store: OpenSearchContextStore
    prefix: str
    dlq: AsyncMock

    async def deliver(self, *messages: RecordedMessage) -> None:
        """Apply each message twice, with a new worker, as when one dies before it commits."""
        for message in messages:
            await self._apply(message)
            await self._apply(message)
        await self.client.indices.refresh(index=f"{self.prefix}-*")

    async def _apply(self, message: RecordedMessage) -> None:
        processor = IndexerProcessor(store=self.store, normalizer=CdcNormalizer(tenant_id=TENANT))
        await process_record(message, processor=processor, consumer=AsyncMock(), dlq=self.dlq)

    async def answers(self, purpose: str) -> dict[str, list[str]]:
        """Return the texts that each way of asking gives back."""
        question = SearchRequest(
            tenant_id=TENANT,
            text="Which rule says when boots and socks ship?",
            corpora=("pricing", "fulfillment"),
            classifications=("internal",),
            purpose=purpose,
        )
        return {
            way: sorted(
                hit.source["content"] for hit in await self.store.search(replace(question, **how))
            )
            for way, how in WAYS_TO_ASK.items()
        }

    async def everything_stored(self) -> str:
        """Return all the index holds, hidden or not."""
        found = await self.client.search(index=f"{self.prefix}-*", body={"size": 100})
        return json.dumps(found["hits"]["hits"])

    async def alter(self, method: str, action: str, body: dict[str, Any] | None = None) -> None:
        """Change the index as an operator would."""
        path = f"/{self.prefix}-institutional-v1-000001/{action}"
        await self.client.transport.perform_request(
            method, path.format(write_alias=f"{self.prefix}-institutional-write"), body=body
        )


@pytest_asyncio.fixture
async def index() -> AsyncIterator[RealIndex]:
    assert URL is not None
    await wait_for_opensearch(URL)
    prefix = f"acs-it-{uuid.uuid4().hex[:10]}"
    client = AsyncOpenSearch(hosts=[URL])
    store = OpenSearchContextStore(client, index_prefix=prefix)
    try:
        await store.ensure_schema()
        yield RealIndex(client, store, prefix, AsyncMock())
    finally:
        await client.indices.delete(index=f"{prefix}-*", ignore=[404])
        await client.close()


def _every_way(*texts: str) -> dict[str, list[str]]:
    return dict.fromkeys(WAYS_TO_ASK, sorted(texts))


@pytest.mark.asyncio
async def test_programs_that_start_at_the_same_moment_share_the_indexes(index: RealIndex) -> None:
    await index.client.indices.delete(index=f"{index.prefix}-*")

    await asyncio.gather(index.store.ensure_schema(), index.store.ensure_schema())

    assert await index.store.ready()


@pytest.mark.asyncio
async def test_a_program_that_starts_again_keeps_what_the_index_holds(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    insert_boot, *_ = recorded_topic("pricing_rules-default")
    await index.deliver(insert_boot)

    await index.store.ensure_schema()

    assert await index.answers("pricing-analysis") == _every_way("Boots ship in two days.")


@pytest.mark.asyncio
async def test_a_program_starts_again_while_the_disk_is_nearly_full(index: RealIndex) -> None:
    """OpenSearch then refuses to make any index, even one that is there."""
    no_new_index = "cluster.blocks.create_index"
    await index.client.cluster.put_settings(body={"transient": {no_new_index: True}})
    try:
        await index.store.ensure_schema()
    finally:
        await index.client.cluster.put_settings(body={"transient": {no_new_index: None}})


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", ["default", "full", "shipped"])
@pytest.mark.parametrize("source", ["pricing", "fulfillment"])
async def test_a_deleted_row_is_hidden_and_every_later_change_still_arrives(
    source: str, sent: str, index: RealIndex, recorded_topic: ReadTopic
) -> None:
    purpose = f"{source}-analysis"
    insert_boot, insert_sock, delete_boot, empty, update_sock, insert_boot_again = recorded_topic(
        f"{source}_rules-{sent}"
    )

    await index.deliver(insert_boot, insert_sock)
    assert await index.answers(purpose) == _every_way(
        "Boots ship in two days.", "Socks ship in three days."
    )

    await index.deliver(delete_boot, empty)
    assert await index.answers(purpose) == _every_way("Socks ship in three days.")
    assert "Boots" not in await index.everything_stored()

    late_insert = insert_boot
    await index.deliver(update_sock, late_insert)
    assert await index.answers(purpose) == _every_way("Socks ship the same day.")

    late_delete = delete_boot
    await index.deliver(insert_boot_again, late_delete)
    assert await index.answers(purpose) == _every_way(
        "Boots ship in one week.", "Socks ship the same day."
    )
    index.dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_row_deleted_during_the_first_snapshot_is_hidden(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    await index.deliver(*recorded_topic("pricing_rules-deleted-during-snapshot"))

    assert await index.answers("pricing-analysis") == _every_way("Socks ship in three days.")
    index.dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_changes_debezium_sends_again_after_it_was_killed_change_nothing(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    await index.deliver(*recorded_topic("pricing_rules-sent-twice"))

    assert await index.answers("pricing-analysis") == _every_way("Socks ship in three days.")
    index.dlq.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_row_opensearch_refuses_is_hidden_and_the_next_one_is_stored(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    insert_boot, insert_sock, _, _, update_sock, _ = recorded_topic("pricing_rules-default")
    bad_date = re.sub(rb'"updated_at":"[^"]+"', b'"updated_at":"soon"', update_sock.value or b"")

    await index.deliver(insert_sock, replace(update_sock, value=bad_date), insert_boot)

    assert await index.answers("pricing-analysis") == _every_way("Boots ship in two days.")
    assert "source_updated_at" in index.dlq.publish.await_args.args[1]


def _text_of(message: RecordedMessage) -> str:
    return str(json.loads(message.value or b"")["after"]["content"])


@pytest.mark.asyncio
async def test_a_long_text_survives_a_change_that_takes_a_job_off(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    insert, take_a_job_off = recorded_topic("pricing_rules-long-shipped")
    long_text = _text_of(insert)

    await index.deliver(insert)
    assert await index.answers("customer-support") == _every_way(long_text)

    await index.deliver(take_a_job_off)
    assert await index.answers("pricing-analysis") == _every_way(long_text)
    assert await index.answers("customer-support") == _every_way()


@pytest.mark.asyncio
async def test_a_row_without_its_long_text_is_hidden_until_the_text_is_there(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    insert, take_a_job_off = recorded_topic("pricing_rules-long-default")
    long_text = _text_of(insert)

    await index.deliver(insert, take_a_job_off)
    assert await index.answers("pricing-analysis") == _every_way()
    assert await index.answers("customer-support") == _every_way()

    whole = (take_a_job_off.value or b"").replace(
        _text_of(take_a_job_off).encode(), long_text.encode()
    )
    await index.deliver(replace(take_a_job_off, value=whole))
    assert await index.answers("pricing-analysis") == _every_way(long_text)
    assert await index.answers("customer-support") == _every_way()


@pytest.mark.asyncio
async def test_a_copied_row_is_hidden_when_its_first_change_can_not_be_used(
    index: RealIndex, recorded_topic: ReadTopic
) -> None:
    # Both have the same WAL position, as in the recorded delete during the first snapshot.
    read_boot, *_ = recorded_topic("pricing_rules-deleted-during-snapshot")
    first_change = (read_boot.value or b"").replace(b'"op":"r"', b'"op":"u"')
    no_jobs = first_change.replace(b'["pricing-analysis"]', b"[]")

    await index.deliver(read_boot, replace(read_boot, value=no_jobs))
    assert await index.answers("pricing-analysis") == _every_way()

    await index.deliver(read_boot)  # As when all messages are read again.
    assert await index.answers("pricing-analysis") == _every_way()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "repair"),
    [
        pytest.param(("POST", "_close"), ("POST", "_open"), id="closed"),
        pytest.param(
            ("PUT", "_alias/{write_alias}", {"is_write_index": False}),
            ("PUT", "_alias/{write_alias}", {"is_write_index": True}),
            id="not marked for writing",
        ),
        pytest.param(
            ("PUT", "_settings", {"index.default_pipeline": "gone"}),
            ("PUT", "_settings", {"index.default_pipeline": "_none"}),
            id="its pipeline is gone",
        ),
    ],
)
async def test_a_change_waits_until_the_index_is_repaired(
    fault: tuple[Any, ...], repair: tuple[Any, ...], index: RealIndex, recorded_topic: ReadTopic
) -> None:
    insert_boot, *_ = recorded_topic("pricing_rules-default")

    await index.alter(*fault)
    with pytest.raises(RequestError):
        await index.deliver(insert_boot)
    index.dlq.publish.assert_not_awaited()

    await index.alter(*repair)
    await index.client.cluster.health(index=f"{index.prefix}-*", wait_for_status="yellow")
    await index.deliver(insert_boot)
    assert await index.answers("pricing-analysis") == _every_way("Boots ship in two days.")


@pytest.mark.asyncio
async def test_a_field_the_index_does_not_know_yet_is_not_blamed_on_the_document(
    index: RealIndex,
) -> None:
    newer = {"tenant_id": TENANT, "chunk_id": "chk-1", "added_in_a_later_version": 1}

    with pytest.raises(RequestError, match="strict_dynamic_mapping_exception"):
        await index.store.index_canonical(newer, 7)


@pytest.mark.asyncio
async def test_real_opensearch_tenant_isolation_and_tombstone() -> None:
    assert URL is not None
    await wait_for_opensearch(URL)
    prefix = f"acs-it-{uuid.uuid4().hex[:10]}"
    client = AsyncOpenSearch(hosts=[URL])
    store = OpenSearchContextStore(client, index_prefix=prefix)
    try:
        await store.ensure_schema()
        await store.upsert(
            UpsertRequest(
                tenant_id="tenant-a",
                document_id="shared",
                source="catalog",
                namespace="products",
                classification="internal",
                content={"text": "Visible only to A", "memory_type": "working"},
                source_version=1,
            ),
            refresh="wait_for",
        )
        assert (
            len(
                await store.search(
                    SearchRequest(
                        tenant_id="tenant-a",
                        text="Visible",
                        corpora=("memory",),
                        namespaces=("products",),
                        classifications=("memory",),
                        limit=10,
                    )
                )
            )
            == 1
        )
        assert (
            await store.search(
                SearchRequest(
                    tenant_id="tenant-b",
                    text="Visible",
                    corpora=("memory",),
                    namespaces=("products",),
                    classifications=("memory",),
                    limit=10,
                )
            )
            == []
        )
        await store.tombstone(
            TombstoneRequest(
                tenant_id="tenant-a",
                document_id="shared",
                source="catalog",
                source_version=2,
            ),
            refresh="wait_for",
        )
        assert (
            await store.search(
                SearchRequest(
                    tenant_id="tenant-a",
                    text="Visible",
                    corpora=("memory",),
                    namespaces=("products",),
                    classifications=("memory",),
                    limit=10,
                )
            )
            == []
        )
    finally:
        await client.indices.delete(index=f"{prefix}-*", ignore=[404])
        await client.close()
