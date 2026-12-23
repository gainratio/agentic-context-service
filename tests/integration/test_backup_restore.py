"""Backup and restore round-trip for the real durable OpenSearch state."""

from __future__ import annotations

import importlib.util
import os
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from opensearchpy import AsyncOpenSearch

from agentic_context_service.adapters.opensearch import (
    OpenSearchContextStore,
    SearchRequest,
    TombstoneRequest,
    UpsertRequest,
)
from agentic_context_service.indexer import CdcNormalizer, IndexerProcessor
from agentic_context_service.testing.opensearch import wait_for_opensearch

ROOT = Path(__file__).resolve().parents[2]
URL = os.getenv("ACS_TEST_OPENSEARCH_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not URL,
        reason="set ACS_TEST_OPENSEARCH_URL to run the real backup/restore proof",
    ),
]


def _load_backup_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "acs_backup_restore", ROOT / "scripts/backup_restore.py"
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load scripts/backup_restore.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


backup = _load_backup_module()


def _debezium_event(*, operation: str, lsn: int) -> dict[str, Any]:
    row = {
        "sku": "NORTHSTAR-104",
        "brand": "NORTHSTAR",
        "market": "US",
        "title": "Promotional floor",
        "content": "The promotional floor is 20 percent below list.",
        "classification": "internal",
        "allowed_purposes": ["pricing-analysis"],
        "max_discount_percent": 20,
        "source_version": 7,
        "updated_at": "2026-09-19T12:00:00Z",
    }
    return {
        "before": row if operation == "d" else None,
        "after": None if operation == "d" else row,
        "source": {"connector": "postgresql", "table": "pricing_rules", "lsn": lsn},
        "op": operation,
        "ts_ms": 1_789_819_200_000,
    }


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:enable_cleanup_closed ignored:DeprecationWarning")
async def test_backup_restore_round_trip_preserves_live_documents_and_tombstones(
    tmp_path: Path,
) -> None:
    assert URL is not None
    await wait_for_opensearch(URL)
    source = f"acs-br-{uuid.uuid4().hex[:10]}"
    target = f"{source}-restore"
    archive = tmp_path / "backup.jsonl"
    client = AsyncOpenSearch(hosts=[URL])
    store = OpenSearchContextStore(client, index_prefix=source)
    try:
        await store.ensure_schema()
        processor = IndexerProcessor(
            store=store,
            normalizer=CdcNormalizer(tenant_id="demo-retail"),
        )
        await processor.process(_debezium_event(operation="u", lsn=700))
        await processor.process(_debezium_event(operation="d", lsn=900))
        await store.upsert(
            UpsertRequest(
                tenant_id="demo-retail",
                document_id="memory-live",
                source="agent",
                namespace="working",
                classification="memory",
                content={"text": "live memory note", "memory_type": "working"},
                source_version=1,
            ),
            refresh="wait_for",
        )
        await store.upsert(
            UpsertRequest(
                tenant_id="demo-retail",
                document_id="memory-tombstone",
                source="agent",
                namespace="working",
                classification="memory",
                content={"text": "removed memory note", "memory_type": "working"},
                source_version=1,
            ),
            refresh="wait_for",
        )
        await store.tombstone(
            TombstoneRequest(
                tenant_id="demo-retail",
                document_id="memory-tombstone",
                source="agent",
                source_version=2,
            ),
            refresh="wait_for",
        )
        await client.indices.refresh(index=f"{source}-institutional-read")

        manifest = await backup.backup_state(client, prefix=source, output=archive)

        assert manifest.documents == 3
        assert manifest.tombstones == 2
        restored = await backup.restore_state(client, archive=archive, target_prefix=target)
        assert restored.sha256 == manifest.sha256
        before = await backup.collect_state(client, source)
        after = await backup.collect_state(client, target)
        assert sorted((item.family, item.document_id, item.version) for item in after) == sorted(
            (item.family, item.document_id, item.version) for item in before
        )
        target_store = OpenSearchContextStore(client, index_prefix=target)
        memories = await target_store.search(
            SearchRequest(
                tenant_id="demo-retail",
                text="live memory",
                corpora=("memory",),
                namespaces=("working",),
                classifications=("memory",),
                limit=10,
            )
        )
        assert [hit.document_id for hit in memories] == ["memory-live"]
        assert (
            await target_store.get(tenant_id="demo-retail", document_id="memory-tombstone") is None
        )
        assert (
            await target_store.search(
                SearchRequest(
                    tenant_id="demo-retail",
                    text="Promotional floor",
                    corpora=("pricing",),
                    classifications=("internal",),
                    limit=10,
                )
            )
            == []
        )
        with pytest.raises(backup.BackupError, match="not empty"):
            await backup.restore_state(client, archive=archive, target_prefix=target)
    finally:
        await client.indices.delete(index=f"{source}-*", ignore=[404])
        await client.indices.delete(index=f"{target}-*", ignore=[404])
        await client.close()
