from pathlib import Path, PurePosixPath

from jinja2 import StrictUndefined, Template
from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.pages import Page

REFERENCE = Template(
    Path(__file__).with_name("reference.jinja.md").read_text(encoding="utf-8"),
    undefined=StrictUndefined,
)


def on_page_markdown(markdown: str, *, page: Page, config: MkDocsConfig, **_: object) -> str:
    """Add the shared source notice while leaving the page's Markdown literal."""
    path = PurePosixPath(page.file.src_uri)
    if not path.is_relative_to("ref/codex"):
        return markdown
    name = path.relative_to("ref").with_suffix("")
    package = name.name == "index"
    module = name.parent if package else name
    source = name.with_name("__init__") if package else name
    return REFERENCE.render(
        module=".".join(("openai_agents", *module.parts)),
        source=f"src/openai_agents/{source}.py",
        anchor=module.name.replace("_", "-"),
        tag=config.extra["release_tag"],
        released=page.meta.get("released") is True,
        body=markdown,
    )
