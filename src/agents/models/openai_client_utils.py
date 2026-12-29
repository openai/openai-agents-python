from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from openai import AsyncOpenAI

from ..model_settings import _GeneratedPromptCacheKey

_GLOBAL_HOST = "api.openai.com"
# Only trust hosts listed at https://developers.openai.com/api/docs/guides/data-residency.
_REGIONAL_HOSTS = frozenset(
    f"{region}.api.openai.com"
    for region in ("ae", "au", "ca", "eu", "gb", "in", "jp", "kr", "sg", "us")
)


def _hostname_for_scheme(base_url: object, scheme: str) -> str | None:
    if base_url is None:
        return None
    parsed = urlsplit(str(base_url))
    return parsed.hostname if parsed.scheme == scheme else None


def is_official_openai_base_url(base_url: object, *, websocket: bool = False) -> bool:
    host = _hostname_for_scheme(base_url, "wss" if websocket else "https")
    return host == _GLOBAL_HOST or host in _REGIONAL_HOSTS


def is_official_openai_client(client: AsyncOpenAI) -> bool:
    return is_official_openai_base_url(getattr(client, "base_url", None))


def is_global_openai_client(client: AsyncOpenAI) -> bool:
    return _hostname_for_scheme(getattr(client, "base_url", None), "https") == _GLOBAL_HOST


def finalize_prompt_cache_key(request: dict[str, Any], *, official: bool) -> None:
    """Recheck generated keys after retries or credential refresh can change the target."""
    key = request.get("prompt_cache_key")
    if isinstance(key, _GeneratedPromptCacheKey):
        if official:
            request["prompt_cache_key"] = str(key)
        else:
            del request["prompt_cache_key"]
