"""Sole production composition root for the API process."""

from __future__ import annotations

import json
import os
from typing import Any

from fastapi import FastAPI
from opensearchpy import AsyncOpenSearch
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentic_context_service.adapters.embedding import AsyncEmbedder, SentenceTransformerEmbedder
from agentic_context_service.adapters.observability import configure_otlp
from agentic_context_service.adapters.opa import OPAClient
from agentic_context_service.adapters.opensearch import OpenSearchContextStore
from agentic_context_service.adapters.service import GovernedContextService
from agentic_context_service.api.app import create_app as create_http_app
from agentic_context_service.api.request_context import (
    AuthenticatedPrincipal,
    BearerAuthenticator,
    StaticTokenAuthenticator,
)
from agentic_context_service.api.showcase import KafkaShowcaseConsumer, ShowcaseRegistry
from agentic_context_service.application.showcase_source import (
    FulfillmentPromiseShowcaseWriter,
    PostgresFulfillmentShowcaseStore,
)
from agentic_context_service.application.showcase_workflow import (
    FulfillmentShowcaseProcessor,
    PydanticDeepProposalProvider,
    ShowcaseWorkflowIdentity,
)
from agentic_context_service.config import Settings


class _AssistantEntry(BaseModel):
    """One statically configured assistant identity from ACS_ASSISTANTS."""

    model_config = ConfigDict(extra="forbid", strict=True)

    token: str = Field(min_length=1)
    subject: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    teams: list[str] = Field(min_length=1)
    entitlements: list[str] = Field(min_length=1)


def create_app() -> FastAPI:
    """Build a zero-argument Uvicorn factory from validated environment settings."""
    settings = Settings()
    _configure_otlp(os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))
    authenticator = build_authenticator(settings)
    service, store, client = _build_service(settings)
    showcase_writer = _showcase_writer(settings)
    showcase_registry = _showcase_registry(settings, service)
    app = create_http_app(
        service=service,
        signing_secret=settings.signing_secret.get_secret_value().encode(),
        authenticator=authenticator,
        showcase_registry=showcase_registry,
        showcase_writer=showcase_writer,
    )
    showcase_consumer = KafkaShowcaseConsumer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        topic=settings.showcase_events_topic,
        group_id=settings.showcase_kafka_group_id,
        registry=showcase_registry,
    )
    _register_lifespan(app, store, client, showcase_consumer)
    return app


def create_context_app(
    settings: Settings,
    *,
    embedder: AsyncEmbedder | None = None,
) -> FastAPI:
    """Build the authenticated retrieval API without the optional showcase Kafka consumer."""
    authenticator = build_authenticator(settings)
    service, store, client = _build_service(settings, embedder=embedder)
    app = create_http_app(
        service=service,
        signing_secret=settings.signing_secret.get_secret_value().encode(),
        authenticator=authenticator,
    )
    _register_lifespan(app, store, client, None)
    return app


def build_authenticator(settings: Settings) -> BearerAuthenticator:
    """Return the configured token authenticator, refusing ambiguous configurations."""
    if settings.assistants is not None:
        if settings.demo_token is not None:
            raise ValueError("set either ACS_ASSISTANTS or ACS_DEMO_TOKEN, not both")
        return StaticTokenAuthenticator(_assistant_principals(settings))
    token = settings.demo_token
    if token is None:
        raise ValueError("ACS_ASSISTANTS or ACS_DEMO_TOKEN is required")
    principal = AuthenticatedPrincipal(
        subject=settings.demo_subject,
        tenant_id=settings.demo_tenant_id,
        teams=(settings.demo_team_id,),
        entitlements=tuple(_csv(settings.demo_entitlements)),
    )
    return StaticTokenAuthenticator({token.get_secret_value(): principal})


def _assistant_principals(settings: Settings) -> dict[str, AuthenticatedPrincipal]:
    if settings.assistants is None:
        raise ValueError("ACS_ASSISTANTS is not configured")
    try:
        entries = _assistant_entries(settings.assistants.get_secret_value())
    except (ValidationError, ValueError):
        raise ValueError(
            "ACS_ASSISTANTS must be a JSON array of assistant identities with "
            "token, subject, tenant_id, teams, and entitlements"
        ) from None
    principals: dict[str, AuthenticatedPrincipal] = {}
    for entry in entries:
        if entry.token in principals:
            raise ValueError("ACS_ASSISTANTS contains a duplicate bearer token")
        principals[entry.token] = AuthenticatedPrincipal(
            subject=entry.subject,
            tenant_id=entry.tenant_id,
            teams=tuple(entry.teams),
            entitlements=tuple(entry.entitlements),
        )
    return principals


def _assistant_entries(raw: str) -> tuple[_AssistantEntry, ...]:
    parsed: Any = _parse_json(raw)
    if not isinstance(parsed, list) or not parsed:
        raise ValueError("ACS_ASSISTANTS must be a non-empty JSON array")
    return tuple(_AssistantEntry.model_validate(entry) for entry in parsed)


def _parse_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("ACS_ASSISTANTS is not valid JSON") from error


def _configure_otlp(endpoint: str | None) -> None:
    if endpoint:
        configure_otlp(endpoint)


def _build_service(
    settings: Settings,
    *,
    embedder: AsyncEmbedder | None = None,
) -> tuple[GovernedContextService, OpenSearchContextStore, AsyncOpenSearch]:
    client = AsyncOpenSearch(hosts=[settings.opensearch_url])
    store = OpenSearchContextStore(
        client,
        index_prefix=settings.opensearch_index_prefix,
        embedder=embedder or SentenceTransformerEmbedder(settings.embedding_model),
    )
    opa = OPAClient(settings.opa_url, timeout=settings.request_timeout_seconds)
    service = GovernedContextService(
        opa=opa,
        store=store,
        embedding_model=settings.embedding_model,
    )
    return service, store, client


def _showcase_writer(settings: Settings) -> FulfillmentPromiseShowcaseWriter | None:
    if settings.showcase_database_dsn is None:
        return None
    return FulfillmentPromiseShowcaseWriter(
        PostgresFulfillmentShowcaseStore(settings.showcase_database_dsn.get_secret_value())
    )


def _showcase_registry(
    settings: Settings,
    service: GovernedContextService,
) -> ShowcaseRegistry:
    return ShowcaseRegistry(
        FulfillmentShowcaseProcessor(
            service,
            ShowcaseWorkflowIdentity(
                subject=settings.demo_subject,
                tenant_id=settings.demo_tenant_id,
                teams=(settings.demo_team_id,),
                entitlements=tuple(_csv(settings.demo_entitlements)),
                team_id=settings.demo_team_id,
                environment=settings.environment,
                cost_center="oss",
            ),
            proposer=_showcase_proposer(settings),
        )
    )


def _register_lifespan(
    app: FastAPI,
    store: OpenSearchContextStore,
    client: AsyncOpenSearch,
    showcase_consumer: KafkaShowcaseConsumer | None,
) -> None:
    app.router.add_event_handler("startup", store.ensure_schema)
    if showcase_consumer is not None:
        app.router.add_event_handler("startup", showcase_consumer.start)
        app.router.add_event_handler("shutdown", showcase_consumer.stop)
    app.router.add_event_handler("shutdown", client.close)


def _csv(value: str) -> tuple[str, ...]:
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    if not items:
        raise ValueError("ACS_DEMO_ENTITLEMENTS must contain at least one value")
    return items


def _showcase_proposer(settings: Settings) -> PydanticDeepProposalProvider | None:
    if settings.showcase_agent_mode == "deterministic":
        return None
    if settings.agent_model is None or settings.openrouter_api_key is None:
        raise ValueError(
            "ACS_AGENT_MODEL and OPENROUTER_API_KEY are required for deep showcase mode"
        )
    return PydanticDeepProposalProvider(settings.agent_model, settings.openrouter_api_key)
