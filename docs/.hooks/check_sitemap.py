from xml.etree import ElementTree

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.exceptions import PluginError


def on_post_template(output: str, *, template_name: str, config: MkDocsConfig) -> None:
    """Check page and language URLs before MkDocs writes the sitemap."""
    if template_name != "sitemap.xml":
        return
    if not config.site_url:
        raise PluginError("Set site_url in mkdocs.yml to generate absolute sitemap URLs.")

    for entry in ElementTree.fromstring(output):
        urls = [entry.findtext("{*}loc")]
        urls.extend(link.get("href") for link in entry.findall("{*}link"))
        for url in urls:
            if not url or not url.startswith(config.site_url):
                raise PluginError(f"sitemap.xml contains a URL outside site_url: {url!r}")
