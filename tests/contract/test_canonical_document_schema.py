"""What the indexer stores matches the published canonical document schema."""

from __future__ import annotations

import json
from collections.abc import Callable
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentic_context_service.indexer import CdcNormalizer, IndexerProcessor
from agentic_context_service.testing.kafka import RecordedMessage

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = json.loads(
    (ROOT / "packages/contracts/jsonschema/canonical-document.schema.json").read_text("utf-8")
)
ReadTopic = Callable[[str], list[RecordedMessage]]
REQUIRED_WHEN_LIVE = (
    "title",
    "content",
    "content_vector",
    "keywords",
    "relationships",
    "governance",
    "trust_class",
    "validity.source_updated_at",
    "validity.valid_from",
    "lineage.embedding_model",
    "lineage.content_hash",
)


def _is_valid(document: dict[str, Any]) -> bool:
    return bool(import_module("jsonschema").Draft202012Validator(SCHEMA).is_valid(document))


async def _live_and_marker(
    messages: list[RecordedMessage],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return what the indexer stores for an insert, and for the delete that follows it."""
    insert, _, delete, *_ = messages
    store = AsyncMock()
    processor = IndexerProcessor(store=store, normalizer=CdcNormalizer(tenant_id="demo-retail"))
    await processor.process(json.loads(insert.value or b""))
    await processor.process(json.loads(delete.value or b""))
    marker = store.tombstone_canonical.await_args.args[0].document
    return store.index_canonical.await_args.args[0], marker


def _move(field: str, source: dict[str, Any], target: dict[str, Any]) -> None:
    """Move one field, written as `name` or `part.name`, from one document to the other."""
    *parts, name = field.split(".")
    for part in parts:
        source, target = source[part], target[part]
    target[name] = source.pop(name)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pricing_rules-full", "fulfillment_rules-default"])
async def test_a_live_document_and_its_delete_marker_match_the_schema(
    name: str, recorded_topic: ReadTopic
) -> None:
    live, marker = await _live_and_marker(recorded_topic(name))

    assert _is_valid(live)
    assert _is_valid(marker)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", REQUIRED_WHEN_LIVE)
async def test_a_live_document_needs_this_field(field: str, recorded_topic: ReadTopic) -> None:
    live, marker = await _live_and_marker(recorded_topic("pricing_rules-full"))

    _move(field, live, marker)

    assert not _is_valid(live)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", [*REQUIRED_WHEN_LIVE, "source_facts"])
async def test_a_delete_marker_may_not_keep_this_field(
    field: str, recorded_topic: ReadTopic
) -> None:
    live, marker = await _live_and_marker(recorded_topic("pricing_rules-full"))

    _move(field, live, marker)

    assert not _is_valid(marker)
