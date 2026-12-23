"""Production composition root checks."""

from __future__ import annotations

import json

import pytest

from agentic_context_service.api.request_context import AuthenticatedPrincipal
from agentic_context_service.bootstrap import build_authenticator, create_app
from agentic_context_service.config import Settings

_ASSISTANTS = [
    {
        "token": "pricing-token",
        "subject": "pricing-assistant",
        "tenant_id": "demo-retail",
        "teams": ["pricing"],
        "entitlements": ["pricing-analysis"],
    },
    {
        "token": "support-token",
        "subject": "support-assistant",
        "tenant_id": "demo-retail",
        "teams": ["support"],
        "entitlements": ["customer-support"],
    },
]


def _configure_multiple_assistants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACS_SIGNING_SECRET", "x" * 32)
    monkeypatch.delenv("ACS_DEMO_TOKEN", raising=False)
    monkeypatch.setenv("ACS_ASSISTANTS", json.dumps(_ASSISTANTS))


def test_zero_argument_factory_wires_the_complete_http_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACS_SIGNING_SECRET", "x" * 32)
    monkeypatch.setenv("ACS_DEMO_TOKEN", "local-demo-token")
    monkeypatch.setenv("ACS_DEMO_TENANT_ID", "demo-retail")
    monkeypatch.setenv("ACS_DEMO_ENTITLEMENTS", "pricing-analysis,customer-support")

    app = create_app()

    assert app.title == "Agentic Context Service"
    assert "/v1/context:retrieve" in app.openapi()["paths"]


def test_factory_accepts_each_configured_assistant_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_multiple_assistants(monkeypatch)

    app = create_app()

    assert "/v1/context:retrieve" in app.openapi()["paths"]


def test_each_assistant_token_resolves_to_its_own_identity_and_entitlements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_multiple_assistants(monkeypatch)
    authenticator = build_authenticator(Settings())

    assert authenticator.authenticate("pricing-token") == AuthenticatedPrincipal(
        subject="pricing-assistant",
        tenant_id="demo-retail",
        teams=("pricing",),
        entitlements=("pricing-analysis",),
    )
    assert authenticator.authenticate("support-token") == AuthenticatedPrincipal(
        subject="support-assistant",
        tenant_id="demo-retail",
        teams=("support",),
        entitlements=("customer-support",),
    )
    assert authenticator.authenticate("unknown-token") is None


def test_factory_refuses_unconfigured_bearer_authentication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACS_SIGNING_SECRET", "x" * 32)
    monkeypatch.delenv("ACS_DEMO_TOKEN", raising=False)
    monkeypatch.delenv("ACS_ASSISTANTS", raising=False)

    with pytest.raises(ValueError, match="ACS_DEMO_TOKEN"):
        create_app()


def test_factory_refuses_ambiguous_demo_and_assistant_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_multiple_assistants(monkeypatch)
    monkeypatch.setenv("ACS_DEMO_TOKEN", "local-demo-token")

    with pytest.raises(ValueError, match="not both"):
        create_app()


def test_assistant_configuration_refuses_duplicate_tokens_without_echoing_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACS_SIGNING_SECRET", "x" * 32)
    monkeypatch.delenv("ACS_DEMO_TOKEN", raising=False)
    monkeypatch.setenv("ACS_ASSISTANTS", json.dumps([_ASSISTANTS[0], _ASSISTANTS[0]]))

    with pytest.raises(ValueError, match="duplicate bearer token") as error:
        build_authenticator(Settings())

    assert "pricing-token" not in str(error.value)


def test_assistant_configuration_refuses_malformed_json_without_echoing_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACS_SIGNING_SECRET", "x" * 32)
    monkeypatch.delenv("ACS_DEMO_TOKEN", raising=False)
    monkeypatch.setenv("ACS_ASSISTANTS", '{"token": "do-not-echo", ')

    with pytest.raises(ValueError, match="JSON array") as error:
        build_authenticator(Settings())

    assert "do-not-echo" not in str(error.value)
