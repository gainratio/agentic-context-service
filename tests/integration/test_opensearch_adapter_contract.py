"""Adapter contract checks that do not require a running OpenSearch node."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from opensearchpy.exceptions import (
    AuthorizationException,
    ConflictError,
    RequestError,
    TransportError,
)
from opensearchpy.exceptions import ConnectionError as OpenSearchConnectionError

from agentic_context_service.adapters.opensearch import (
    CanonicalTombstone,
    OpenSearchContextStore,
    RejectedDocumentError,
    SearchRequest,
    TombstoneRequest,
    UpsertRequest,
)

CANONICAL_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "connectors/opensearch/index-template.json"
)


@pytest.fixture
def client() -> Any:
    fake = AsyncMock()
    fake.indices.exists.return_value = False
    return fake


@pytest.mark.asyncio
async def test_schema_bootstrap_is_explicit(client: Any) -> None:
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    await store.ensure_schema()

    client.indices.put_index_template.assert_any_call(
        name="acs-test-institutional-v1",
        body=store.index_template,
    )
    assert client.indices.create.await_count == 3
    create = client.indices.create.await_args_list[0].kwargs
    assert create["index"] == "acs-test-institutional-v1-000001"
    assert "dynamic" in create["body"]["mappings"]
    client.indices.put_alias.assert_any_call(
        index=create["index"], name="acs-test-institutional-write", body={"is_write_index": True}
    )


@pytest.mark.asyncio
async def test_an_index_that_another_program_made_a_moment_ago_is_used(client: Any) -> None:
    client.indices.create.side_effect = _refusal(
        "resource_already_exists_exception", "index [acs-test-evidence-v1-000001] already exists"
    )

    await OpenSearchContextStore(client, index_prefix="acs-test").ensure_schema()

    aliases = {call.kwargs["name"] for call in client.indices.put_alias.await_args_list}
    assert {"acs-test-evidence-read", "acs-test-evidence-write"} <= aliases


@pytest.mark.asyncio
async def test_a_program_starts_again_while_the_disk_is_nearly_full(client: Any) -> None:
    """OpenSearch then refuses to make any index, even one that is there."""
    client.indices.exists.return_value = True
    client.indices.create.side_effect = AuthorizationException(
        403, "index_create_block_exception", {}
    )

    await OpenSearchContextStore(client, index_prefix="acs-test").ensure_schema()


@pytest.mark.asyncio
async def test_any_other_refusal_to_create_an_index_stops_the_start(client: Any) -> None:
    client.indices.create.side_effect = _refusal(
        "validation_exception", "this action would add [1] shards, but this cluster has [1000]"
    )

    with pytest.raises(RequestError, match="validation_exception"):
        await OpenSearchContextStore(client, index_prefix="acs-test").ensure_schema()


def test_the_adapter_provisions_exactly_the_canonical_index_template(client: Any) -> None:
    canonical = json.loads(CANONICAL_TEMPLATE.read_text(encoding="utf-8"))

    provisioned = OpenSearchContextStore(client, index_prefix="context").index_template

    del canonical["_meta"], provisioned["_meta"]
    assert provisioned == canonical


@pytest.mark.asyncio
async def test_upsert_requires_alias_and_external_versioning(client: Any) -> None:
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    await store.upsert(
        UpsertRequest(
            tenant_id="tenant-a",
            document_id="doc-7",
            source="catalog",
            namespace="products",
            classification="internal",
            content={"title": "Red shoes"},
            source_version=42,
        )
    )

    kwargs = client.index.await_args.kwargs
    assert kwargs["index"] == "acs-test-memory-write"
    assert kwargs["id"] == "tenant-a:doc-7"
    assert kwargs["require_alias"] is True
    assert kwargs["version"] == 42
    assert kwargs["version_type"] == "external"
    assert kwargs["body"]["tenant_id"] == "tenant-a"
    assert kwargs["body"]["deleted"] is False


@pytest.mark.asyncio
async def test_equal_canonical_replay_is_acknowledged_but_divergence_is_rejected(
    client: Any,
) -> None:
    class VersionConflict(Exception):
        status_code = 409

    client.index.side_effect = VersionConflict("conflict")
    document = {
        "tenant_id": "tenant-a",
        "document_id": "doc-1",
        "chunk_id": "chunk-1",
        "validity": {"is_deleted": False},
    }
    client.get.return_value = {"_version": 7, "_source": document}
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    await store.index_canonical(document, 7)

    client.get.assert_awaited_once_with(index="acs-test-institutional-read", id="tenant-a:chunk-1")
    client.get.reset_mock()
    client.get.return_value = {"_version": 7, "_source": {**document, "title": "forged"}}
    with pytest.raises(ValueError, match="divergent"):
        await store.index_canonical(document, 7)


def _document(**fields: object) -> dict[str, Any]:
    names = {"tenant_id": "tenant-a", "document_id": "doc-1", "chunk_id": "chunk-1"}
    return names | {"validity": {"is_deleted": False}} | fields


def _already_stored(client: Any, version: int, document: dict[str, Any]) -> OpenSearchContextStore:
    client.index.side_effect = ConflictError(409, "version_conflict_engine_exception", {})
    client.get.return_value = {"_version": version, "_source": document}
    return OpenSearchContextStore(client, index_prefix="acs-test")


@pytest.mark.asyncio
async def test_a_change_older_than_the_stored_one_is_ignored(client: Any) -> None:
    store = _already_stored(client, 9, _document(validity={"is_deleted": True}))

    await store.index_canonical(_document(title="an old title"), 7)


@pytest.mark.asyncio
async def test_a_replay_is_recognised_although_the_index_rounds_its_vector(client: Any) -> None:
    store = _already_stored(client, 7, _document(content_vector=[0.10000000149011612]))

    await store.index_canonical(_document(content_vector=[0.1]), 7)


@pytest.mark.asyncio
async def test_only_the_time_it_was_sent_may_differ_when_a_change_is_sent_again(
    client: Any,
) -> None:
    validity = {"valid_from": "2027-01-01T03:00:00Z", "indexed_at": "2027-01-01T03:00:01Z"}
    sent_later = validity | {"indexed_at": "2027-01-01T03:00:31Z"}
    store = _already_stored(client, 7, _document(validity=validity))

    await store.index_canonical(_document(validity=sent_later), 7)

    with pytest.raises(RejectedDocumentError, match="divergent"):
        await store.index_canonical(
            _document(validity=sent_later | {"valid_from": "2027-01-01T04:00:00Z"}), 7
        )


def _refusal(error_type: str, reason: str, cause: str = "") -> RequestError:
    """Build a refusal as OpenSearch 3.8.0 words it."""
    error: dict[str, Any] = {"type": error_type, "reason": reason}
    if cause:
        error["caused_by"] = {"reason": cause}
    return RequestError(400, error_type, {"error": error})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refusal",
    [
        _refusal(
            "mapper_parsing_exception",
            "failed to parse field [title] of type [text] in document with id '1'",
            "Can't get text on a START_OBJECT at 1:77",
        ),
        _refusal(
            "illegal_argument_exception", "Document contains at least one immense term in field"
        ),
    ],
    ids=["a value it can't read", "a word that is too long"],
)
async def test_a_document_opensearch_refuses_is_reported_as_rejected(
    client: Any, refusal: RequestError
) -> None:
    client.index.side_effect = refusal
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    with pytest.raises(RejectedDocumentError, match=refusal.error):
        await store.index_canonical(_document(), 7)


@pytest.mark.asyncio
async def test_a_document_without_a_usable_version_is_reported_as_rejected(client: Any) -> None:
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    with pytest.raises(RejectedDocumentError, match="source_version must be positive"):
        await store.index_canonical(_document(), 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        OpenSearchConnectionError("N/A", "connection refused", OSError("connection refused")),
        TransportError(503, "no_shard_available_action_exception", {}),
        RequestError(400, "<html>Bad Request</html>", None),
        _refusal("index_closed_exception", "closed"),
        _refusal("illegal_argument_exception", "no write index is defined for alias [a]."),
        _refusal("illegal_argument_exception", "pipeline with id [p] does not exist"),
        _refusal(
            "strict_dynamic_mapping_exception",
            "mapping set to strict, dynamic introduction of [title] within [_doc] is not allowed",
        ),
        _refusal(
            "mapper_parsing_exception",
            "failed to parse field [content_vector] of type [knn_vector] in document with id '1'",
            "Parsing the created knn vector fields prior to indexing has failed as the circuit"
            " breaker triggered.",
        ),
        _refusal(
            "mapper_parsing_exception",
            "failed to parse field [content_vector] of type [knn_vector] in document with id '1'",
            "Vector dimension mismatch. Expected: 768, Given: 384",
        ),
    ],
    ids=[
        "unreachable",
        "no shard",
        "a proxy's answer",
        "index closed",
        "no index to write to",
        "pipeline gone",
        "field unknown to the index",
        "no memory for vectors",
        "index for vectors of another size",
    ],
)
async def test_a_failure_of_the_cluster_is_not_blamed_on_the_document(
    client: Any, failure: TransportError
) -> None:
    client.index.side_effect = failure
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    with pytest.raises(TransportError) as raised:
        await store.index_canonical(_document(), 7)

    assert raised.value is failure


@pytest.mark.asyncio
async def test_delete_is_a_versioned_durable_tombstone(client: Any) -> None:
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    await store.tombstone(
        TombstoneRequest(
            tenant_id="tenant-a",
            document_id="doc-7",
            source="catalog",
            source_version=43,
        )
    )

    kwargs = client.index.await_args.kwargs
    assert kwargs["require_alias"] is True
    assert kwargs["version"] == 43
    assert kwargs["version_type"] == "external"
    assert kwargs["body"]["tenant_id"] == "tenant-a"
    assert kwargs["body"]["document_id"] == "doc-7"
    assert kwargs["body"]["deleted"] is True
    assert kwargs["body"]["content"] == {}
    client.delete.assert_not_called()


@pytest.mark.asyncio
async def test_search_always_injects_tenant_and_live_document_filters(client: Any) -> None:
    client.search.return_value = {"hits": {"hits": []}}
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    await store.search(
        SearchRequest(
            tenant_id="tenant-a",
            text="red shoes",
            corpora=("catalog",),
            namespaces=("products",),
            classifications=("public", "internal"),
            limit=5,
        )
    )

    assert client.search.await_count == 2
    lexical = client.search.await_args_list[0].kwargs["body"]
    semantic = client.search.await_args_list[1].kwargs["body"]
    filters = lexical["query"]["bool"]["filter"]
    assert {"term": {"tenant_id": "tenant-a"}} in filters
    assert {"term": {"validity.is_deleted": False}} in filters
    assert {"terms": {"domain": ["catalog"]}} in filters
    assert client.search.await_args.kwargs["index"] == "acs-test-institutional-read"
    assert semantic["query"]["bool"]["must"][0]["knn"]


@pytest.mark.asyncio
async def test_hybrid_search_records_component_ranks_and_fuses_with_rrf(client: Any) -> None:
    def raw(document_id: str) -> dict[str, Any]:
        return {
            "_score": 1.0,
            "_source": {
                "tenant_id": "tenant-a",
                "document_id": document_id,
                "chunk_id": f"{document_id}:0",
                "domain": "pricing",
                "keywords": ["NORTHSTAR"],
                "governance": {
                    "classification": "internal",
                    "allowed_purposes": ["pricing-analysis"],
                    "region": "US",
                },
                "validity": {"is_deleted": False},
            },
        }

    client.search.side_effect = [
        {"hits": {"hits": [raw("exact"), raw("both")]}},
        {"hits": {"hits": [raw("both"), raw("paraphrase")]}},
    ]
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    hits = await store.search(
        SearchRequest(
            tenant_id="tenant-a",
            text="NORTHSTAR-104",
            corpora=("pricing",),
            classifications=("internal",),
            limit=3,
            candidate_limit=10,
            metadata_filters={"brand": ("NORTHSTAR",), "market": ("US",)},
        )
    )

    assert [hit.document_id for hit in hits] == ["both", "exact", "paraphrase"]
    assert hits[0].lexical_rank == 2
    assert hits[0].semantic_rank == 1
    filters = client.search.await_args_list[0].kwargs["body"]["query"]["bool"]["filter"]
    assert {"terms": {"keywords": ["NORTHSTAR"]}} in filters
    assert {"terms": {"governance.region": ["US"]}} in filters


@pytest.mark.asyncio
async def test_typed_source_facts_are_projected_only_when_policy_allows(client: Any) -> None:
    source = {
        "tenant_id": "tenant-a",
        "document_id": "pricing-104",
        "chunk_id": "pricing-104:0",
        "domain": "pricing",
        "governance": {"classification": "internal", "allowed_purposes": ["pricing-analysis"]},
        "validity": {"is_deleted": False},
        "source_facts": {
            "kind": "retail_pricing_rule.v1",
            "sku": "NORTHSTAR-104",
            "max_discount_percent": 20,
            "source_version": 7,
        },
    }
    client.search.side_effect = [
        {"hits": {"hits": [{"_score": 1.0, "_source": source}]}},
        {"hits": {"hits": [{"_score": 1.0, "_source": source}]}},
    ]
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    denied = await store.search(
        SearchRequest(
            tenant_id="tenant-a",
            text="NORTHSTAR-104",
            corpora=("pricing",),
            classifications=("internal",),
            purpose="pricing-analysis",
            allowed_fields=("source", "validity", "trust_class"),
        )
    )
    assert "source_facts" not in denied[0].source

    client.search.side_effect = [
        {"hits": {"hits": [{"_score": 1.0, "_source": source}]}},
        {"hits": {"hits": [{"_score": 1.0, "_source": source}]}},
    ]
    allowed = await store.search(
        SearchRequest(
            tenant_id="tenant-a",
            text="NORTHSTAR-104",
            corpora=("pricing",),
            classifications=("internal",),
            purpose="pricing-analysis",
            allowed_fields=("source", "validity", "trust_class", "source_facts"),
        )
    )
    assert allowed[0].source["source_facts"]["max_discount_percent"] == 20


@pytest.mark.asyncio
async def test_vector_failure_falls_back_only_when_policy_allows(client: Any) -> None:
    client.search.return_value = {
        "hits": {
            "hits": [
                {
                    "_score": 1.0,
                    "_source": {
                        "tenant_id": "tenant-a",
                        "document_id": "exact",
                        "chunk_id": "exact:0",
                        "domain": "pricing",
                        "governance": {
                            "classification": "internal",
                            "allowed_purposes": ["pricing-analysis"],
                        },
                        "validity": {"is_deleted": False},
                    },
                }
            ]
        }
    }
    embedder = AsyncMock()
    embedder.embed.side_effect = RuntimeError("vector unavailable")
    store = OpenSearchContextStore(client, index_prefix="acs-test", embedder=embedder)
    base = SearchRequest(
        tenant_id="tenant-a",
        text="exact",
        corpora=("pricing",),
        classifications=("internal",),
        limit=3,
    )

    with pytest.raises(RuntimeError, match="vector unavailable"):
        await store.search(base)

    allowed = SearchRequest(
        tenant_id="tenant-a",
        text="exact",
        corpora=("pricing",),
        classifications=("internal",),
        limit=3,
        allow_lexical_fallback=True,
    )
    hits = await store.search(allowed)
    assert hits[0].degraded is True
    assert hits[0].lexical_rank == 1
    assert hits[0].semantic_rank is None


@pytest.mark.asyncio
async def test_get_cannot_fetch_cross_tenant_identity(client: Any) -> None:
    client.get.return_value = {"found": True, "_source": {"tenant_id": "tenant-b"}}
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    assert await store.get(tenant_id="tenant-a", document_id="doc-7") is None


@pytest.mark.asyncio
async def test_canonical_index_tombstone_memory_search_and_freshness(client: Any) -> None:
    client.search.return_value = {
        "hits": {
            "hits": [
                {
                    "_score": 0.7,
                    "_source": {
                        "tenant_id": "tenant-a",
                        "document_id": "mem-1",
                        "namespace": "orders",
                        "deleted": False,
                    },
                }
            ]
        }
    }
    client.count.return_value = {"count": 4}
    store = OpenSearchContextStore(client, index_prefix="acs-test")
    document = {
        "tenant_id": "tenant-a",
        "document_id": "doc-1",
        "chunk_id": "chunk-1",
        "validity": {"is_deleted": False},
    }

    await store.index_canonical(document, 4)
    await store.tombstone_canonical(
        CanonicalTombstone(
            tenant_id="tenant-a",
            document_id="doc-1",
            chunk_id="chunk-1",
            source="postgresql",
            source_version=5,
            document={**document, "validity": {"is_deleted": True}},
        )
    )
    hits = await store.search(
        SearchRequest(
            tenant_id="tenant-a",
            text="preference",
            corpora=("memory",),
            namespaces=("orders",),
        )
    )
    freshness = await store.freshness(tenant_id="tenant-a", source="postgresql")

    assert hits[0].document_id == "mem-1"
    assert client.search.await_args.kwargs["index"] == "acs-test-memory-read"
    assert freshness == {"source": "postgresql", "live_documents": 4}
    filters = client.count.await_args.kwargs["body"]["query"]["bool"]["filter"]
    assert {"term": {"tenant_id": "tenant-a"}} in filters


@pytest.mark.asyncio
async def test_memory_search_enforces_type_expiry_and_lifecycle_filters(client: Any) -> None:
    client.search.return_value = {"hits": {"hits": []}}
    store = OpenSearchContextStore(client, index_prefix="acs-test")

    await store.search(
        SearchRequest(
            tenant_id="tenant-a",
            text="preference",
            corpora=("memory",),
            namespaces=("safe",),
            memory_types=("working",),
            limit=5,
        )
    )

    filters = client.search.await_args.kwargs["body"]["query"]["bool"]["filter"]
    assert {"terms": {"content.memory_type": ["working"]}} in filters
    assert any("content.expires_at" in str(item) for item in filters)
    assert any("superseded" in str(item) and "expired" in str(item) for item in filters)


@pytest.mark.asyncio
async def test_readiness_and_validation_fail_closed(client: Any) -> None:
    store = OpenSearchContextStore(client, index_prefix="acs-test")
    client.cluster.health.return_value = {"status": "yellow"}
    client.indices.exists_alias.return_value = True
    assert await store.ready() is True

    client.cluster.health.side_effect = RuntimeError("offline")
    assert await store.ready() is False

    with pytest.raises(ValueError, match="tenant_id"):
        await store.search(SearchRequest(tenant_id="", text="x"))
    with pytest.raises(ValueError, match="limit"):
        await store.search(SearchRequest(tenant_id="a", text="x", limit=101))
    with pytest.raises(ValueError, match="classifications"):
        await store.search(SearchRequest(tenant_id="a", text="x"))
    with pytest.raises(ValueError, match="positive"):
        await store.upsert(
            UpsertRequest(
                tenant_id="a",
                document_id="d",
                source="memory",
                namespace="n",
                classification="memory",
                content={},
                source_version=0,
            )
        )
