"""Logical backup and verified restore for the service's OpenSearch durable state.

The archive is a JSON-Lines file: one manifest line followed by one record per stored
document. It contains every document in the institutional, memory, and evidence families,
including tombstones, so a restore preserves external ordering versions and deletion
guards. Index templates and aliases are rebuilt by the normal schema provisioning step;
they are not stored in the archive.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Final, Literal

from opensearchpy import AsyncOpenSearch
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentic_context_service.adapters.opensearch import OpenSearchContextStore

SCHEMA_VERSION: Final = "acs-backup.v1"
FAMILIES: Final = ("institutional", "memory", "evidence")
_PAGE_SIZE: Final = 200
_SCROLL_SECONDS: Final = "2m"
_SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"
FamilyName = Literal["institutional", "memory", "evidence"]


class BackupError(RuntimeError):
    """The backup or restore could not be completed or verified."""


class BackupRecord(BaseModel):
    """One stored document plus the external version needed for replay safety."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["acs-backup-record"] = "acs-backup-record"
    family: FamilyName
    document_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    source: dict[str, Any]


class FamilyEvidence(BaseModel):
    """Count, tombstone count, and digest for one index family."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: FamilyName
    documents: int = Field(ge=0)
    tombstones: int = Field(ge=0)
    sha256: str = Field(pattern=_SHA256_PATTERN)


class BackupManifest(BaseModel):
    """The self-describing header that a restore verifies before writing."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    kind: Literal["acs-backup-manifest"] = "acs-backup-manifest"
    schema_version: Literal["acs-backup.v1"] = "acs-backup.v1"
    source_prefix: str = Field(min_length=1)
    generated_at: str = Field(min_length=1)
    documents: int = Field(ge=0)
    tombstones: int = Field(ge=0)
    sha256: str = Field(pattern=_SHA256_PATTERN)
    families: tuple[FamilyEvidence, ...]


class BackupArchive(BaseModel):
    """A manifest and every record read from one archive file."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    manifest: BackupManifest
    records: tuple[BackupRecord, ...]


def _record_payload(record: BackupRecord) -> bytes:
    return json.dumps(
        {
            "family": record.family,
            "document_id": record.document_id,
            "version": record.version,
            "source": record.source,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()


def _digest(records: Sequence[BackupRecord]) -> str:
    hasher = sha256()
    for record in sorted(records, key=lambda item: (item.family, item.document_id)):
        hasher.update(_record_payload(record))
    return hasher.hexdigest()


def _is_tombstone(record: BackupRecord) -> bool:
    validity = record.source.get("validity")
    if isinstance(validity, dict) and validity.get("is_deleted") is True:
        return True
    return record.source.get("deleted") is True


def _family_evidence(name: FamilyName, records: Sequence[BackupRecord]) -> FamilyEvidence:
    family_records = [record for record in records if record.family == name]
    return FamilyEvidence(
        name=name,
        documents=len(family_records),
        tombstones=sum(1 for record in family_records if _is_tombstone(record)),
        sha256=_digest(family_records),
    )


def build_manifest(
    source_prefix: str,
    records: Sequence[BackupRecord],
    *,
    generated_at: str | None = None,
) -> BackupManifest:
    """Build the manifest that makes one archive independently verifiable."""
    return BackupManifest(
        source_prefix=source_prefix,
        generated_at=generated_at or datetime.now(UTC).isoformat(),
        documents=len(records),
        tombstones=sum(1 for record in records if _is_tombstone(record)),
        sha256=_digest(records),
        families=tuple(_family_evidence(name, records) for name in FAMILIES),
    )


def _manifest_line(manifest: BackupManifest) -> str:
    return json.dumps(manifest.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _record_line(record: BackupRecord) -> str:
    return json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def write_archive(
    output: Path,
    manifest: BackupManifest,
    records: Sequence[BackupRecord],
) -> None:
    """Write the manifest and every record to a deterministic JSON-Lines archive."""
    output.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(records, key=lambda item: (item.family, item.document_id))
    lines = [_manifest_line(manifest), *(_record_line(record) for record in ordered)]
    output.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _evidence_matches(expected: BackupManifest, actual: BackupManifest) -> bool:
    return all(
        (
            expected.documents == actual.documents,
            expected.tombstones == actual.tombstones,
            expected.sha256 == actual.sha256,
            expected.families == actual.families,
        )
    )


def _verify_manifest(manifest: BackupManifest, records: Sequence[BackupRecord]) -> None:
    actual = build_manifest(
        manifest.source_prefix,
        records,
        generated_at=manifest.generated_at,
    )
    if not _evidence_matches(manifest, actual):
        raise BackupError("backup archive manifest does not match its records")


def read_archive(archive: Path) -> BackupArchive:
    """Read and verify one archive before any restore writes to a cluster."""
    lines = archive.read_text(encoding="utf-8").splitlines()
    if not lines:
        raise BackupError(f"{archive} is empty")
    try:
        manifest = BackupManifest.model_validate_json(lines[0])
        records = tuple(BackupRecord.model_validate_json(line) for line in lines[1:])
    except ValidationError as error:
        raise BackupError(f"{archive} is not a valid backup archive: {error}") from error
    _verify_manifest(manifest, records)
    return BackupArchive(manifest=manifest, records=records)


def _record_from_hit(family: FamilyName, hit: dict[str, Any]) -> BackupRecord:
    source = hit.get("_source")
    if not isinstance(source, dict):
        raise BackupError("OpenSearch hit has no object source")
    version = hit.get("_version")
    if not isinstance(version, int) or version < 1:
        raise BackupError("OpenSearch hit has no usable version; request version on search")
    return BackupRecord(
        family=family,
        document_id=str(hit["_id"]),
        version=version,
        source=source,
    )


async def _scroll_family(
    client: AsyncOpenSearch,
    alias: str,
    family: FamilyName,
) -> list[BackupRecord]:
    response = await client.search(
        index=alias,
        body={
            "query": {"match_all": {}},
            "sort": ["_doc"],
            "size": _PAGE_SIZE,
        },
        params={"scroll": _SCROLL_SECONDS, "version": "true"},
    )
    scroll_id = response.get("_scroll_id")
    try:
        return await _collect_scroll(client, family, response)
    finally:
        if scroll_id is not None:
            await client.clear_scroll(scroll_id=scroll_id)


async def _collect_scroll(
    client: AsyncOpenSearch,
    family: FamilyName,
    response: Any,
) -> list[BackupRecord]:
    records: list[BackupRecord] = []
    while True:
        hits = response.get("hits", {}).get("hits", [])
        if not hits:
            return records
        records.extend(_record_from_hit(family, hit) for hit in hits)
        scroll_id = response.get("_scroll_id")
        if scroll_id is None:
            return records
        response = await client.scroll(
            scroll_id=scroll_id,
            params={"scroll": _SCROLL_SECONDS},
        )


async def collect_state(client: AsyncOpenSearch, prefix: str) -> tuple[BackupRecord, ...]:
    """Return every stored document across the three durable index families."""
    records: list[BackupRecord] = []
    for family in FAMILIES:
        records.extend(await _scroll_family(client, f"{prefix}-{family}-read", family))
    return tuple(records)


async def backup_state(
    client: AsyncOpenSearch,
    *,
    prefix: str,
    output: Path,
) -> BackupManifest:
    """Export one verified archive and return the manifest that was written."""
    records = await collect_state(client, prefix)
    manifest = build_manifest(prefix, records)
    write_archive(output, manifest, records)
    return manifest


async def _ensure_empty(client: AsyncOpenSearch, prefix: str) -> None:
    for family in FAMILIES:
        alias = f"{prefix}-{family}-read"
        count = await client.count(index=alias)
        if int(count.get("count", 0)) > 0:
            raise BackupError(f"restore target {prefix!r} is not empty")


async def _write_records(
    client: AsyncOpenSearch,
    target_prefix: str,
    records: Sequence[BackupRecord],
) -> None:
    # The bulk API rejects per-action version metadata. Each document is written with the
    # same external version its CDC projection used, so replay ordering stays protected.
    for record in records:
        await client.index(
            index=f"{target_prefix}-{record.family}-write",
            id=record.document_id,
            body=record.source,
            require_alias=True,
            version=record.version,
            version_type="external",
            refresh=False,
        )
    for family in FAMILIES:
        await client.indices.refresh(index=f"{target_prefix}-{family}-read")


async def restore_state(
    client: AsyncOpenSearch,
    *,
    archive: Path,
    target_prefix: str,
) -> BackupManifest:
    """Restore a verified archive into an empty prefix and verify the result."""
    loaded = read_archive(archive)
    store = OpenSearchContextStore(client, index_prefix=target_prefix)
    await store.ensure_schema()
    await _ensure_empty(client, target_prefix)
    await _write_records(client, target_prefix, loaded.records)
    restored = build_manifest(target_prefix, await collect_state(client, target_prefix))
    actual = restored.model_copy(update={"source_prefix": loaded.manifest.source_prefix})
    if not _evidence_matches(loaded.manifest, actual):
        raise BackupError("restored OpenSearch state does not match the backup manifest")
    return loaded.manifest


def _url(value: str | None) -> str:
    url = value or os.environ.get("ACS_OPENSEARCH_URL")
    if not url:
        raise BackupError("set --url or ACS_OPENSEARCH_URL")
    return url


async def _run(args: argparse.Namespace) -> int:
    url = _url(args.url)
    client = AsyncOpenSearch(hosts=[url])
    try:
        if args.command == "backup":
            manifest = await backup_state(client, prefix=args.prefix, output=args.output)
            print(
                f"Backup wrote {manifest.documents} documents "
                f"({manifest.tombstones} tombstones) to {args.output}"
            )
            return 0
        manifest = await restore_state(
            client,
            archive=args.archive,
            target_prefix=args.target_prefix,
        )
        print(
            f"Restore verified {manifest.documents} documents "
            f"({manifest.tombstones} tombstones) under {args.target_prefix}"
        )
        return 0
    finally:
        await client.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=None, help="OpenSearch base URL")
    commands = parser.add_subparsers(dest="command", required=True)

    backup = commands.add_parser("backup", help="write a verified logical archive")
    backup.add_argument(
        "--prefix",
        default=os.environ.get("ACS_OPENSEARCH_INDEX_PREFIX", "context"),
        help="source index prefix",
    )
    backup.add_argument("--output", type=Path, required=True, help="archive file to write")

    restore = commands.add_parser("restore", help="restore into an empty prefix and verify")
    restore.add_argument("--archive", type=Path, required=True, help="archive file to read")
    restore.add_argument("--target-prefix", required=True, help="empty prefix to restore into")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except BackupError as error:
        print(f"backup/restore: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
