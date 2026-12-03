from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.pages import Page


def on_page_context(
    context: dict[str, object], *, page: Page, config: MkDocsConfig, **_: object
) -> None:
    """Offer original Markdown for published guides. Skip the generated API pages."""
    name = page.file.src_uri
    if "/" not in name and name.endswith(".md") and page.file.inclusion.is_included():
        (Path(config.site_dir) / name).write_bytes(page.file.content_bytes)
        context["guide_source"] = name
