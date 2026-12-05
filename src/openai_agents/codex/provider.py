"""Trusted model connection settings for one live session."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from ipaddress import ip_address
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, get_args
from urllib.parse import urlsplit


@dataclass(frozen=True, kw_only=True)
class ModelProvider:
    """A Responses-compatible endpoint and credential for one live session.

    Requests ignore OPENAI_ORGANIZATION and OPENAI_PROJECT from the process.
    Supply fresh settings when restoring a session. HTTPS is required except
    for loopback HTTP endpoints. URLs cannot contain user information, a query,
    or a fragment. Endpoints and keys are not saved in conversation state.
    """

    base_url: str = field(repr=False)
    api_key: str = field(repr=False)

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


if TYPE_CHECKING:
    from openai_agents.classic.model_settings import ModelSettings
    from openai_agents.classic.models.interface import Model, ModelProvider as ModelResolver

Effort: TypeAlias = Literal[
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"
]


@dataclass(frozen=True)
class ProviderModel:
    """Capabilities the application verifies for one exact model at its endpoint.

    A declaration never grants tools. Only the Agent's registered functions can run.
    Omit a capability to keep the adapter's default. An empty tuple explicitly
    disallows that option. A Python resolver that strips a route prefix can
    declare the exact outgoing model ID with request_model.

    Python providers receive the literal reasoning levels they explicitly declare.
    """

    model: str
    inputs: tuple[Literal["text", "image", "audio", "file"], ...] = ("text",)
    context_window: int | None = None
    reasoning_efforts: tuple[Effort, ...] | None = None
    default_reasoning_effort: Effort | None = None
    service_tiers: tuple[str, ...] | None = None
    supports_reasoning_summary: bool | None = None
    supports_verbosity: bool | None = None
    request_model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("Supply the provider's exact model ID")
        if (
            not isinstance(self.inputs, tuple)
            or "text" not in self.inputs
            or any(part not in ("text", "image", "audio", "file") for part in self.inputs)
            or len(set(self.inputs)) != len(self.inputs)
        ):
            raise ValueError("Supply unique input modalities including text")
        if self.context_window is not None and (
            type(self.context_window) is not int or not 1 <= self.context_window < 2**31
        ):
            raise ValueError("context_window must be a positive 32-bit integer")
        if self.reasoning_efforts is not None and (
            not isinstance(self.reasoning_efforts, tuple)
            or any(value not in get_args(Effort) for value in self.reasoning_efforts)
            or len(set(self.reasoning_efforts)) != len(self.reasoning_efforts)
        ):
            raise ValueError("Supply a tuple of unique reasoning efforts")
        if self.default_reasoning_effort is not None and self.default_reasoning_effort not in (
            self.reasoning_efforts or ()
        ):
            raise ValueError("Declare a supported default reasoning effort")
        if self.service_tiers is not None and (
            not isinstance(self.service_tiers, tuple)
            or any(
                not isinstance(tier, str)
                or tier == "default"
                or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", tier)
                for tier in self.service_tiers
            )
            or len(set(self.service_tiers)) != len(self.service_tiers)
        ):
            raise ValueError("Supply a tuple of unique service tiers")
        for capability in (
            self.supports_reasoning_summary,
            self.supports_verbosity,
        ):
            if capability is not None and type(capability) is not bool:
                raise TypeError("Supply a bool for each model capability")
        if self.request_model is not None and (
            not isinstance(self.request_model, str) or not self.request_model.strip()
        ):
            raise ValueError("Supply the exact outgoing model ID")

    def _params(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None or k == "context_window"}

    def _unsupported(
        self,
        *,
        effort: str | None,
        summary: str | None,
        verbosity: str | None,
        tier: str | None,
    ) -> list[str]:
        missing = []
        if (
            effort is not None
            and self.reasoning_efforts is not None
            and effort not in self.reasoning_efforts
        ):
            missing.append("reasoning.effort")
        if summary is not None and self.supports_reasoning_summary is False:
            missing.append("reasoning.summary")
        if verbosity is not None and self.supports_verbosity is False:
            missing.append("verbosity")
        if (
            tier not in (None, "default")
            and self.service_tiers is not None
            and tier not in self.service_tiers
        ):
            missing.append("service_tier")
        return missing


@dataclass(frozen=True, kw_only=True)
class PythonProvider:
    """Use a caller-owned Classic Model or ModelProvider for an alpha Agent.

    Give each endpoint, account and policy a verified identity, and grant each
    model explicitly. Prefix resolvers may declare the outgoing request_model.
    The caller owns clients, credentials, transports and their lifetime.
    Only explicit SDK functions run; native tools and remote history are unavailable.
    Rebind this provider and the original tool policies to resume a snapshot.
    """

    implementation: Model | ModelResolver = field(repr=False)
    identity: str = field(repr=False)
    models: tuple[ProviderModel, ...]
    model_settings: ModelSettings | None = field(default=None, repr=False)
    stream: bool = False
    reset_tool_choice: bool = True
    allowed_extras: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        from openai_agents.classic.model_settings import ModelSettings
        from openai_agents.classic.models.interface import Model, ModelProvider as Resolver

        if not isinstance(self.implementation, (Model, Resolver)):
            raise TypeError("Supply a trusted Model or ModelProvider")
        if not isinstance(self.identity, str) or not self.identity.strip():
            raise ValueError("Supply the verified provider and policy identity")
        if (
            not isinstance(self.models, tuple)
            or not self.models
            or not all(isinstance(item, ProviderModel) for item in self.models)
            or len({item.model for item in self.models}) != len(self.models)
            or (isinstance(self.implementation, Model) and len(self.models) != 1)
        ):
            raise ValueError("Supply unique model grants, one for a single Model")
        if self.model_settings is not None and not isinstance(self.model_settings, ModelSettings):
            raise TypeError("model_settings must be ModelSettings")
        if type(self.stream) is not bool or type(self.reset_tool_choice) is not bool:
            raise TypeError("stream and reset_tool_choice require bools")
        if not isinstance(self.allowed_extras, tuple) or not all(
            isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", key)
            for key in self.allowed_extras
        ):
            raise ValueError("Invalid request option name")
        if any(model.inputs != ("text",) for model in self.models):
            raise ValueError("This Python route accepts text inputs only")

    def _identity(self) -> str:
        route = [
            "python-v1",
            self.identity,
            [m._params() for m in sorted(self.models, key=lambda m: m.model)],
            sorted(self.allowed_extras),
        ]
        return hashlib.sha256(json.dumps(route, sort_keys=True).encode()).hexdigest()

    def _select(self, model: str) -> ProviderModel:
        from openai_agents.codex.errors import RunError

        for entry in self.models:
            if entry.model == model:
                return entry
        raise RunError("Model is not in the provider's allowed list", code="unsupported_model")


Provider: TypeAlias = ModelProvider | PythonProvider


def _provider(value: Provider | None) -> Provider | None:
    if value is None or isinstance(value, (ModelProvider, PythonProvider)):
        return value
    raise TypeError("provider requires ModelProvider or PythonProvider")
