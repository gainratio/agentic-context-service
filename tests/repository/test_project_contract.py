from __future__ import annotations

import ast
import json
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
import yaml

ROOT = Path(__file__).parents[2]
SIGNING_KEY = "ACS_SIGNING_" + "SECRET"


def test_required_oss_files_exist() -> None:
    required = {
        ".env.example",
        "CLAUDE.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "README.md",
        "SECURITY.md",
        "docs/architecture/index.html",
        "docs/specification.md",
        "docs/threat-model/README.md",
        "packages/contracts/openapi.yaml",
    }
    missing = sorted(path for path in required if not (ROOT / path).is_file())
    assert not missing, f"missing required OSS artifacts: {missing}"


def test_makefile_is_only_a_thin_poe_wrapper() -> None:
    text = (ROOT / "Makefile").read_text()
    targets = {
        "bootstrap",
        "format",
        "lint",
        "unit",
        "integration",
        "bdd",
        "security",
        "eval",
        "up",
        "seed",
        "demo",
        "down",
        "clean",
        "verify",
    }
    assert targets.issubset(set(re.findall(r"\b[a-z]+", text.splitlines()[0])))
    assert text.count("uv run poe") == 1


def test_example_environment_contains_no_secret() -> None:
    values = {}
    for line in (ROOT / ".env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    assert values
    assert all("sk-" not in value and "ghp_" not in value for value in values.values())
    assert values[SIGNING_KEY] == "replace-with-at-least-32-characters"


def test_openapi_has_every_required_endpoint_and_no_raw_dsl() -> None:
    document = yaml.safe_load((ROOT / "packages/contracts/openapi.yaml").read_text())
    required = {
        "/v1/context:retrieve",
        "/v1/context:batchRetrieve",
        "/v1/memories",
        "/v1/memories:search",
        "/v1/memories/{id}",
        "/v1/feedback",
        "/v1/sources/{source}/freshness",
        "/health/live",
        "/health/ready",
    }
    assert required.issubset(document["paths"])
    serialized = str(document).lower()
    assert "opensearch_dsl" not in serialized
    assert "raw_dsl" not in serialized


def test_local_indexer_consumes_every_declared_showcase_cdc_topic() -> None:
    compose = yaml.safe_load((ROOT / "deploy/compose/docker-compose.yml").read_text())
    indexer_environment = compose["services"]["indexer"]["environment"]

    assert indexer_environment["ACS_KAFKA_TOPICS"] == (
        "catalog.public.pricing_rules,fulfillment.public.fulfillment_rules"
    )


@pytest.mark.parametrize("name", ["connector.json", "fulfillment-connector.json"])
def test_a_connector_gets_the_whole_row_of_the_tables_it_reads_and_sends_it_once(name: str) -> None:
    connector = json.loads((ROOT / "connectors/postgres-debezium" / name).read_text())
    transform = f"transforms.{connector['transforms']}"

    # Debezium applies this only to the tables in `table.include.list`.
    assert connector["replica.identity.autoset.values"] == ".*:FULL"
    # With the old row beside the new one, a row of half a megabyte no longer fits in a message.
    assert (
        connector[f"{transform}.type"] == "org.apache.kafka.connect.transforms.ReplaceField$Value"
    )
    assert connector[f"{transform}.exclude"] == "before"


@pytest.mark.parametrize("name", ["connector.json", "fulfillment-connector.json"])
def test_a_text_that_no_answer_can_hold_is_cut_so_that_its_row_fits_in_a_message(name: str) -> None:
    """Debezium drops a change that is too large, and the old version would stay in search."""
    connector = json.loads((ROOT / "connectors/postgres-debezium" / name).read_text())

    # One more than the indexer accepts, so that it can tell that the text was cut.
    assert connector["column.truncate.to.128001.chars"] == ".*"


def test_inward_layers_import_no_vendor_frameworks() -> None:
    forbidden = {
        "fastapi",
        "pydantic",
        "opensearchpy",
        "aiokafka",
        "httpx",
        "langgraph",
        "sentence_transformers",
    }
    files = [
        *ROOT.glob("src/agentic_context_service/domain/**/*.py"),
        *ROOT.glob("src/agentic_context_service/application/**/*.py"),
        *ROOT.glob("src/agentic_context_service/ports/**/*.py"),
    ]
    violations: list[str] = []
    for path in files:
        tree = ast.parse(path.read_text())
        imports = {
            node.names[0].name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
        }
        imports.update(
            node.module.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module
        )
        if imports & forbidden:
            violations.append(f"{path.relative_to(ROOT)}: {sorted(imports & forbidden)}")
    assert not violations, "inward dependency violations:\n" + "\n".join(violations)


def test_personal_project_has_no_gap_inc_reference() -> None:
    prohibited = "gap" + " inc"
    text_paths = [
        path
        for path in ROOT.rglob("*")
        if path.is_file()
        and ".git" not in path.parts
        and ".venv" not in path.parts
        and path.suffix in {"", ".md", ".py", ".toml", ".yaml", ".yml", ".json", ".rego"}
    ]
    offenders = [
        str(path.relative_to(ROOT))
        for path in text_paths
        if prohibited in path.read_text(errors="ignore").lower()
    ]
    assert not offenders, f"personal project contains prohibited employer reference: {offenders}"


def test_project_is_mit_licensed_everywhere_it_states_its_license() -> None:
    license_text = (ROOT / "LICENSE").read_text()
    assert license_text.startswith("MIT License\n\nCopyright (c) 2026 Harish Seshadri\n")
    pyproject = (ROOT / "pyproject.toml").read_text()
    assert 'license = "MIT"' in pyproject
    assert "License :: OSI Approved :: MIT License" in pyproject
    openapi = yaml.safe_load((ROOT / "packages/contracts/openapi.yaml").read_text())
    assert openapi["info"]["license"] == {"name": "MIT", "identifier": "MIT"}
    assert "License: MIT" in (ROOT / "docs/specification.md").read_text()
    assert "license-MIT" in (ROOT / "README.md").read_text()
    own_docs = ("README.md", "CONTRIBUTING.md", "THIRD_PARTY_NOTICES.md", "docs/specification.md")
    for path in (*own_docs, "pyproject.toml", "packages/contracts/openapi.yaml"):
        assert "apache" not in (ROOT / path).read_text().lower(), path


# gainratio/ci (moved from hseshadr/ci, same history) main at #109; must stay at or after it.
# With an older pin, the weekly security audit accepts a uv.lock that is out of date and passes
# over packages it can't look up, such as the CPU build of torch.
CI_MODULE_PIN = "03e7c5cb184e3b91fafa1ee65b87e4e0da3df185"


def test_ci_modules_pinned_to_reviewed_commit() -> None:
    deps = json.loads((ROOT / "dagger.json").read_text())["dependencies"]
    # GitHub redirects git fetches for moved repos today, but not forever: pin the new owner.
    assert not [d for d in deps if "github.com/hseshadr/ci/" in d["source"]]
    ci_deps = {d["name"]: d for d in deps if "github.com/gainratio/ci/" in d["source"]}
    assert set(ci_deps) == {"foundation", "python-package"}
    for dep in ci_deps.values():
        assert dep["source"].endswith(f"@{CI_MODULE_PIN}"), dep
        assert dep["pin"] == CI_MODULE_PIN, dep


MULTI_ARCH_OPA = re.compile(r"openpolicyagent/opa:\d+\.\d+\.\d+-static@sha256:[0-9a-f]{64}")


def _compose_services() -> dict[str, dict[str, object]]:
    compose = yaml.safe_load((ROOT / "deploy/compose/docker-compose.yml").read_text())
    services: dict[str, dict[str, object]] = compose["services"]
    return services


def test_local_stack_runs_natively_on_every_host_architecture() -> None:
    # A platform pin forces emulation on Apple silicon; amd64 OPA segfaults there.
    pinned = sorted(name for name, svc in _compose_services().items() if "platform" in svc)

    assert not pinned, f"services pinned to one platform: {pinned}"


def test_local_opa_uses_the_multi_arch_static_image() -> None:
    # Only OPA's "-static" tags publish linux/arm64; the plain tag is amd64-only. The digest is
    # the multi-arch index (linux/amd64 + linux/arm64), so the pin keeps both architectures.
    # Assert the property, not a copy of the digest, so a Dependabot bump cannot trip it.
    assert MULTI_ARCH_OPA.fullmatch(str(_compose_services()["opa"]["image"]))


@pytest.mark.parametrize(
    "image",
    [
        "openpolicyagent/opa:1.8.0@sha256:" + "a" * 64,
        "openpolicyagent/opa:1.8.0-static",
        "openpolicyagent/opa:latest-static@sha256:" + "a" * 64,
    ],
)
def test_opa_image_property_rejects_amd64_only_or_unpinned_tags(image: str) -> None:
    assert not MULTI_ARCH_OPA.fullmatch(image)


def test_dagger_real_opensearch_uses_the_compose_image_digest() -> None:
    image = str(_compose_services()["opensearch"]["image"])
    digest = image.rsplit("@", 1)[1]
    main = (ROOT / ".dagger/src/agentic_context_service_ci/main.py").read_text()

    assert digest.removeprefix("sha256:") in main, (
        "the Dagger OpenSearch service drifted from the Compose pin"
    )


def test_local_opa_healthcheck_execs_the_opa_binary_without_a_shell() -> None:
    healthcheck = _compose_services()["opa"]["healthcheck"]
    assert isinstance(healthcheck, dict)

    assert healthcheck["test"][:2] == ["CMD", "/opa"]


def test_local_stack_does_not_report_usage_to_the_makers_of_its_images() -> None:
    # Unless told not to, OPA contacts api.github.com at every start and Redpanda sends usage
    # reports. The README says the service sends nothing outside your machines by default.
    opa, redpanda = (_compose_services()[name]["command"] for name in ("opa", "redpanda"))
    assert isinstance(opa, list)
    assert isinstance(redpanda, list)

    assert "--disable-telemetry" in opa
    # Two items on purpose: Redpanda refuses "--set=..." written as one and does not start.
    assert redpanda[redpanda.index("--set") + 1] == "redpanda.enable_metrics_reporter=false"


def test_local_stack_images_avoid_the_retired_personal_mirror() -> None:
    images = [str(svc["image"]) for svc in _compose_services().values() if "image" in svc]

    assert images
    assert not [image for image in images if "hseshadr" in image]


def test_make_targets_ignore_a_foreign_active_virtualenv() -> None:
    # uv warns when VIRTUAL_ENV points at another project's venv; make must not inherit it.
    makefile_lines = (ROOT / "Makefile").read_text().splitlines()

    assert "unexport VIRTUAL_ENV" in makefile_lines


def _create_memory_field(*path: str) -> object:
    node: object = yaml.safe_load((ROOT / "packages/contracts/openapi.yaml").read_text())
    for key in ("paths", "/v1/memories", "post", *path):
        assert isinstance(node, dict), f"openapi createMemory has no {key!r}"
        node = node[key]
    return node


def test_openapi_create_memory_example_is_accepted_by_the_api() -> None:
    # The API rejects a past expiry, so a dated example must stay in the future.
    content = ("requestBody", "content", "application/json", "example", "expires_at")
    expires_at = datetime.fromisoformat(str(_create_memory_field(*content)))

    assert expires_at > datetime.now(UTC)


def test_openapi_documents_the_past_expiry_rejection() -> None:
    description = _create_memory_field("responses", "400", "description")

    assert "expires_at" in str(description)


def test_docs_no_longer_warn_that_a_dotenv_breaks_the_suite() -> None:
    # tests/conftest.py isolates Settings from .env; the old workaround text is now false.
    stale = ("without a `.env`", "breaks one test", "rename it while you check")
    docs = {path: (ROOT / path).read_text() for path in ("README.md", "docs/GETTING_STARTED.md")}

    found = [(path, phrase) for path, text in docs.items() for phrase in stale if phrase in text]
    assert not found, f"stale .env workaround text: {found}"


def test_docs_state_the_docker_memory_the_local_stack_needs() -> None:
    requirements = {
        "docs/ARCHITECTURE.md": (
            "You need Docker with Compose v2, at least 4 GiB of memory for Docker"
        ),
        "docs/GETTING_STARTED.md": (
            "| Docker with Compose v2 | recent, with at least 4 GiB of memory |"
        ),
    }
    for path, sentence in requirements.items():
        text = " ".join((ROOT / path).read_text().split())
        assert sentence in text, f"{path} omits the Docker memory requirement"
        assert "ACS_SKIP_MEMORY_CHECK=1" in text, f"{path} omits the preflight override"


# Each JVM image and the environment variable its entrypoint reads JVM heap flags from.
_JVM_HEAP_VARIABLES = {
    "quay.io/debezium/connect": "HEAP_OPTS",
    "opensearchproject/opensearch": "OPENSEARCH_JAVA_OPTS",
}


def test_every_jvm_service_caps_its_heap() -> None:
    # Debezium's Kafka Connect default is -Xmx2G, which OOM-killed it in a 2.8 GiB Docker VM.
    jvm_services = {
        name: (svc, variable)
        for name, svc in _compose_services().items()
        for image, variable in _JVM_HEAP_VARIABLES.items()
        if str(svc.get("image", "")).startswith(image)
    }
    uncapped = []
    for name, (svc, variable) in jvm_services.items():
        environment = svc.get("environment")
        assert isinstance(environment, dict)
        if "-Xmx" not in str(environment.get(variable, "")):
            uncapped.append(name)

    assert set(jvm_services) == {"debezium", "opensearch"}
    assert not uncapped, f"JVM services without an explicit -Xmx: {uncapped}"


def test_make_up_runs_the_docker_memory_preflight_before_compose() -> None:
    tasks = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["poe"]["tasks"]

    assert tasks["up"] == ["docker-memory-check", "compose-up"]
    assert tasks["docker-memory-check"] == "python -m scripts.check_docker_memory"
    assert tasks["compose-up"].startswith("docker compose -f deploy/compose/docker-compose.yml up")


def test_make_up_runs_the_code_that_is_checked_out() -> None:
    """Without --build, somebody who takes a new version goes on with the images of the old one."""
    tasks = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["poe"]["tasks"]

    assert "--build" in tasks["compose-up"].split()


def test_what_python_compiles_does_not_go_into_the_images() -> None:
    """Otherwise the next `make up` restarts the API and the indexer, though nothing changed."""
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    compiled = PurePosixPath("src/agentic_context_service/adapters/__pycache__")

    assert any(compiled.full_match(pattern) for pattern in ignored)
