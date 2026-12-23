"""The logical backup archive is deterministic and verifies itself before restore."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/backup_restore.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("acs_backup_restore_unit", SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load scripts/backup_restore.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


backup = _load()


def _records() -> tuple[object, object]:
    live = backup.BackupRecord(
        family="memory",
        document_id="a:live",
        version=1,
        source={"deleted": False, "content": {"text": "keep"}},
    )
    tombstone = backup.BackupRecord(
        family="institutional",
        document_id="b:tombstone",
        version=900,
        source={"validity": {"is_deleted": True}},
    )
    return live, tombstone


def test_archive_round_trip_preserves_digest_versions_and_tombstone_counts(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "backup.jsonl"
    records = _records()
    manifest = backup.build_manifest("context", records, generated_at="2026-01-02T00:00:00+00:00")

    backup.write_archive(archive, manifest, records)
    loaded = backup.read_archive(archive)

    assert loaded.manifest == manifest
    assert [record.version for record in loaded.records] == [900, 1]
    assert loaded.manifest.documents == 2
    assert loaded.manifest.tombstones == 1
    assert [family.name for family in manifest.families] == [
        "institutional",
        "memory",
        "evidence",
    ]
    assert (manifest.families[0].documents, manifest.families[0].tombstones) == (1, 1)
    assert (manifest.families[1].documents, manifest.families[1].tombstones) == (1, 0)


def test_archive_rejects_a_record_changed_after_the_manifest_was_written(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "backup.jsonl"
    records = _records()
    manifest = backup.build_manifest("context", records)
    backup.write_archive(archive, manifest, records)
    lines = archive.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[2])
    record["source"]["deleted"] = True
    lines[2] = json.dumps(record)
    archive.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(backup.BackupError, match="manifest does not match"):
        backup.read_archive(archive)


def test_archive_rejects_missing_versions_from_a_search_hit() -> None:
    with pytest.raises(backup.BackupError, match="no usable version"):
        backup._record_from_hit("memory", {"_id": "x", "_source": {}})
