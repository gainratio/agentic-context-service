"""Keep the README honest and plain: plain string checks, no markdown parser."""

from __future__ import annotations

import re
import runpy
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
README = (ROOT / "README.md").read_text(encoding="utf-8")
GETTING_STARTED = (ROOT / "docs/GETTING_STARTED.md").read_text(encoding="utf-8")
EXAMPLE = ROOT / "examples/quickstart/governed_retrieval.py"
ARCHITECTURE_MAP = "docs/architecture/index.html"
ARCHITECTURE_SOURCE = "docs/architecture/governed-context-flow.dataflow.json"
MAX_TAGLINE = 120
MAX_BADGES = 3
MAX_PROSE_WORDS = 600
SECTIONS = ("## Try it", "## When to use it", "## What it does not do", "## Learn more")
TECHNICAL_DOCS = ("docs/ARCHITECTURE.md", "docs/GETTING_STARTED.md")
LEARN_MORE_LINKS = (
    "docs/ARCHITECTURE.md",
    "docs/GETTING_STARTED.md",
    "docs/architecture/README.md",
    ARCHITECTURE_MAP,
    "docs/specification.md",
    "docs/operations.md",
    "docs/backup-recovery.md",
    "docs/threat-model/README.md",
    "docs/adr/",
    "packages/contracts/openapi.yaml",
    "examples/",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "CHANGELOG.md",
    "ROADMAP.md",
    "LICENSE",
)
# Internal vocabulary, hype, and the retired first-screen template. Matched as whole words,
# case-insensitive, so the reader never meets words that mean something only to us.
BANNED = (
    "northstar",
    "seam",
    "lego",
    "trust envelope",
    "receipt",
    "fail-closed",
    "fail closed",
    "gate",
    "fleet",
    "portfolio",
    "production-ready",
    "robust",
    "blazing",
    "enterprise-grade",
    "seamless",
    "at a glance",
    "try it in 60 seconds",
    "below the fold",
)


def _tagline() -> str:
    lines = [line for line in README.splitlines()[1:] if line.strip()]
    return lines[0]


def _intro() -> str:
    return README.split("## Try it", 1)[0]


def _section(heading: str) -> str:
    body = README.split(f"{heading}\n", 1)[1]
    return body.split("\n## ", 1)[0]


def _prose_words() -> int:
    return len(re.sub(r"^```.*?^```$", "", README, flags=re.DOTALL | re.MULTILINE).split())


def test_title_and_first_line_match_the_package_description() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert README.splitlines()[0] == "# Agentic Context Service"
    assert len(_tagline()) <= MAX_TAGLINE
    assert _tagline() == project["description"]


def test_readme_is_short_enough_to_read_in_one_go() -> None:
    words = _prose_words()
    assert words <= MAX_PROSE_WORDS, f"{words} words of prose: move detail into docs/"


def test_intro_is_short_and_has_few_badges() -> None:
    assert _intro().count("[![") <= MAX_BADGES
    assert "license-MIT" in _intro()


def test_readme_has_only_the_standard_sections_in_order() -> None:
    assert tuple(re.findall(r"^## .+$", README, flags=re.MULTILINE)) == SECTIONS


def test_no_internal_jargon_or_hype() -> None:
    lowered = README.lower()
    found = [word for word in BANNED if re.search(rf"\b{re.escape(word)}\b", lowered)]
    assert not found, f"README uses banned wording: {found}"


def test_terminal_quickstart_output_is_the_real_output(capsys: pytest.CaptureFixture[str]) -> None:
    runpy.run_path(str(EXAMPLE), run_name="__main__")
    actual = capsys.readouterr().out
    documented = re.findall(r"```text\n(.*?)```", GETTING_STARTED, flags=re.DOTALL)
    assert actual in documented, "the documented output must equal a real run"
    assert "uv run python examples/quickstart/governed_retrieval.py" in GETTING_STARTED


def test_demo_screenshot_sits_in_the_intro_and_exists() -> None:
    assert "](docs/assets/live-demo.gif)" in _intro()
    assert (ROOT / "docs/assets/live-demo.gif").is_file()


def test_try_it_starts_the_browser_demo_and_names_its_mode() -> None:
    try_it = _section("## Try it")
    assert "make demo" in try_it
    assert "offline demo" in try_it
    assert "http://127.0.0.1:8090/demo/" in try_it


def test_status_is_honest_about_the_tagged_release() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    limits = _section("## What it does not do")
    assert version.startswith("0.")
    assert "Beta" in limits
    assert "not published to PyPI" in limits
    assert f"Version {version} is the current tagged release" in limits
    assert "no tagged release" not in limits
    assert "v0.1.0" in limits
    assert "stale" in limits


def test_developer_guide_says_what_the_local_checks_leave_out() -> None:
    assert "make verify" in GETTING_STARTED
    assert "make verify-ci" in GETTING_STARTED
    assert "same checks as CI" not in GETTING_STARTED


def test_learn_more_links_every_technical_doc() -> None:
    more = _section("## Learn more")
    missing = [doc for doc in LEARN_MORE_LINKS if f"]({doc})" not in more]
    assert not missing, f"Learn more is missing links: {missing}"


def test_architecture_map_is_linked_and_its_source_exists() -> None:
    assert f"]({ARCHITECTURE_MAP})" in README
    assert (ROOT / ARCHITECTURE_MAP).is_file()
    assert (ROOT / ARCHITECTURE_SOURCE).is_file()


@pytest.mark.parametrize(
    "path",
    ["src/agentic_context_service/domain/models.py", "policies/", "connectors/", "deploy/compose/"],
)
def test_developer_guide_maps_real_paths(path: str) -> None:
    assert f"`{path}`" in GETTING_STARTED
    assert (ROOT / path).exists()


def test_readme_ends_with_the_mit_license() -> None:
    assert README.rstrip().endswith("MIT licensed. See [LICENSE](LICENSE).")


@pytest.mark.parametrize("doc", ["README.md", *TECHNICAL_DOCS])
def test_every_relative_link_resolves(doc: str) -> None:
    path = ROOT / doc
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    assert text, f"{doc} must exist"
    targets = re.findall(r"\]\(([^)\s]+)\)", text)
    relative = [
        target.split("#", 1)[0]
        for target in targets
        if not target.startswith(("http://", "https://", "mailto:", "#"))
    ]
    missing = sorted({t for t in relative if t and not (path.parent / t).exists()})
    assert not missing, f"{doc} links to missing paths: {missing}"
