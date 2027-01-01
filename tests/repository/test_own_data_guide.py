"""The "Use your own data" guide must name exactly what the service accepts."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from agentic_context_service.config import Settings
from agentic_context_service.indexer import CdcNormalizer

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
    source = {"name": "catalog", "connector": "postgresql", "table": "faq", "lsn": 1}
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


def test_the_indexer_refuses_an_empty_list_of_jobs_as_the_guide_warns() -> None:
    assert "An empty list is refused" in GUIDE
    with pytest.raises(ValueError, match="allowed_purposes"):
        CdcNormalizer(tenant_id="demo-retail").parse(_event({**ROW, "allowed_purposes": []}))


def test_the_sql_creates_exactly_the_listed_columns() -> None:
    table = re.search(r"CREATE TABLE faq \((.*?)\n\);", GUIDE, flags=re.DOTALL)
    assert table is not None
    created = re.findall(r"(\w+) (?:TEXT|BIGINT|TIMESTAMPTZ)", table.group(1))
    assert tuple(created) == COLUMNS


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
