from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from openai.types.shared import Reasoning

from ..model_settings import (
    ModelSettings,
    _coerce_model_settings,
    _declared_model_settings_type,
)
from ..models.interface import Model

DEFAULT_PYTHON_SANDBOX_IMAGE: Final = "python:3.14-slim"


_PREVIOUS_MEMORY_MODELS = {"phase_one_model": "gpt-5.4-mini", "phase_two_model": "gpt-5.5"}


def _omitted_memory_settings() -> ModelSettings:
    # Keep the typed default available to provider post-init hooks. Consume this
    # marker once, so reusing the settings in another config counts as explicit.
    settings = _default_memory_model_settings()
    vars(settings)["_memory_factory_default"] = True
    return settings


def _default_memory_model_settings() -> ModelSettings:
    return ModelSettings(reasoning=Reasoning(effort="medium"))


class _MemoryModelDefault(str):
    """Mark omitted model arguments while exposing ordinary strings on the class."""

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    # The descriptor name controls field discovery only. Defaults compare
    # and hash by their model ID, just like explicitly supplied strings.
    def __eq__(self, other: object) -> bool:
        return str.__eq__(self, other)

    def __hash__(self) -> int:
        return str.__hash__(self)

    def __get__(self, instance: object, owner: type) -> str:
        # Dataclasses reads inherited defaults before it installs the
        # subclass's fields. Adding only annotation metadata must not pin
        # a model. Subsequent class reads still supply plain explicit IDs.
        if (
            instance is None
            and "__dataclass_params__" in vars(owner)
            and "__dataclass_fields__" not in vars(owner)
            and self._name in getattr(owner, "__annotations__", {})
        ):
            # Preserve field metadata as well as the omission marker.
            # A validating parent model otherwise coerces it to str.
            return field(default=self, metadata={"validate_default": False})
        return str(self)


@dataclass
class MemoryLayoutConfig:
    """Filesystem layout for sandbox-backed memory generation."""

    memories_dir: str = "memories"
    """Directory used for consolidated memory files."""

    sessions_dir: str = "sessions"
    """Directory used for per-rollout JSONL artifacts."""


@dataclass
class MemoryGenerateConfig:
    """Configuration for sandbox-backed memory extraction and consolidation.

    Run segments are appended during the sandbox session. Extraction and consolidation run when
    the sandbox session closes.

    To select a model automatically, pass only that phase's settings to a new config
    or edit them on the original unpinned config before use. Copying all fields with
    ``dataclasses.replace`` or a serialized dictionary pins the resolved model IDs.
    When changing settings on such a copy, also specify a compatible model.
    """

    max_raw_memories_for_consolidation: int = 256
    """Maximum number of recent raw memories considered during consolidation."""

    phase_one_model: str | Model = field(
        default=_MemoryModelDefault("gpt-6-luna"), metadata={"validate_default": False}
    )
    """Model for single-rollout extraction. Defaults to ``gpt-6-luna``, or ``gpt-5.4-mini``
    when ``phase_one_model_settings`` is supplied without a model.
    """

    phase_one_model_settings: ModelSettings | None = field(default_factory=_omitted_memory_settings)
    """Model settings used for phase-1 single-rollout extraction.

    Accepts a ``ModelSettings`` instance or a dictionary containing its fields.
    """

    phase_two_model: str | Model = field(
        default=_MemoryModelDefault("gpt-6.2-sol"), metadata={"validate_default": False}
    )
    """Model for memory consolidation. Defaults to ``gpt-6.2-sol``, or ``gpt-5.5``
    when ``phase_two_model_settings`` is supplied without a model.
    """

    phase_two_model_settings: ModelSettings | None = field(default_factory=_omitted_memory_settings)
    """Model settings used for phase-2 memory consolidation.

    Accepts a ``ModelSettings`` instance or a dictionary containing its fields.
    """

    extra_prompt: str | None = None
    """Optional developer-specific guidance appended to memory extraction and consolidation
    prompts.

    Use this to tell memory what extra details are important to preserve for future runs, in
    addition to the standard user preferences, failure recovery, and task summary signals.
    Prefer a few targeted bullet points or short paragraphs, not pages of extra instructions.
    Try to keep it under about 5k tokens, and usually much shorter.
    The phase-one memory generator already receives a large built-in prompt plus a truncated
    conversation in a single model context window, so oversized extra prompts can crowd out the
    evidence you actually want it to summarize.
    """

    phase_two_max_turns: int = 500
    """Maximum agent turns for the separate phase-2 consolidation run.

    The application's outer ``Runner`` turn limit does not apply to this run. This limit
    counts model turns, not elapsed time, tokens, or monetary cost. Exhaustion uses the
    runner's ``MaxTurnsExceeded`` error; the memory manager logs the failure and does not
    record the consolidation selection as successful. Earlier tool writes are not rolled back.
    """

    if TYPE_CHECKING:

        def __init__(
            self,
            max_raw_memories_for_consolidation: int = 256,
            phase_one_model: str | Model = ...,
            phase_one_model_settings: ModelSettings | dict[str, Any] | None = ...,
            phase_two_model: str | Model = ...,
            phase_two_model_settings: ModelSettings | dict[str, Any] | None = ...,
            extra_prompt: str | None = None,
            phase_two_max_turns: int = 500,
        ) -> None: ...

    def __getattribute__(self, name: str) -> Any:
        value = object.__getattribute__(self, name)
        if name in ("phase_one_model_settings", "phase_two_model_settings"):
            # Claim the factory value before even a provider's pre-super hook can
            # share it with another config or assign it to the opposite phase.
            if isinstance(value, ModelSettings) and vars(value).pop(
                "_memory_factory_default", False
            ):
                self.__dict__[f"_{name}"] = value
            return value
        if name not in _PREVIOUS_MEMORY_MODELS or not isinstance(value, _MemoryModelDefault):
            return value
        settings = getattr(self, f"{name}_settings")
        if (
            isinstance(settings, ModelSettings)
            and settings is self.__dict__.get(f"_{name}_settings")
            and settings == _default_memory_model_settings()
        ):
            return str(value)
        return _PREVIOUS_MEMORY_MODELS[name]

    def __post_init__(self) -> None:
        for name in _PREVIOUS_MEMORY_MODELS:
            settings_name = f"{name}_settings"
            settings = getattr(self, settings_name)
            if settings is not None and settings is not self.__dict__.get(f"_{settings_name}"):
                settings = _coerce_model_settings(
                    settings,
                    parameter_name=f"MemoryGenerateConfig.{settings_name}",
                    model_settings_type=_declared_model_settings_type(type(self), settings_name),
                )
            setattr(self, settings_name, settings)

        if self.max_raw_memories_for_consolidation <= 0:
            raise ValueError(
                "MemoryGenerateConfig.max_raw_memories_for_consolidation must be greater than 0."
            )
        if self.max_raw_memories_for_consolidation > 4096:
            raise ValueError(
                "MemoryGenerateConfig.max_raw_memories_for_consolidation "
                "must be less than or equal to 4096."
            )


@dataclass
class MemoryReadConfig:
    """Configuration for sandbox-backed memory reads."""

    live_update: bool = True
    """Whether the agent may update stale memory files in place during a run."""
