import abc
from dataclasses import dataclass
from typing import Any, cast, get_args, get_origin

from pydantic import BaseModel, RootModel, TypeAdapter
from typing_extensions import TypedDict

from .exceptions import (
    ModelBehaviorError,
    UserError,
    _detach_data_redacted_error_traceback,
    _is_error_data_redacted,
    _raise_data_redacted_error,
)
from .strict_schema import _prepare_strict_json_schema, ensure_strict_json_schema
from .tracing import SpanError
from .util import _error_tracing, _json

_WRAPPER_DICT_KEY = "response"


class AgentOutputSchemaBase(abc.ABC):
    """An object that captures the JSON schema of the output, as well as validating/parsing JSON
    produced by the LLM into the output type.
    """

    @abc.abstractmethod
    def is_plain_text(self) -> bool:
        """Whether the output type is plain text (versus a JSON object)."""
        pass

    @abc.abstractmethod
    def name(self) -> str:
        """The name of the output type."""
        pass

    @abc.abstractmethod
    def json_schema(self) -> dict[str, Any]:
        """Returns the JSON schema of the output. Will only be called if the output type is not
        plain text.
        """
        pass

    @abc.abstractmethod
    def is_strict_json_schema(self) -> bool:
        """Whether the JSON schema is in strict mode. Strict mode constrains the JSON schema
        features, but guarantees valid JSON. See here for details:
        https://platform.openai.com/docs/guides/structured-outputs#supported-schemas
        """
        pass

    @abc.abstractmethod
    def validate_json(self, json_str: str) -> Any:
        """Validate a JSON string against the output type. You must return the validated object,
        or raise a `ModelBehaviorError` if the JSON is invalid.
        """
        pass


@dataclass(init=False)
class AgentOutputSchema(AgentOutputSchemaBase):
    """An object that captures the JSON schema of the output, as well as validating/parsing JSON
    produced by the LLM into the output type.
    """

    output_type: type[Any]
    """The type of the output."""

    _type_adapter: TypeAdapter[Any]
    """A type adapter that wraps the output type, so that we can validate JSON."""

    _bare_root_adapter: TypeAdapter[Any] | None
    """The original validator for previously supported bare non-object RootModel outputs."""

    _is_wrapped: bool
    """Whether the output type is wrapped in a dictionary. This is generally done if the base
    output type cannot be represented as a JSON Schema object.
    """

    _output_schema: dict[str, Any]
    """The JSON schema of the output."""

    _strict_json_schema: bool
    """Whether the JSON schema is in strict mode. We **strongly** recommend setting this to True,
    as it increases the likelihood of correct JSON input.
    """

    def __init__(self, output_type: type[Any], strict_json_schema: bool = True):
        """
        Args:
            output_type: The type of the output.
            strict_json_schema: Whether the JSON schema is in strict mode. We **strongly** recommend
                setting this to True, as it increases the likelihood of correct JSON input.
        """
        self.output_type = output_type
        self._strict_json_schema = strict_json_schema
        self._bare_root_adapter = None

        if output_type is None or output_type is str:
            self._is_wrapped = False
            self._type_adapter = TypeAdapter(output_type)
            self._output_schema = self._type_adapter.json_schema()
            return

        # We should wrap for things that are not plain text, and for things that would definitely
        # not be a JSON Schema object.
        self._is_wrapped = not _is_subclass_of_base_model_or_dict(output_type)

        if not self._is_wrapped:
            self._type_adapter = TypeAdapter(output_type)
            self._output_schema = self._type_adapter.json_schema()
            if (
                self._strict_json_schema
                and isinstance(output_type, type)
                and issubclass(output_type, RootModel)
            ):
                # A RootModel exposes the JSON shape of its root, which may itself be a reference.
                try:
                    direct_schema, root_error = _prepare_strict_json_schema(self._output_schema)
                except UserError as e:
                    raise _invalid_strict_output_type() from e
                if root_error is None:
                    if _root_can_be_object(direct_schema):
                        self._output_schema = direct_schema
                        return
                    # Custom providers may still return the bare value accepted before wrapping.
                    self._bare_root_adapter = self._type_adapter
                self._is_wrapped = True

        if self._is_wrapped:
            OutputType = TypedDict(
                "OutputType",
                {
                    _WRAPPER_DICT_KEY: output_type,  # type: ignore
                },
            )
            self._type_adapter = TypeAdapter(OutputType)
            self._output_schema = self._type_adapter.json_schema()

        if self._strict_json_schema:
            try:
                self._output_schema = ensure_strict_json_schema(self._output_schema)
            except UserError as e:
                raise _invalid_strict_output_type() from e

    def is_plain_text(self) -> bool:
        """Whether the output type is plain text (versus a JSON object)."""
        return self.output_type is None or self.output_type is str

    def is_strict_json_schema(self) -> bool:
        """Whether the JSON schema is in strict mode."""
        return self._strict_json_schema

    def json_schema(self) -> dict[str, Any]:
        """The JSON schema of the output type."""
        if self.is_plain_text():
            raise UserError("Output type is plain text, so no JSON schema is available")
        return self._output_schema

    def validate_json(self, json_str: str) -> Any:
        """Validate a JSON string against the output type. Returns the validated object, or raises
        a `ModelBehaviorError` if the JSON is invalid.
        """
        redacted_error: ModelBehaviorError | None = None
        # An object must match the advertised envelope, even when bare scalar or list JSON is valid.
        bare_adapter = (
            self._bare_root_adapter
            if self._bare_root_adapter is not None and not json_str.lstrip().startswith("{")
            else None
        )
        try:
            validated = _json.validate_json(
                json_str,
                bare_adapter or self._type_adapter,
                partial=False,
                strict=True if self._strict_json_schema else None,
            )
        except ModelBehaviorError as error:
            if not _is_error_data_redacted(error):
                raise
            _detach_data_redacted_error_traceback(error)
            redacted_error = error

        if redacted_error is not None:
            self = cast(Any, None)
            bare_adapter = None
            json_str = "<redacted>"
            _raise_data_redacted_error(redacted_error)
        if self._is_wrapped and bare_adapter is None:
            if not isinstance(validated, dict):
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Invalid JSON",
                        data={"details": f"Expected a dict, got {type(validated)}"},
                    )
                )
                raise ModelBehaviorError(
                    f"Expected a dict, got {type(validated)} for JSON: {json_str}"
                )

            if _WRAPPER_DICT_KEY not in validated:
                _error_tracing.attach_error_to_current_span(
                    SpanError(
                        message="Invalid JSON",
                        data={"details": f"Could not find key {_WRAPPER_DICT_KEY} in JSON"},
                    )
                )
                raise ModelBehaviorError(
                    f"Could not find key {_WRAPPER_DICT_KEY} in JSON: {json_str}"
                )
            return validated[_WRAPPER_DICT_KEY]
        return validated

    def name(self) -> str:
        """The name of the output type."""
        return _type_to_str(self.output_type)


def _root_can_be_object(schema: dict[str, object]) -> bool:
    if schema.get("type") is not None:
        return schema["type"] == "object"

    # Pydantic omits the type for mixed enums. An object member can itself look like the wrapper.
    values = schema.get("enum")
    if isinstance(values, list) and values:
        return any(isinstance(value, dict) for value in values)
    return True


def _invalid_strict_output_type() -> UserError:
    return UserError(
        "Strict JSON schema is enabled, but the output type is not valid. "
        "Either make the output type strict, "
        "or wrap your type with AgentOutputSchema(YourType, strict_json_schema=False)"
    )


def _is_subclass_of_base_model_or_dict(t: Any) -> bool:
    # If it's a generic alias, 'origin' will be the actual type, e.g. 'list'
    origin = get_origin(t)
    if origin is not None:
        return isinstance(origin, type) and issubclass(origin, BaseModel | dict)

    if not isinstance(t, type):
        return False

    return issubclass(t, BaseModel | dict)


def _type_to_str(t: Any) -> str:
    origin = get_origin(t)
    args = get_args(t)

    if origin is None:
        # It's a simple type like `str`, `int`, etc.
        return getattr(t, "__name__", repr(t))
    elif args:
        args_str = ", ".join(_type_to_str(arg) for arg in args)
        origin_name = getattr(origin, "__name__", str(origin))
        return f"{origin_name}[{args_str}]"
    else:
        return str(t)
