from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "docs/scripts/combine_versions.py"


class Menu(HTMLParser):
    def __init__(self, page: Path) -> None:
        super().__init__()
        self.links: list[str] = []
        self.languages: list[str] = []
        self.label = ""
        self.current = ""
        self.options: list[str] = []
        self._capture = ""
        self.feed(page.read_text(encoding="utf-8"))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if "hreflang" in attributes:
            self.languages.append(attributes["href"] or "")
        if tag == "a" and attributes.get("class") == "md-version__link":
            self.links.append(attributes["href"] or "")
            self.options.append("")
            self._capture = "a"
        if tag == "button" and attributes.get("class") == "md-version__current":
            self.label = attributes["aria-label"] or ""
            self._capture = "button"

    def handle_data(self, data: str) -> None:
        if self._capture == "a":
            self.options[-1] += data
        elif self._capture == "button":
            self.current += data

    def handle_endtag(self, tag: str) -> None:
        if tag == self._capture:
            self._capture = ""


def build_site(root: Path, version: str, pages: list[str]) -> None:
    for path in pages:
        directory = root / path
        directory.mkdir(parents=True, exist_ok=True)
        home = Path(os.path.relpath(root, directory)).as_posix()
        (directory / "index.html").write_text(
            '<link rel="alternate" href="/openai-agents-python/ja/" hreflang="ja">'
            f'<link rel="prev" href="{home}">'
            '<header><div class="md-header__option">'
            '<a href="/openai-agents-python/" hreflang="en">English</a></div></header>'
            f'<a class="brand" href="{home}">Home</a>'
            f'<a href="{home}/?from=nav#installation">Home section</a>'
            '<a href="#local">Local section</a>'
            '<section id="installation"></section>'
            f"<main>{version}</main>",
            encoding="utf-8",
        )
    (root / "search").mkdir()
    (root / "search/search_index.json").write_text(
        json.dumps(
            {
                "docs": [
                    {"location": "", "title": version},
                    {"location": "#installation", "title": "Installation"},
                    {"location": "quickstart/#run", "title": "Quickstart"},
                    {"location": "ja/#installation", "title": "Japanese home"},
                ]
            }
        ),
        encoding="utf-8",
    )


def test_switch_versions_under_project_path(tmp_path: Path) -> None:
    site, alpha = tmp_path / "site", tmp_path / "alpha"
    shared = ["", "ja", "ja/ref/agent"]
    build_site(site, "stable content", [*shared, "only-in-v0"])
    build_site(alpha, "alpha content", [*shared, "ja/only-in-v1"])
    subprocess.run([sys.executable, str(SCRIPT), str(site), str(alpha)], check=True, timeout=30)

    prefix = "https://example.test/openai-agents-python/"
    redirect = (site / "index.html").read_text()
    assert '<meta http-equiv="refresh" content="0; url=v1/">' in redirect
    assert 'new Set(["installation"])' in redirect
    assert 'v0HomeIds.has(location.hash.slice(1)) ? "v0.html" : "v1/"' in redirect
    assert 'href="v1/"' in redirect and 'href="v0.html"' in redirect
    for source, expected in (
        ("v0.html", ["v1/", "v0.html"]),
        ("v1/", ["v1/", "v0.html"]),
        ("ja/ref/agent/", ["v1/ja/ref/agent/", "ja/ref/agent/"]),
        ("v1/ja/ref/agent/", ["v1/ja/ref/agent/", "ja/ref/agent/"]),
        ("only-in-v0/", ["v1/", "only-in-v0/"]),
        ("v1/ja/only-in-v1/", ["v1/ja/only-in-v1/", "ja/"]),
    ):
        page = site / source if source.endswith(".html") else site / source / "index.html"
        menu = Menu(page)
        label = "v1" if source.startswith("v1/") else "v0"
        assert menu.label == f"Documentation version, {label}"
        assert menu.current == label
        assert menu.options == ["v1", "v0"]
        assert [urljoin(prefix + source, link) for link in menu.links] == [
            prefix + target for target in expected
        ]
        version_root = prefix + ("v1/" if label == "v1" else "")
        english_home = version_root if label == "v1" else prefix + "v0.html"
        assert [urljoin(prefix + source, link) for link in menu.languages] == [
            version_root + "ja/",
            english_home,
        ]
        content = "alpha content" if label == "v1" else "stable content"
        html = page.read_text(encoding="utf-8")
        assert f"<main>{content}</main>" in html
        assert 'href="#local"' in html
        if label == "v0":
            home = Path(os.path.relpath(site / "v0.html", page.parent)).as_posix()
            assert f'<a class="brand" href="{home}">' in html
            assert f'<link rel="prev" href="{home}">' in html
            assert f'href="{home}?from=nav#installation"' in html
    stable_search = json.loads((site / "search/search_index.json").read_text())
    alpha_search = json.loads((site / "v1/search/search_index.json").read_text())
    assert [entry["location"] for entry in stable_search["docs"]] == [
        "v0.html",
        "v0.html#installation",
        "quickstart/#run",
        "ja/#installation",
    ]
    assert [entry["location"] for entry in alpha_search["docs"]] == [
        "",
        "#installation",
        "quickstart/#run",
        "ja/#installation",
    ]


def test_v1_install_pages_offer_the_same_verified_wheels() -> None:
    root = SCRIPT.parents[2]

    def wheels(page: str) -> list[str]:
        markdown = (root / page).read_text(encoding="utf-8")
        assert "`1.0.0a6`" in markdown
        assert "`0.173.0`" in markdown
        return re.findall(r'https://[^\s"]+\.whl[^\s"]*', markdown)

    expected = wheels("docs/v1/quickstart.md")
    assert len(expected) == len(set(expected)) == 4
    assert all("/v1.0.0-alpha.6/openai_agents-1.0.0a6-" in url for url in expected)
    assert all(re.search(r"#sha256=[a-f0-9]{64}$", url) for url in expected)
    assert wheels("README.md") == expected
    assert wheels("docs/v1/index.md") == expected


def test_v1_guide_links_stay_in_the_preview(tmp_path: Path) -> None:
    site, alpha = tmp_path / "site", tmp_path / "alpha"
    build_site(site, "stable", [""])
    build_site(alpha, "alpha", ["", "streaming", "ref/codex/events"])
    guide = alpha / "streaming/index.html"
    production = "https://openai.github.io/openai-agents-python/"
    published = production + "beta/"
    event = "v1/ref/codex/events/#openai_agents.codex.events.TextDelta"
    with guide.open("a", encoding="utf-8") as page:
        page.write(
            f'<a href="{published}{event}">TextDelta</a>'
            f'<a href="{published}v0.html">v0 guides</a>'
            f'<a href="{production}">Production docs</a>'
            '<a href="https://github.com/openai/openai-agents-python/">GitHub</a>'
        )
    subprocess.run([sys.executable, str(SCRIPT), str(site), str(alpha)], check=True, timeout=30)
    html = (site / "v1/streaming/index.html").read_text(encoding="utf-8")
    assert f'href="../../{event}"' in html
    assert 'href="../../v0.html"' in html
    assert f'href="{production}"' in html
    assert 'href="https://github.com/openai/openai-agents-python/"' in html


@pytest.mark.parametrize("problem", ["missing home", "missing header"])
def test_incomplete_version_fails_the_build(tmp_path: Path, problem: str) -> None:
    site, alpha = tmp_path / "site", tmp_path / "alpha"
    build_site(site, "stable", [""])
    build_site(alpha, "alpha", [""])
    home = alpha / "index.html"
    if problem == "missing home":
        home.unlink()
    else:
        home.write_text("<main>no header</main>", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(site), str(alpha)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert (
        "index.html at the root" if problem == "missing home" else "Material header"
    ) in result.stderr


def test_english_only_v1_has_version_menu_without_language_links(tmp_path: Path) -> None:
    site, alpha = tmp_path / "site", tmp_path / "alpha"
    build_site(site, "stable", ["", "ja/ref/agent", "ja/quickstart"])
    build_site(alpha, "alpha", ["", "ref/codex/agent", "quickstart"])
    for page in alpha.rglob("index.html"):
        page.write_text(
            '<header><label class="md-header__button md-icon" for="__search">'
            "</label></header><main>English v1</main>",
            encoding="utf-8",
        )
    subprocess.run([sys.executable, str(SCRIPT), str(site), str(alpha)], check=True, timeout=30)
    for path in ("v1/", "v1/ref/codex/agent/"):
        page = site / path / "index.html"
        menu = Menu(page)
        assert menu.label == "Documentation version, v1"
        assert not menu.languages
        html = page.read_text(encoding="utf-8")
        assert html.index('class="md-version"') < html.index('for="__search"')
    quickstart = Menu(site / "ja/quickstart/index.html")
    assert (
        urljoin("https://example.test/ja/quickstart/", quickstart.links[0])
        == "https://example.test/v1/quickstart/"
    )
    menu = Menu(site / "ja/ref/agent/index.html")
    assert (
        urljoin("https://example.test/ja/ref/agent/", menu.links[0]) == "https://example.test/v1/"
    )


def test_v0_reference_generation_uses_selected_source(tmp_path: Path) -> None:
    script = tmp_path / "docs/scripts/generate_ref_files.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT.with_name("generate_ref_files.py"), script)
    v0_src = tmp_path / "v0 checkout/src"
    package = v0_src / "agents"
    package.mkdir(parents=True)
    (package / "agent.py").write_text("class Agent: pass\n")
    subprocess.run(
        [sys.executable, str(script)],
        env={**os.environ, "V0_DOCS_SRC": str(v0_src)},
        check=True,
        timeout=30,
    )
    assert "::: agents.agent" in (tmp_path / "docs/ref/agent.md").read_text()


def test_v1_build_requires_current_checkout_source(tmp_path: Path) -> None:
    script = tmp_path / "docs/scripts/build_v1_docs.py"
    script.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT.with_name("build_v1_docs.py"), script)
    result = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=30
    )
    assert result.returncode != 0
    assert "Current checkout must contain v1 source" in result.stderr
    assert str(tmp_path / "src" / "openai_agents" / "codex" / "agent.py") in result.stderr


def test_v1_build_reads_python_source_without_importing_it(tmp_path: Path) -> None:
    # Exercise the real config in isolation, without a second checkout or a native extension.
    root = SCRIPT.parents[2]
    for name in ("mkdocs.yml", "docs/mkdocs.v1.yml", "docs/scripts/build_v1_docs.py"):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
    for name in ("docs/v1", "docs/assets", "docs/stylesheets"):
        shutil.copytree(root / name, tmp_path / name, ignore=shutil.ignore_patterns("ref"))
    # Keep the real Markdown for the modules in this small synthetic package.
    ref = Path("docs/v1/ref/codex")
    (tmp_path / ref).mkdir(parents=True)
    for name in ("index.md", "agent.md", "events.md", "testing.md"):
        shutil.copyfile(root / ref / name, tmp_path / ref / name)
    with (tmp_path / ref / "testing.md").open("a") as page:
        page.write("\nAn authored note with literal `{{ example }}` text.\n")
    (tmp_path / "docs/v1/.draft.md").write_text("Excluded by MkDocs")

    package = tmp_path / "src/openai_agents/codex"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text('raise AssertionError("must not import v1")')
    (package / "__init__.py").write_text(
        '"""Test Codex package."""\n'
        "from .agent import Agent\n"
        'class NewFeature:\n    """A package-only class."""\n'
        '__all__ = ["Agent", "NewFeature"]\n'
    )
    (package / "agent.py").write_text(
        'class Agent:\n    """Agent from this checkout."""\n'
        '    model: str\n    """The model ID."""\n'
    )
    (package / "events.py").write_text(
        "from pathlib import Path\nclass TextDelta:\n    delta: str\n    def _internal(self): ...\n"
    )
    (package / "new_feature.py").write_text("class NewFeature: pass\n")
    (package / "testing.py").write_text("class MockModel: pass\n")
    subprocess.run(
        [sys.executable, str(tmp_path / "docs/scripts/build_v1_docs.py")],
        cwd=tmp_path,
        check=True,
        timeout=60,
    )
    site = tmp_path / ".tmp/v1-site"
    agent = (site / "ref/codex/agent/index.html").read_text()
    assert "Agent from this checkout." in agent
    assert 'href="../../../quickstart/#5-run-the-tutor"' in agent
    assert 'blob/v1.0.0-alpha.6/src/openai_agents/codex/agent.py"' in agent
    assert "Download Markdown" not in agent
    # A new module may appear in search before the sidebar lists it.
    new = (site / "ref/codex/new_feature/index.html").read_text()
    assert "Alpha.6 does not include" in new
    assert 'blob/v1-alpha/src/openai_agents/codex/new_feature.py"' in new
    assert 'blob/v1.0.0-alpha.6/src/openai_agents/codex/new_feature.py"' not in new
    testing = (site / "ref/codex/testing/index.html").read_text()
    assert 'blob/v1.0.0-alpha.6/src/openai_agents/codex/testing.py"' in testing
    assert 'examples/codex/README.md#keep-a-session-with-one-owner-offline"' in testing
    assert "An authored note with literal <code>{{ example }}</code> text." in testing
    events = (site / "ref/codex/events/index.html").read_text()
    assert 'id="openai_agents.codex.events.TextDelta"' in events
    assert 'id="openai_agents.codex.events.TextDelta.delta"' in events
    assert 'id="openai_agents.codex.events.TextDelta._internal"' not in events
    assert 'id="openai_agents.codex.events.Path"' not in events
    assert 'id="events"' in events
    search = json.loads((site / "search/search_index.json").read_text())
    assert "names" in search["config"]["fields"]
    terms = re.split(
        search["config"]["separator"],
        "Call openai_agents.Agent.run(). "
        "openai_agents.codex.Agent.run openai_agents.codex.agent.Runner",
    )
    assert [term for term in terms if term] == [
        "Call",
        "Agent.run",
        "Agent.run",
        "codex.agent.Runner",
    ]
    package_page = (site / "ref/codex/index.html").read_text()
    assert 'id="openai_agents.codex.Agent.model"' in package_page
    fields = [entry for entry in search["docs"] if entry["title"] == "Agent.model"]
    assert len(fields) == 1
    assert fields[0]["location"] == "ref/codex/agent/#openai_agents.codex.agent.Agent.model"
    assert "openai_agents.codex.Agent.model" in fields[0]["names"].split()
    assert {entry["location"] for entry in search["docs"] if entry["title"] == "NewFeature"} == {
        "ref/codex/#openai_agents.codex.NewFeature",
        "ref/codex/new_feature/#openai_agents.codex.new_feature.NewFeature",
    }
    delta = next(
        entry
        for entry in search["docs"]
        if entry["location"] == "ref/codex/events/#openai_agents.codex.events.TextDelta.delta"
    )
    assert delta["title"] == "TextDelta.delta"
    assert delta["names"].split() == ["openai_agents.codex.events.TextDelta.delta", "delta"]
    assert "delta: str" in delta["text"]
    home = (site / "index.html").read_text()
    assert 'href="assets/images/favicon-platform.svg"' in home
    assert (site / "assets/images/favicon-platform.svg").is_file()
    assert not (site / ".draft.md").exists()
    assert not (site / "overrides").exists()
    assert not (site / "reference.jinja.md").exists()
    quickstart = (site / "quickstart/index.html").read_text()
    assert "<title>Quickstart (v1 alpha)" in quickstart
    for name, page, href in (
        ("index.md", home, "index.md"),
        ("quickstart.md", quickstart, "../quickstart.md"),
    ):
        assert f'href="{href}" download' in page
        assert (site / name).read_bytes() == (root / "docs/v1" / name).read_bytes()
