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
class ModelRoute:
    """An allowed Agent model name and the capabilities verified by the application.

    A declaration never grants tools. Only the Agent's registered functions can run.
    Omit a capability to keep the adapter's default. An empty tuple explicitly
    disallows that option. expected_adapter_model validates the model identifier
    reported by the resolved adapter; it never selects or rewrites a wire model.
    It defaults to name. A resolver may strip a route prefix before returning
    an adapter, and an adapter may use a different deployment name on the wire.

    Python providers receive the literal reasoning levels they explicitly declare.
    """

    name: str
    context_window: int | None = None
    reasoning_efforts: tuple[Effort, ...] | None = None
    default_reasoning_effort: Effort | None = None
    service_tiers: tuple[str, ...] | None = None
    supports_reasoning_summary: bool | None = None
    supports_verbosity: bool | None = None
    expected_adapter_model: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Supply the exact Agent model name")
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
        if self.expected_adapter_model is not None and (
            not isinstance(self.expected_adapter_model, str)
            or not self.expected_adapter_model.strip()
        ):
            raise ValueError("Supply the exact adapter model identifier")

    def _params(self) -> dict[str, Any]:
        params = {k: v for k, v in asdict(self).items() if v is not None or k == "context_window"}
        # Keep the checkpoint identity representation independent of public field names.
        if "expected_adapter_model" in params:
            params["request_model"] = params.pop("expected_adapter_model")
        params["model"] = params.pop("name")
        params["inputs"] = ("text",)
        return params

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
class ClassicProvider:
    """Use a caller-owned Classic ModelProvider through Agent's provider option.

    Give each endpoint, account and policy a verified resume_key, and grant each
    model explicitly in routes. Agent(model=...) must match a route's name exactly.
    Use expected_adapter_model to assert the resolved adapter identifier when it
    differs from the Agent route. It does not rewrite the adapter's wire model.
    model_settings accepts ModelSettings or an equivalent settings dictionary.
    The caller owns clients, credentials, transports and their lifetime.
    Only explicit SDK functions run; native tools and remote history are unavailable.
    Rebind this provider and the original tool policies to resume a snapshot.

    Each agent turn allows at most ten requests to its model, matching Classic's default.
    A response containing multiple tool calls counts as one request. Completion
    on request ten succeeds; another request is stopped with turn_aborted.
    The error retains completed response usage and consumed tool receipts in its
    checkpoint. A new user turn starts a fresh request budget; child agents have
    their own turns and budgets.
    """

    model_provider: ModelResolver = field(repr=False)
    resume_key: str = field(repr=False)
    routes: tuple[ModelRoute, ...]
    model_settings: ModelSettings | dict[str, Any] | None = field(default=None, repr=False)
    stream: bool = False
    reset_tool_choice: bool = True
    allowed_extras: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        from openai_agents.classic.model_settings import _coerce_model_settings
        from openai_agents.classic.models.interface import ModelProvider as Resolver

        if not isinstance(self.model_provider, Resolver):
            raise TypeError("Supply a Classic ModelProvider; use from_model for a prebuilt Model")
        if not isinstance(self.resume_key, str) or not self.resume_key.strip():
            raise ValueError("Supply the verified provider and policy identity")
        if (
            not isinstance(self.routes, tuple)
            or not self.routes
            or not all(isinstance(item, ModelRoute) for item in self.routes)
            or len({item.name for item in self.routes}) != len(self.routes)
        ):
            raise ValueError("Supply unique named model routes")
        if self.model_settings is not None:
            settings = None
            try:
                settings = _coerce_model_settings(
                    self.model_settings, parameter_name="model_settings"
                )
            except (TypeError, ValueError):
                pass
            if settings is None:
                # Raise outside the handler so private inputs cannot survive in exception context.
                raise TypeError(
                    "model_settings requires valid ModelSettings or a settings dictionary"
                )
            object.__setattr__(self, "model_settings", settings)
        if type(self.stream) is not bool or type(self.reset_tool_choice) is not bool:
            raise TypeError("stream and reset_tool_choice require bools")
        if not isinstance(self.allowed_extras, tuple) or not all(
            isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", key)
            for key in self.allowed_extras
        ):
            raise ValueError("Invalid request option name")

    @classmethod
    def from_model(
        cls,
        model: Model,
        *,
        name: str,
        resume_key: str,
        expected_adapter_model: str | None = None,
        model_settings: ModelSettings | dict[str, Any] | None = None,
        stream: bool = False,
        reset_tool_choice: bool = True,
        allowed_extras: tuple[str, ...] = (),
    ) -> ClassicProvider:
        """Grant one named route to a prebuilt Model without a separate route list.

        Use the same name in Agent(model=...). expected_adapter_model asserts the
        resolved adapter identifier when it differs from name. It does not select
        or rewrite the wire model, including adapter-specific deployment names.
        model_settings accepts ModelSettings or an equivalent dictionary. The caller retains
        ownership of the Model and its clients. Use a resolver and explicit
        ModelRoute entries when declaring additional per-route capabilities.
        """
        from openai_agents.classic.models.interface import Model, ModelProvider as Resolver

        if not isinstance(model, Model):
            raise TypeError("Supply a Classic Model")

        class SingleModelProvider(Resolver):
            def get_model(self, model_name: str | None) -> Model:
                if model_name != name:
                    raise KeyError(model_name)
                return model

        return cls(
            model_provider=SingleModelProvider(),
            resume_key=resume_key,
            routes=(ModelRoute(name=name, expected_adapter_model=expected_adapter_model),),
            model_settings=model_settings,
            stream=stream,
            reset_tool_choice=reset_tool_choice,
            allowed_extras=allowed_extras,
        )

    def _identity(self, selected: str) -> str:
        # Child sessions bind their own selected route, not the parent's entire catalog.
        declaration = self._select(selected)
        route = [
            "python-v1",
            self.resume_key,
            declaration.name,
            [declaration._params()],
            sorted(self.allowed_extras),
        ]
        return hashlib.sha256(json.dumps(route, sort_keys=True).encode()).hexdigest()

    def _select(self, model: str) -> ModelRoute:
        from openai_agents.codex.errors import RunError

        for entry in self.routes:
            if entry.name == model:
                return entry
        raise RunError("Model is not in the provider's allowed list", code="unsupported_model")


Provider: TypeAlias = ModelProvider | ClassicProvider


def _provider(value: Provider | None) -> Provider | None:
    if value is None or isinstance(value, (ModelProvider, ClassicProvider)):
        return value
    raise TypeError("provider requires ModelProvider or ClassicProvider")
