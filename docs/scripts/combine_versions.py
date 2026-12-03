"""Combine two independently built Material sites, defaulting to v1."""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import shutil
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

# Resolve Material's version menu links at build time so they also work without JS.
HEADER_OPTION = '<div class="md-header__option">'
SEARCH_BUTTON = '<label class="md-header__button md-icon" for="__search">'
V0_HOME = "v0.html"

ROOT_REDIRECT = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>OpenAI Agents SDK documentation</title>
  <script>
    const v0HomeIds = new Set(V0_HOME_IDS);
    const target = v0HomeIds.has(location.hash.slice(1)) ? "v0.html" : "v1/";
    location.replace(target + location.search + location.hash);
  </script>
  <meta http-equiv="refresh" content="0; url=v1/">
</head>
<body>
  <p>Open the <a href="v1/">v1 documentation</a> or the <a href="v0.html">v0 documentation</a>.</p>
</body>
</html>
"""


def page_link(
    source: Path, target: Path, pages: set[Path], relative: Path, *, home: Path | None = None
) -> str:
    # When the other version has no translation, prefer the same page in English.
    if (
        relative.parts
        and relative.parts[0] in {"ja", "ko", "zh"}
        and Path(relative.parts[0]) not in pages
    ):
        relative = relative.relative_to(relative.parts[0])
    # Fall back to the closest section (including the language home) shared by both versions.
    while relative not in pages:
        relative = relative.parent
    destination = home if relative == Path(".") and home is not None else target / relative
    link = quote(Path(os.path.relpath(destination, source)).as_posix())
    return link if home is not None and destination == home else link + "/"


def redirect_v0_home_links(html: str, relative: Path, directory: Path, site: Path) -> str:
    """Keep links to the former v0 root on the v0 home, including queries and fragments."""

    def replace(match: re.Match[str]) -> str:
        href = match.group(1)
        url = urlsplit(href)
        if url.scheme or url.netloc or not url.path:
            return match.group(0)
        path = unquote(url.path)
        if path.startswith("/"):
            is_home = path.rstrip("/") in {
                "/openai-agents-python",
                "/openai-agents-python/index.html",
            }
        else:
            resolved = posixpath.normpath(posixpath.join(relative.as_posix(), path))
            is_home = resolved in {".", "index.html"}
        if not is_home:
            return match.group(0)
        target = quote(Path(os.path.relpath(site / V0_HOME, directory)).as_posix())
        return 'href="' + urlunsplit(("", "", target, url.query, url.fragment)) + '"'

    return re.sub(r'href="([^"]*)"', replace, html)


def redirect_v0_home_search(search_index: Path) -> None:
    data = json.loads(search_index.read_text(encoding="utf-8"))
    for entry in data["docs"]:
        location = entry.get("location", "")
        if not location or location.startswith("#"):
            entry["location"] = V0_HOME + location
    search_index.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )


def combine(site: Path, v1_site: Path) -> None:
    v1 = site / "v1"
    # Inventory each tree before nesting v1, so it can never match a v0 page.
    v0_pages = {p.parent.relative_to(site) for p in site.rglob("index.html")}
    v1_pages = {p.parent.relative_to(v1_site) for p in v1_site.rglob("index.html")}
    if Path(".") not in v0_pages or Path(".") not in v1_pages:
        raise ValueError("Both documentation builds need an index.html at the root")
    shutil.copytree(v1_site, v1)
    for root, pages, label in ((site, v0_pages, "v0"), (v1, v1_pages, "v1")):
        for relative in pages:
            directory = root / relative
            page = directory / "index.html"
            html = page.read_text(encoding="utf-8")
            insertion = HEADER_OPTION if HEADER_OPTION in html else SEARCH_BUTTON
            if insertion not in html:
                raise ValueError(f"Cannot find the Material header in {page}")
            # The i18n plugin leaves configured absolute language links on home pages.
            base = Path(os.path.relpath(root, directory)).as_posix()
            html = re.sub(
                r'href="/openai-agents-python/([^"]*)" hreflang=',
                rf'href="{base}/\1" hreflang=',
                html,
            )
            if label == "v0":
                html = redirect_v0_home_links(html, relative, directory, site)
            else:
                # The guides link to published pages so their Markdown also works on GitHub.
                # Keep those links inside the current build when previewing a pull request.
                site_root = Path(os.path.relpath(site, directory)).as_posix()
                html = html.replace(
                    '<a href="https://openai.github.io/openai-agents-python/',
                    f'<a href="{site_root}/',
                )
            v1_link = page_link(directory, v1, v1_pages, relative)
            v0_link = page_link(directory, site, v0_pages, relative, home=site / V0_HOME)
            menu = f"""<div class="md-version" style="position: relative">
  <button type="button" class="md-version__current"
          style="height: 100%; top: 0; margin-inline: .6rem .4rem"
          aria-label="Documentation version, {label}">{label}</button>
  <ul class="md-version__list" style="top: 100%; inset-inline-start: 0; margin: 0">
    <li class="md-version__item"><a class="md-version__link" href="{v1_link}">v1</a></li>
    <li class="md-version__item"><a class="md-version__link" href="{v0_link}">v0</a></li>
  </ul>
</div>
"""
            page.write_text(html.replace(insertion, menu + insertion, 1), encoding="utf-8")
    home = site / "index.html"
    v0_home_ids = sorted(set(re.findall(r'\bid="([^"]+)"', home.read_text(encoding="utf-8"))))
    home.replace(site / V0_HOME)
    encoded_ids = json.dumps(v0_home_ids).replace("<", "\\u003c")
    redirect = ROOT_REDIRECT.replace("V0_HOME_IDS", encoded_ids)
    home.write_text(redirect, encoding="utf-8")
    redirect_v0_home_search(site / "search/search_index.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("site", type=Path)
    parser.add_argument("v1_site", type=Path)
    args = parser.parse_args()
    combine(args.site, args.v1_site)
