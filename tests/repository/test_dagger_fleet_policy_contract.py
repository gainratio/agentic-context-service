from __future__ import annotations

import ast
import json
import re
import subprocess
from pathlib import Path
from typing import cast

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / ".dagger/src/agentic_context_service_ci/main.py"
WORKFLOWS = ROOT / ".github/workflows"
# Owners stay allowlisted; the SHA values do not. Dependabot moves the SHAs, and the
# property that matters is that every ref is an immutable 40-hex commit with a `# vX` comment.
CHECKOUT = "actions/checkout"
DAGGER_ACTION = "dagger/dagger-for-github"
PINNED_USES = re.compile(r"^\s*- uses: (?P<action>[\w.-]+/[\w.-]+)@(?P<ref>\S+)(?P<comment>.*)$")
SHA_REF = re.compile(r"^[0-9a-f]{40}$")
VERSION_COMMENT = re.compile(r"^ # v\d+(\.\d+)*$")
EXPECTED_INGRESS = {
    "dagger.yml": "ci",
    "dagger-security.yml": "security",
    "full-stack.yml": "full-stack",
    "security-evidence.yml": "security-evidence",
    "ui.yml": "ui",
}


def _tree(source: str | None = None) -> ast.Module:
    return ast.parse(MODULE.read_text() if source is None else source)


def _adapter(source: str | None = None) -> ast.ClassDef:
    classes = [
        node
        for node in _tree(source).body
        if isinstance(node, ast.ClassDef) and node.name == "AgenticContextService"
    ]
    assert len(classes) == 1
    return classes[0]


def _decorator_name(node: ast.expr) -> str:
    value = node.func if isinstance(node, ast.Call) else node
    return value.id if isinstance(value, ast.Name) else getattr(value, "attr", "")


def _annotation(node: ast.arg) -> str:
    assert node.annotation is not None
    return ast.unparse(node.annotation)


def _public_methods(source: str | None = None) -> tuple[ast.AsyncFunctionDef, ...]:
    return tuple(
        member
        for member in _adapter(source).body
        if isinstance(member, ast.AsyncFunctionDef)
        and "function" in {_decorator_name(item) for item in member.decorator_list}
    )


def _assert_module_owned_source(source: str) -> None:
    adapter = _adapter(source)
    fields = [ast.unparse(node) for node in adapter.body if isinstance(node, ast.AnnAssign)]
    assert fields == ["source: dagger.Directory = field()"]
    constructors = [
        node for node in adapter.body if isinstance(node, ast.FunctionDef) and node.name == "create"
    ]
    assert len(constructors) == 1
    constructor = constructors[0]
    assert "classmethod" in {_decorator_name(item) for item in constructor.decorator_list}
    assert [(item.arg, _annotation(item)) for item in constructor.args.args[1:]] == [
        ("workspace", "dagger.Workspace")
    ]
    assert "workspace.directory('/', exclude=SOURCE_IGNORE_PATTERNS)" in ast.unparse(constructor)


def _assert_closed_public_schema(source: str) -> None:
    methods = _public_methods(source)
    assert tuple(method.name for method in methods) == (
        "ci",
        "security",
        "security_evidence",
        "ui",
        "full_stack",
    )
    for method in methods:
        arguments = (*method.args.posonlyargs, *method.args.args, *method.args.kwonlyargs)
        public = tuple(item for item in arguments if item.arg != "self")
        assert [(item.arg, _annotation(item)) for item in public] == [
            ("commit_sha", "str"),
            ("repository", "str"),
        ]
        assert not method.args.vararg
        assert not method.args.kwarg
        assert not method.args.defaults, "every gate input is required; no stale default owner"
        assert method.returns is not None
        assert ast.unparse(method.returns) == "str"
        body = ast.unparse(method)
        assert "_exact_source(self.source, commit_sha, repository)" in body


def _workflow_steps(name: str, source: str | None = None) -> list[dict[str, object]]:
    text = (WORKFLOWS / name).read_text() if source is None else source
    document = cast(dict[str, object], yaml.safe_load(text))
    jobs = cast(dict[str, object], document["jobs"])
    assert len(jobs) == 1
    job = cast(dict[str, object], next(iter(jobs.values())))
    return cast(list[dict[str, object]], job["steps"])


def _engine_version() -> str:
    document = cast(dict[str, str], json.loads((ROOT / "dagger.json").read_text()))
    return document["engineVersion"].removeprefix("v")


def _assert_immutable_action_pins(source: str) -> None:
    lines = [match for line in source.splitlines() if (match := PINNED_USES.match(line))]
    assert lines, "workflow has no `uses:` steps"
    for match in lines:
        assert SHA_REF.match(match["ref"]), f"{match['action']} is not pinned to a commit SHA"
        assert VERSION_COMMENT.match(match["comment"]), f"{match['action']} lacks a # vX comment"


def _function_body(name: str) -> str:
    functions = [
        node
        for node in _tree().body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name
    ]
    assert len(functions) == 1
    return ast.unparse(functions[0])


def _assert_thin_workflow(name: str, source: str | None = None) -> None:
    text = (WORKFLOWS / name).read_text() if source is None else source
    _assert_immutable_action_pins(text)
    steps = _workflow_steps(name, text)
    assert len(steps) == 2, "workflow must remain checkout followed by one Dagger call"
    checkout, dagger = steps
    assert str(checkout["uses"]).startswith(f"{CHECKOUT}@")
    assert checkout["with"] == {
        "fetch-depth": 0,
        "ref": "${{ github.sha }}",
        "persist-credentials": False,
    }
    assert str(dagger["uses"]).startswith(f"{DAGGER_ACTION}@")
    assert "run" not in checkout and "run" not in dagger
    assert dagger.get("with") == {
        "version": _engine_version(),
        "verb": "call",
        "args": (
            f"{EXPECTED_INGRESS[name]} --commit-sha=${{{{ github.sha }}}}"
            " --repository=${{ github.repository }}"
        ),
    }


def test_module_owns_the_filtered_engine_workspace_source() -> None:
    _assert_module_owned_source(MODULE.read_text())


def test_public_dagger_api_is_closed_and_typed() -> None:
    _assert_closed_public_schema(MODULE.read_text())


def test_security_evidence_keeps_the_static_scan_and_cyclonedx_sbom() -> None:
    body = _function_body("_security_evidence")
    for marker in ("_project(source)", "bandit", "pip-audit", "cyclonedx-json", "SBOM_PATH"):
        assert marker in body


def test_real_opensearch_gate_runs_the_shipped_integration_proofs() -> None:
    body = _function_body("_real_opensearch")
    for marker in (
        "_project(source)",
        "with_service_binding('opensearch', _opensearch_service())",
        "ACS_TEST_OPENSEARCH_URL",
        "REAL_OPENSEARCH_TESTS",
        "'-m', 'integration'",
    ):
        assert marker in body
    service = _function_body("_opensearch_service")
    for marker in (
        "OPENSEARCH_IMAGE",
        "DISABLE_SECURITY_PLUGIN",
        "with_exposed_port(9200)",
        "as_service()",
    ):
        assert marker in service
    ci_method = next(method for method in _public_methods() if method.name == "ci")
    assert "_real_opensearch(verified).sync()" in ast.unparse(ci_method)


def test_stack_benchmark_gate_uses_real_opa_and_opensearch_services() -> None:
    body = _function_body("_stack_benchmark")
    for marker in (
        "_project(source)",
        "with_service_binding('opa', _opa_service(source))",
        "with_service_binding('opensearch', _opensearch_service())",
        "ACS_TEST_OPA_URL",
        "ACS_TEST_OPENSEARCH_URL",
        "scripts.benchmark_stack",
        "'--embedder', 'deterministic'",
    ):
        assert marker in body
    ci_method = next(method for method in _public_methods() if method.name == "ci")
    assert "_stack_benchmark(verified).sync()" in ast.unparse(ci_method)


def test_ui_keeps_the_real_locked_chromium_showcase_path() -> None:
    body = _function_body("_showcase")
    for marker in (
        "NODE_IMAGE",
        "_project(source)",
        "NODE_LOCK_INPUTS",
        "with_env_variable('CI', '1')",
        "npm', 'ci",
        "install:browser",
        "--with-deps",
        "test:ui",
    ):
        assert marker in body


def test_full_stack_runs_the_documented_commands_on_a_docker_of_its_own() -> None:
    body = _function_body("_full_stack")
    for marker in (
        "DOCKER_IMAGE",
        "_project(source)",
        "with_mounted_cache('/var/lib/docker'",
        "FULL_STACK",
        "insecure_root_capabilities=True",
    ):
        assert marker in body
    commands = re.findall(r"^uv run poe ([\w-]+)$", MODULE.read_text(), flags=re.MULTILINE)
    assert commands == ["up", "seed", "stack-demo"]


@pytest.mark.parametrize(("bad_answers", "calls"), [(0, 1), (2, 3), (9, 3)])
def test_full_stack_fetches_the_images_again_after_a_bad_answer(
    bad_answers: int, calls: int, tmp_path: Path
) -> None:
    fetch = re.search(r"^for .*?^done$", MODULE.read_text(), flags=re.MULTILINE | re.DOTALL)
    assert fetch
    docker = f'docker() {{ echo "$*" >> calls; [ "$(wc -l < calls)" -gt {bad_answers} ]; }}'
    script = f"{docker}\nsleep() {{ :; }}\n{fetch[0]}"

    subprocess.run(["/bin/sh", "-ec", script], cwd=tmp_path, check=True)

    pull = "compose -f deploy/compose/docker-compose.yml pull --quiet --ignore-buildable"
    assert (tmp_path / "calls").read_text().splitlines() == [pull] * calls


def test_every_path_that_starts_the_full_stack_check_exists() -> None:
    workflow = (WORKFLOWS / "full-stack.yml").read_text()
    paths = re.findall(r"^ {6}- (\S+)$", workflow, flags=re.MULTILINE)
    assert "src/agentic_context_service/indexer.py" in paths
    assert not [path for path in paths if not any(ROOT.glob(path))]


@pytest.mark.parametrize("name", tuple(EXPECTED_INGRESS))
def test_workflow_is_only_checkout_then_typed_dagger(name: str) -> None:
    _assert_thin_workflow(name)


def test_contract_rejects_the_legacy_caller_supplied_directory() -> None:
    source = MODULE.read_text().replace(
        "async def ci(\n        self,\n",
        "async def ci(\n        self,\n        source: dagger.Directory,\n",
        1,
    )
    assert source != MODULE.read_text()
    with pytest.raises(AssertionError):
        _assert_closed_public_schema(source)


def test_contract_rejects_the_legacy_raw_shell_ingress() -> None:
    workflow = (
        (WORKFLOWS / "dagger.yml")
        .read_text()
        .replace(
            "      - uses: dagger/dagger-for-github@",
            "      - run: uv run poe verify\n      - uses: dagger/dagger-for-github@",
            1,
        )
    )
    assert workflow != (WORKFLOWS / "dagger.yml").read_text()
    with pytest.raises(AssertionError, match="checkout followed by one Dagger call"):
        _assert_thin_workflow("dagger.yml", workflow)


def test_guard_and_clone_use_the_resolved_run_identity() -> None:
    body = _function_body("_exact_source")
    assert "resolve_repository(repository)" in body
    assert "_guard(source, commit_sha, verified)" in body
    assert "dag.git(clone_url(verified))" in body
    assert "repository=repository" in _function_body("_guard")
    assert "REPOSITORY_URL" not in MODULE.read_text()


def test_contract_rejects_a_workflow_that_drops_the_run_identity() -> None:
    workflow = (
        (WORKFLOWS / "dagger.yml")
        .read_text()
        .replace(" --repository=${{ github.repository }}", "", 1)
    )
    assert workflow != (WORKFLOWS / "dagger.yml").read_text()
    with pytest.raises(AssertionError):
        _assert_thin_workflow("dagger.yml", workflow)


def test_contract_rejects_a_non_dagger_workflow() -> None:
    workflow = (WORKFLOWS / "ui.yml").read_text().replace(f"{DAGGER_ACTION}@", f"{CHECKOUT}@", 1)
    assert workflow != (WORKFLOWS / "ui.yml").read_text()
    with pytest.raises(AssertionError):
        _assert_thin_workflow("ui.yml", workflow)


def _repoint(replacement: str) -> str:
    original = (WORKFLOWS / "dagger.yml").read_text()
    workflow = re.sub(rf"{CHECKOUT}@[0-9a-f]{{40}} # v[\d.]+", replacement, original, count=1)
    assert workflow != original
    return workflow


@pytest.mark.parametrize(
    ("replacement", "reason"),
    [
        (f"{CHECKOUT}@v7", "not pinned to a commit SHA"),
        (f"{CHECKOUT}@main # v7.0.1", "not pinned to a commit SHA"),
        (f"{CHECKOUT}@{'a' * 40}", "lacks a # vX comment"),
    ],
)
def test_contract_rejects_a_mutable_or_unlabelled_action_ref(replacement: str, reason: str) -> None:
    with pytest.raises(AssertionError, match=reason):
        _assert_thin_workflow("dagger.yml", _repoint(replacement))


def test_contract_accepts_a_dependabot_sha_bump() -> None:
    _assert_thin_workflow("dagger.yml", _repoint(f"{CHECKOUT}@{'d' * 40} # v7.2.0"))


def test_contract_rejects_a_dagger_cli_that_drifts_from_the_engine() -> None:
    original = (WORKFLOWS / "dagger.yml").read_text()
    workflow = original.replace(f'version: "{_engine_version()}"', 'version: "0.0.1"', 1)
    assert workflow != original
    with pytest.raises(AssertionError):
        _assert_thin_workflow("dagger.yml", workflow)
