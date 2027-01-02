"""The "Use your own data" guide must name exactly what the service accepts."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentic_context_service.adapters.kafka import UnusableMessageError
from agentic_context_service.config import Settings
from agentic_context_service.indexer import CdcNormalizer, IndexerProcessor

ROOT = Path(__file__).parents[2]
ARCHITECTURE = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
GUIDE = ARCHITECTURE.split("\n## Use your own data\n", 1)[1].split("\n## ", 1)[0]
COLUMNS = tuple(
    name
    for row in re.findall(r"^\| (`.+?) \|", GUIDE, flags=re.MULTILINE)
    for name in re.findall(r"`(\w+)`", row)
)
ROW: dict[str, Any] = {
    "sku": "FAQ-1",
    "brand": "ACME",
    "market": "US",
    "title": "Boot returns",
    "content": "Customers can return boots within 45 days.",
    "classification": "public",
    "allowed_purposes": ["customer-support"],
    "source_version": 1,
    "updated_at": "2026-12-31T00:00:00+00:00",
}


def _event(row: dict[str, Any]) -> dict[str, Any]:
    source = {"name": "catalog", "connector": "postgresql", "table": "faq", "lsn": 1, "ts_ms": 1}
    return {"op": "c", "ts_ms": 1, "after": row, "source": source}


def _policy() -> dict[str, Any]:
    policy: dict[str, Any] = json.loads((ROOT / "policies/context/data.json").read_text())
    return policy


def test_the_listed_columns_are_all_the_indexer_needs() -> None:
    row = {column: ROW[column] for column in COLUMNS}
    parsed = CdcNormalizer(tenant_id="demo-retail").parse(_event(row))
    assert parsed.record == row


@pytest.mark.parametrize("column", COLUMNS)
def test_the_indexer_refuses_a_row_without_a_listed_column(column: str) -> None:
    row = {name: value for name, value in ROW.items() if name != column}
    with pytest.raises(ValueError, match=column):
        CdcNormalizer(tenant_id="demo-retail").parse(_event(row))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [{"allowed_purposes": []}, {"content": "x" * 128_001}], ids=["no jobs", "too long"]
)
async def test_a_refused_record_leaves_search_as_the_guide_says(fault: dict[str, Any]) -> None:
    assert (
        "is refused. That happens if you leave the list empty, if `content` has more than 128,000 "
        "characters, which no answer can hold, or if PostgreSQL doesn't send a long text (see "
        "step 2). The record then leaves search until you correct the row"
    ) in " ".join(GUIDE.split())
    store = AsyncMock()
    indexer = IndexerProcessor(store=store, normalizer=CdcNormalizer(tenant_id="demo-retail"))

    with pytest.raises(UnusableMessageError, match=next(iter(fault))):
        await indexer.process(_event(ROW | fault))

    store.tombstone_canonical.assert_awaited_once()


def test_the_sql_creates_exactly_the_listed_columns() -> None:
    table = re.search(r"CREATE TABLE faq \((.*?)\n\);", GUIDE, flags=re.DOTALL)
    assert table is not None
    created = re.findall(r"(\w+) (?:TEXT|BIGINT|TIMESTAMPTZ)", table.group(1))
    assert tuple(created) == COLUMNS


def test_the_guides_table_is_copied_as_whole_rows_without_another_setting() -> None:
    connector = json.loads((ROOT / "connectors/postgres-debezium/connector.json").read_text())
    assert "add `,public.faq` to the end of `table.include.list`" in " ".join(GUIDE.split())
    assert "table.include.list" in connector
    assert connector["replica.identity.autoset.values"] == ".*:FULL"


def test_the_listed_sensitivity_levels_are_the_ones_the_rules_know() -> None:
    row = next(line for line in GUIDE.splitlines() if line.startswith("| `classification`"))
    listed = set(re.findall(r"`(\w+)`", row)) - {"classification"}
    known = {
        level for levels in _policy()["classifications_by_entitlement"].values() for level in levels
    }
    assert listed == known - {"memory"}


def test_the_job_and_company_name_exist_in_the_shipped_settings() -> None:
    assistant = re.search(r"ACS_ASSISTANTS: '(.+)'", GUIDE)
    assert assistant is not None
    entry = json.loads(assistant.group(1))[0]
    assert entry["tenant_id"] == Settings.model_fields["demo_tenant_id"].default
    assert set(entry["entitlements"]) <= set(_policy()["corpora_by_purpose"])
