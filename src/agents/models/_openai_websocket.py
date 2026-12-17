from __future__ import annotations

import logging
import sys
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from typing import Any, TypeVar

import httpx2
from openai import AsyncOpenAI, NotGiven, Omit

from .._httpx_compat import is_legacy_httpx_instance
from ..exceptions import UserError

_T = TypeVar("_T")


def _redact_owned_url_parser_error(error: BaseException) -> None:
    """Keep parser exception types and safe reasons without rejected component data."""
    if isinstance(error, UnicodeDecodeError):
        error.object = b"<redacted endpoint>"
        error.args = (error.encoding, error.object, error.start, error.end, error.reason)
    elif isinstance(error, UnicodeEncodeError):
        error.object = "<redacted endpoint>"
        error.args = (error.encoding, error.object, error.start, error.end, error.reason)
    elif type(error) is httpx2.InvalidURL:
        # These parsers put the rejected host or port after the reason's colon.
        error.args = (str(error).split(":", 1)[0],)
    elif type(error).__module__ == "idna.core":
        error.args = ("Invalid IDNA hostname",)
    elif type(error).__module__ == "ipaddress":
        error.args = ("Invalid IP address",)
    elif type(error) is ValueError:
        message = str(error)
        if message.startswith("netloc ") and message.endswith(
            " contains invalid characters under NFKC normalization"
        ):
            error.args = ("URL netloc contains invalid characters under NFKC normalization",)
        elif message not in ("Invalid IPv6 URL", "Invalid IPvFuture URL"):
            error.args = ("Invalid URL component",)


class _OpenAIWebSocketLoggerAdapter(logging.LoggerAdapter):  # type: ignore[type-arg]
    """Prevent the WebSocket dependency from logging sensitive connection data."""

    def isEnabledFor(self, level: int) -> bool:
        if level <= logging.DEBUG:
            return False
        return super().isEnabledFor(level)


_OPENAI_WEBSOCKET_LOGGER = _OpenAIWebSocketLoggerAdapter(
    logging.getLogger("websockets.client"),
    {},
)


def get_openai_websocket_logger() -> logging.LoggerAdapter[logging.Logger]:
    """Return the logger used for OpenAI WebSocket connections."""
    return _OPENAI_WEBSOCKET_LOGGER


def _filter_openai_websocket_handshake_tracebacks(
    error: BaseException,
    *,
    redact_url_errors: bool = False,
    additional_owned_modules: tuple[str, ...] = (),
) -> None:
    """Remove owned handshake prefixes while preserving application tracebacks.

    Stop at the first application frame. Its remaining traceback and existing
    cause/context belong to that application and must remain intact.
    Callers can also redact entirely owned endpoint and header exception data.
    """
    owned_modules = {
        __name__,
        "agents.models.openai_responses",
        "agents.realtime.openai_realtime",
        "agents.voice.models.openai_stt",
        "agents.voice.models.openai_tts",
        "openai.resources.realtime.realtime",
        "openai.lib._websocket",
        "openai.lib.azure",
        "contextlib",
        "socket",
        "ssl",
    }
    parser_modules = {
        "openai._httpx2",
        "httpx2._urls",
        "httpx2._urlparse",
        "websockets.uri",
        "urllib.parse",
        "idna.core",
        "ipaddress",
    }
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        remaining = current.__traceback__
        from_url_parser = False
        while remaining is not None:
            # websockets builds handshake headers via the stdlib mapping mixin.
            # Its globals belong to _collections_abc even when __name__ is collections.abc.
            if remaining.tb_frame.f_code is getattr(MutableMapping.update, "__code__", None):
                remaining = remaining.tb_next
                continue
            namespace = remaining.tb_frame.f_globals
            name = namespace.get("__name__")
            if type(name) is not str or not (
                name in owned_modules
                or name in additional_owned_modules
                or (redact_url_errors and name in parser_modules)
                or name == "websockets"
                or name.startswith("websockets.")
                or name == "asyncio"
                or name.startswith("asyncio.")
            ):
                break
            module = sys.modules.get(name)
            if module is None or vars(module) is not namespace:
                break
            from_url_parser = from_url_parser or name in parser_modules
            remaining = remaining.tb_next
        BaseException.with_traceback(current, remaining)
        if remaining is None:
            if redact_url_errors and (from_url_parser or isinstance(current, UnicodeError)):
                _redact_owned_url_parser_error(current)
            if redact_url_errors and type(current).__module__ == "websockets.exceptions":
                from websockets.exceptions import InvalidHeaderValue, InvalidProxy, InvalidURI

                if type(current) is InvalidURI:
                    current.uri = "<redacted endpoint>"
                    current.args = (current.uri, current.msg)
                elif type(current) is InvalidProxy:
                    current.proxy = "<redacted proxy>"
                    current.args = (current.proxy, current.msg)
                elif type(current) is InvalidHeaderValue:
                    # str(error) is used in speech traces. Never echo a rejected credential.
                    current.value = "<redacted header>"
                    current.args = (current.name, current.value)
            if current.__cause__ is not None:
                pending.append(current.__cause__)
            if current.__context__ is not None:
                pending.append(current.__context__)


async def await_openai_websocket_handshake(
    factory: Callable[[], Awaitable[_T]], *, redact_url_errors: bool = False
) -> _T:
    """Run connection setup without retaining owned handshake traceback locals."""
    try:
        return await factory()
    except BaseException as error:
        _filter_openai_websocket_handshake_tracebacks(error, redact_url_errors=redact_url_errors)
        # Explicitly use the filtered traceback on Python 3.10 as well as 3.11+.
        raise BaseException.with_traceback(error, error.__traceback__)  # noqa: B904
    finally:
        del factory


class OpenAIWebSocketHandshakeContext:
    """Keep the existing context-manager lifecycle after an owned handshake."""

    def __init__(self, factory: Callable[[], Any], *, redact_url_errors: bool = False):
        self._redact_url_errors = redact_url_errors
        self._factory: Callable[[], Any] | None = factory
        self._manager: Any = None

    async def _enter(self) -> Any:
        assert self._factory is not None
        self._manager = self._factory()
        return await self._manager.__aenter__()

    async def __aenter__(self) -> Any:
        try:
            return await await_openai_websocket_handshake(
                self._enter, redact_url_errors=self._redact_url_errors
            )
        except BaseException:
            self._manager = None
            raise
        finally:
            self._factory = None

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> Any:
        return await self._manager.__aexit__(exc_type, exc, traceback)


def _is_openai_omitted_value(value: Any) -> bool:
    return isinstance(value, Omit | NotGiven)


async def refresh_openai_client_api_key_if_supported(client: Any) -> None:
    """Refresh dynamic OpenAI client credentials before materializing handshake headers."""
    refresh_api_key = getattr(client, "_refresh_api_key", None)
    if callable(refresh_api_key):
        await refresh_api_key()


def _remove_header(headers: dict[str, str], key: object) -> None:
    header_key = str(key)
    for existing_key in list(headers):
        if existing_key.lower() == header_key.lower():
            del headers[existing_key]


def _set_header(headers: dict[str, str], key: object, value: object) -> None:
    header_key = str(key)
    _remove_header(headers, header_key)
    headers[header_key] = str(value)


def merge_openai_client_websocket_headers(
    client: AsyncOpenAI,
    *,
    extra_headers: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Materialize OpenAI client auth/default headers for a WebSocket handshake."""
    headers: dict[str, str] = {}
    for source in (
        getattr(client, "auth_headers", {}),
        getattr(client, "default_headers", {}),
    ):
        for key, value in source.items():
            if isinstance(value, NotGiven):
                continue
            if isinstance(value, Omit):
                _remove_header(headers, key)
                continue
            _set_header(headers, key, value)

    for key, value in (extra_headers or {}).items():
        if isinstance(value, NotGiven):
            continue
        _remove_header(headers, key)
        if isinstance(value, Omit):
            continue
        headers[str(key)] = str(value)

    return headers


def _merge_query_values(params: dict[str, Any], values: Mapping[str, Any]) -> None:
    for key, value in values.items():
        query_key = str(key)
        if isinstance(value, Omit):
            params.pop(query_key, None)
            continue
        if isinstance(value, NotGiven):
            continue
        params[query_key] = value


def prepare_openai_client_websocket_base_url(
    client: AsyncOpenAI,
    *,
    extra_query: Any = None,
    context: str,
) -> httpx2.URL:
    """Build the client-derived WebSocket base URL and normalized query parameters.

    Endpoint suffixes and transport-specific fixed query parameters are intentionally left to
    each caller.
    """
    websocket_base_url = getattr(client, "websocket_base_url", None)
    if websocket_base_url is not None:
        if is_legacy_httpx_instance(websocket_base_url, "URL"):
            websocket_base_url = str(websocket_base_url)
        base_url = httpx2.URL(websocket_base_url)
    else:
        client_base_url = client.base_url
        if is_legacy_httpx_instance(client_base_url, "URL"):
            base_url = httpx2.URL(str(client_base_url))
        else:
            base_url = httpx2.URL(client_base_url)

    ws_scheme = {"http": "ws", "https": "wss"}.get(base_url.scheme, base_url.scheme)
    base_url = base_url.copy_with(scheme=ws_scheme)
    params: dict[str, Any] = dict(base_url.params)

    default_query = getattr(client, "default_query", None)
    if default_query is not None and not _is_openai_omitted_value(default_query):
        if not isinstance(default_query, Mapping):
            raise UserError(f"{context} client default_query must be a mapping.")
        _merge_query_values(params, default_query)

    if extra_query is not None and not _is_openai_omitted_value(extra_query):
        if not isinstance(extra_query, Mapping):
            raise UserError(f"{context} extra_query must be a mapping.")
        _merge_query_values(params, extra_query)

    return base_url.copy_with(params=params)
