"""Trusted model connection settings for one live session."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from ipaddress import ip_address
from typing import Any, Literal
from urllib.parse import urlsplit


@dataclass(frozen=True, kw_only=True)
class ChatGPTProvider:
    """Explicitly use the local Codex ChatGPT login and its plan entitlements.

    Run ``python -I -m openai_agents.codex login`` or reuse a local Codex login.
    Add ``--device-auth`` to sign in with a device code. Use the same Codex
    home for sign-in and agent runs. Codex stores and refreshes credentials.
    Only local runs using the built-in OpenAI endpoint are supported. Model
    input filters, model request/response hooks, remote history, and mixed
    providers are unavailable. Supply this opt-in again when resuming.
    API-key defaults remain unchanged. Account and workspace eligibility,
    model access, and usage limits are enforced by the Codex service.

    Example::

        agent = Agent(model="your-codex-model", provider=ChatGPTProvider())
        result = await agent.run("Summarize this repository")

    This uses Codex authentication. Third-party applications that register
    their own clients must use the separate Sign in with ChatGPT flow:
    https://developers.openai.com/siwc/token-sharing-open-source/sign-in
    Do not distribute a shared login or expose this runner as a public service.
    """


@dataclass(frozen=True, kw_only=True)
class ResponsesProvider:
    """A Responses-compatible endpoint and credential for one live session.

    Requests ignore OPENAI_ORGANIZATION and OPENAI_PROJECT from the process.
    Supply fresh settings when restoring a session. HTTPS is required except
    for loopback HTTP endpoints. URLs cannot contain user information, a query,
    or a fragment. Endpoints and keys are not saved in conversation state.

    Set `standard_responses=True` to use the standard Responses format even
    when the model normally uses Responses Lite. Setting any of the request
    controls below also selects the standard format and uses the same private
    HTTP relay and 16 MiB request limit as model hooks. The provider must
    support the requested controls. Use `prompt_cache_retention` only with
    models that support the older retention policy.
    """

    base_url: str = field(repr=False)
    api_key: str = field(repr=False)
    standard_responses: bool = field(default=False, repr=False)
    parallel_tool_calls: bool | None = field(default=None, repr=False)
    verbosity: Literal["low", "medium", "high"] | None = field(default=None, repr=False)
    prompt_cache_retention: Literal["in_memory", "24h"] | None = field(default=None, repr=False)

    @property
    def _has_request_controls(self) -> bool:
        return any(
            value is not None
            for value in (self.parallel_tool_calls, self.verbosity, self.prompt_cache_retention)
        )

    def __post_init__(self) -> None:
        valid = False
        try:
            url = urlsplit(self.base_url)
            host = url.hostname
            loopback = host == "localhost"
            if host is not None and not loopback:
                try:
                    loopback = ip_address(host).is_loopback
                except ValueError:
                    pass
            valid = bool(
                host
                and (url.scheme == "https" or (url.scheme == "http" and loopback))
                and url.username is None
                and url.password is None
                and "?" not in self.base_url
                and "#" not in self.base_url
                and "\\" not in self.base_url
                and not any(
                    char.isspace() or ord(char) < 32 or ord(char) == 127 for char in self.base_url
                )
                and url.port != 0
            )
        except (TypeError, ValueError, AttributeError):
            valid = False
        if not valid:
            raise ValueError(
                "Provider base_url requires HTTPS (or loopback HTTP), "
                "without credentials, query or fragment"
            )
        if (
            not isinstance(self.api_key, str)
            or not self.api_key.strip()
            or any(char in self.api_key for char in "\r\n")
        ):
            raise ValueError("Provider api_key must be a nonempty single-line string")


@dataclass(frozen=True, kw_only=True)
class ModelProvider(ResponsesProvider):
    """Backward-compatible name for ResponsesProvider."""


@dataclass(frozen=True, kw_only=True)
class CallbackProvider:
    """Use an app-supplied callback to stream Responses events.

    The adapter receives a complete, stateless Responses request dictionary and
    returns an async iterator of Responses event dictionaries. It owns provider
    conversion and credentials. The runner closes the iterator on completion or
    cancellation. Do not include credentials in events or request fields.
    This is a trusted model endpoint. Native children and private Guardian
    reviews also use this adapter. Keep their data out of application logs.
    Supply the provider again on resume. The SDK never saves callbacks or credentials.
    """

    adapter: Callable[[dict[str, Any]], AsyncIterator[dict[str, Any]]] = field(repr=False)

    def __post_init__(self) -> None:
        if not callable(self.adapter):
            raise TypeError("CallbackProvider adapter must be callable")


def _provider(
    value: ResponsesProvider | CallbackProvider | ChatGPTProvider | None,
) -> ResponsesProvider | CallbackProvider | ChatGPTProvider | None:
    if value is None or isinstance(value, (ResponsesProvider, CallbackProvider, ChatGPTProvider)):
        return value
    raise TypeError(
        "provider must be a ResponsesProvider, ChatCompletionsProvider, "
        "CallbackProvider, or ChatGPTProvider"
    )
