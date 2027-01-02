"""Backup and restore round-trip for the real durable OpenSearch state."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import pytest
from opensearchpy import AsyncOpenSearch

from agentic_context_service.adapters.opensearch import (
    OpenSearchContextStore,
    SearchRequest,
    TombstoneRequest,
    UpsertRequest,
)
from agentic_context_service.indexer import CdcNormalizer, IndexerProcessor
from agentic_context_service.testing.kafka import RecordedMessage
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


@pytest.mark.asyncio
@pytest.mark.filterwarnings("ignore:enable_cleanup_closed ignored:DeprecationWarning")
async def test_backup_restore_round_trip_preserves_live_documents_and_tombstones(
    tmp_path: Path, recorded_topic: Callable[[str], list[RecordedMessage]]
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
        insert_boot, insert_sock, delete_boot, *_ = recorded_topic("pricing_rules-full")
        for message in (insert_boot, insert_sock, delete_boot):
            await processor.process(json.loads(message.value or b""))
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

        assert manifest.documents == 4
        assert manifest.tombstones == 2
        assert "Boots" not in archive.read_text(encoding="utf-8")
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
        rules = await target_store.search(
            SearchRequest(
                tenant_id="demo-retail",
                text="When do boots and socks ship?",
                corpora=("pricing",),
                classifications=("internal",),
                limit=10,
            )
        )
        assert [hit.source["content"] for hit in rules] == ["Socks ship in three days."]
        with pytest.raises(backup.BackupError, match="not empty"):
            await backup.restore_state(client, archive=archive, target_prefix=target)
    finally:
        await client.indices.delete(index=f"{source}-*", ignore=[404])
        await client.indices.delete(index=f"{target}-*", ignore=[404])
        await client.close()
