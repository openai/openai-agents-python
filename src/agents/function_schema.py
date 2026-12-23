from __future__ import annotations

import contextlib
import inspect
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast, get_args, get_origin, get_type_hints

# griffelib exposes the `griffe` package at runtime but currently does not ship typing markers.
from griffe import Docstring, DocstringSectionKind  # type: ignore[import-untyped]
from pydantic import AliasChoices, AliasPath, BaseModel, ConfigDict, Field, create_model
from pydantic.fields import FieldInfo

from .exceptions import ModelBehaviorError, UserError
from .run_context import RunContextWrapper
from .strict_schema import ensure_strict_json_schema
from .tool_context import ToolContext


@dataclass
class FuncSchema:
    """
    Captures the schema for a python function, in preparation for sending it to an LLM as a tool.
    """

    name: str
    """The name of the function."""
    description: str | None
    """The description of the function."""
    params_pydantic_model: type[BaseModel]
    """A Pydantic model that represents the function's parameters."""
    params_json_schema: dict[str, Any]
    """The JSON schema for the function's parameters, derived from the Pydantic model."""
    signature: inspect.Signature
    """The signature of the function."""
    takes_context: bool = False
    """Whether the function takes a RunContextWrapper argument (must be the first argument)."""
    strict_json_schema: bool = True
    """Whether the JSON schema is in strict mode. We **strongly** recommend setting this to True,
    as it increases the likelihood of correct JSON input."""
    return_annotation: Any = inspect.Signature.empty
    """The resolved return annotation, including `Annotated` metadata when present."""

    def to_call_args(self, data: BaseModel) -> tuple[list[Any], dict[str, Any]]:
        """
        Converts validated data from the Pydantic model into (args, kwargs), suitable for calling
        the original function.

        Raises:
            ModelBehaviorError: If the ``**kwargs`` payload carries a key that names one of the
                function's own keyword-bindable parameters. The schema allows it, but no Python
                call expresses it.
        """
        positional_args: list[Any] = []
        keyword_args: dict[str, Any] = {}
        seen_var_positional = False
        # Read instance storage first so Pydantic properties such as ``model_extra``
        # and ``model_fields_set`` do not shadow tool parameters of the same name.
        # ``model_dump()`` is unsuitable here because it converts nested models to dicts.
        instance_values = object.__getattribute__(data, "__dict__")

        # Use enumerate() so we can skip the first parameter if it's context.
        for idx, (name, param) in enumerate(self.signature.parameters.items()):
            # If the function takes a RunContextWrapper and this is the first parameter, skip it.
            if self.takes_context and idx == 0:
                continue

            value = instance_values[name] if name in instance_values else getattr(data, name, None)
            if param.kind == param.VAR_POSITIONAL:
                # e.g. *args: extend positional args and mark that *args is now seen
                positional_args.extend(value or [])
                seen_var_positional = True
            elif param.kind == param.VAR_KEYWORD:
                # e.g. **kwargs handling
                var_keyword_values = value or {}
                self._raise_on_var_keyword_collisions(name, var_keyword_values)
                keyword_args.update(var_keyword_values)
            elif param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD):
                # Before *args, add to positional args. After *args, add to keyword args.
                if not seen_var_positional:
                    positional_args.append(value)
                else:
                    keyword_args[name] = value
            else:
                # For KEYWORD_ONLY parameters, always use keyword args.
                keyword_args[name] = value
        return positional_args, keyword_args

    def _raise_on_var_keyword_collisions(
        self, var_keyword_name: str, var_keyword_values: dict[str, Any]
    ) -> None:
        """Reject ``**kwargs`` keys that name a parameter the call already binds by name.

        ``**kwargs`` is splatted last, so such a key either replaces the value the model
        supplied for that parameter -- and Pydantic validated -- or makes the call fail with
        "got multiple values for argument". Neither is what the schema promised, so treat it
        as model misbehavior and say which keys clashed.

        Positional-only parameters and ``*args`` are deliberately not reserved: for
        ``def f(a, /, **kw)``, the call ``f(1, a=2)`` is legal and routes ``a=2`` into ``kw``.
        The names below only ever reveal the tool's own signature, which the model already
        has, so they are safe to name even when tool data is redacted.
        """
        reserved_names = {
            name
            for name, param in self.signature.parameters.items()
            if param.kind in (param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
        }
        conflicts = sorted(reserved_names.intersection(var_keyword_values))
        if not conflicts:
            return

        conflict_list = ", ".join(repr(conflict) for conflict in conflicts)
        raise ModelBehaviorError(
            f"Invalid arguments for tool {self.name}: {conflict_list} "
            f"{'is' if len(conflicts) == 1 else 'are'} both a named parameter and a key in "
            f"'{var_keyword_name}'. Pass each argument once, as a named parameter."
        )


@dataclass
class FuncDocumentation:
    """Contains metadata about a Python function, extracted from its docstring."""

    name: str
    """The name of the function, via `__name__`."""
    description: str | None
    """The description of the function, derived from the docstring."""
    param_descriptions: dict[str, str] | None
    """The parameter descriptions of the function, derived from the docstring."""


DocstringStyle = Literal["google", "numpy", "sphinx"]


# As of Feb 2025, the automatic style detection in griffe is an Insiders feature. This
# code approximates it.
def _detect_docstring_style(doc: str) -> DocstringStyle:
    scores: dict[DocstringStyle, int] = {"sphinx": 0, "numpy": 0, "google": 0}

    # Sphinx style detection: look for :param, :type, :return:, and :rtype:
    sphinx_patterns = [r"^:param\s", r"^:type\s", r"^:return:", r"^:rtype:"]
    for pattern in sphinx_patterns:
        if re.search(pattern, doc, re.MULTILINE):
            scores["sphinx"] += 1

    # Numpy style detection: look for headers like 'Parameters', 'Returns', or 'Yields' followed by
    # a dashed underline
    numpy_patterns = [
        r"^Parameters\s*\n\s*-{3,}",
        r"^Returns\s*\n\s*-{3,}",
        r"^Yields\s*\n\s*-{3,}",
    ]
    for pattern in numpy_patterns:
        if re.search(pattern, doc, re.MULTILINE):
            scores["numpy"] += 1

    # Google style detection: look for section headers with a trailing colon
    google_patterns = [r"^(Args|Arguments):", r"^(Returns):", r"^(Raises):"]
    for pattern in google_patterns:
        if re.search(pattern, doc, re.MULTILINE):
            scores["google"] += 1

    max_score = max(scores.values())
    if max_score == 0:
        return "google"

    # Priority order: sphinx > numpy > google in case of tie
    styles: list[DocstringStyle] = ["sphinx", "numpy", "google"]

    for style in styles:
        if scores[style] == max_score:
            return style

    return "google"


@contextlib.contextmanager
def _suppress_griffe_logging():
    # Suppresses warnings about missing annotations for params
    logger = logging.getLogger("griffe")
    previous_level = logger.level
    logger.setLevel(logging.ERROR)
    try:
        yield
    finally:
        logger.setLevel(previous_level)


# Aliases of the Google-style parameter section header ("Args:") — the only section kind
# that generate_func_documentation below consumes for parameter descriptions. A header only
# counts when the whole line is exactly ``Header:`` (griffe anchors these at column 0), so
# inline mentions such as "see Args: below" never match.
_GOOGLE_SECTION_HEADER_RE = re.compile(
    r"^(args|arguments|params|parameters):\s*$",
    re.IGNORECASE,
)


def _ensure_blank_line_before_google_sections(doc: str) -> str:
    """Insert a blank line before a Google-style parameter section header (``Args:`` or an
    alias) that directly follows a non-blank line, such as a summary line or the indented body
    of a preceding section.

    griffe's Google parser silently skips a section header when there is no blank line above
    it and the following line is indented (it logs "Missing blank line above section"). That
    drops every parameter description and leaks the raw ``Args:`` block into the description.
    griffe applies that gate no matter how the line above is indented, so a header that follows
    another section's indented body (for example ``Note:`` or ``Example:``) needs the same
    normalization as one that follows the summary. numpy/sphinx parsing already tolerates the
    missing blank line, so this normalizes the Google case to match. Only the parameter section
    is normalized because generate_func_documentation only consumes parameter sections (plus
    the first text block); other griffe sections are intentionally left alone. The string is
    returned unchanged when no insertion is needed, which keeps well-formed docstrings
    byte-identical.
    """
    lines = doc.splitlines()
    output: list[str] = []
    inserted = False
    for index, line in enumerate(lines):
        if (
            index > 0
            and _GOOGLE_SECTION_HEADER_RE.match(line)
            # Preceding line is non-blank, so griffe would skip the header. Its indentation does
            # not matter, because the header itself is anchored at column 0 by the regex above.
            and output
            and output[-1].strip()
            # Following line is an indented block, matching griffe's "indented line below" gate.
            and index + 1 < len(lines)
            and lines[index + 1].startswith((" ", "\t"))
        ):
            output.append("")
            inserted = True
        output.append(line)

    if not inserted:
        # Preserve the original object (splitlines/join would drop a trailing newline).
        return doc
    return "\n".join(output)


def generate_func_documentation(
    func: Callable[..., Any], style: DocstringStyle | None = None
) -> FuncDocumentation:
    """
    Extracts metadata from a function docstring, in preparation for sending it to an LLM as a tool.

    Args:
        func: The function to extract documentation from.
        style: The style of the docstring to use for parsing. If not provided, we will attempt to
            auto-detect the style.

    Returns:
        A FuncDocumentation object containing the function's name, description, and parameter
        descriptions.
    """
    name = func.__name__
    doc = inspect.getdoc(func)
    if not doc:
        return FuncDocumentation(name=name, description=None, param_descriptions=None)

    # Resolve the style against the original docstring before any normalization.
    resolved_style = style or _detect_docstring_style(doc)
    if resolved_style == "google":
        doc = _ensure_blank_line_before_google_sections(doc)

    with _suppress_griffe_logging():
        # Griffe runs cleandoc again. A leading newline keeps the already-cleaned first
        # line in its indentation calculation, preserving an initial Args: section's body.
        docstring = Docstring("\n" + doc, lineno=1, parser=resolved_style)
        parsed = docstring.parse()

    description: str | None = next(
        (section.value for section in parsed if section.kind == DocstringSectionKind.text), None
    )

    param_descriptions: dict[str, str] = {
        # Google and NumPy style docstrings write variadic parameters with their
        # stars ("*args:", "**kwargs:") and griffe returns those names verbatim.
        # Strip the stars so lookups by the signature parameter name succeed.
        param.name.lstrip("*"): param.description
        for section in parsed
        if section.kind == DocstringSectionKind.parameters
        for param in section.value
    }

    return FuncDocumentation(
        name=func.__name__,
        description=description,
        param_descriptions=param_descriptions or None,
    )


def _strip_annotated(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    """Returns the underlying annotation and any metadata from typing.Annotated."""

    metadata: tuple[Any, ...] = ()
    ann = annotation

    while get_origin(ann) is Annotated:
        args = get_args(ann)
        if not args:
            break
        ann = args[0]
        metadata = (*metadata, *args[1:])

    return ann, metadata


def _extract_description_from_metadata(metadata: tuple[Any, ...]) -> str | None:
    """Extracts a human readable description from Annotated metadata if present."""

    for item in metadata:
        if isinstance(item, str):
            return item
    return None


def function_schema(
    func: Callable[..., Any],
    docstring_style: DocstringStyle | None = None,
    name_override: str | None = None,
    description_override: str | None = None,
    use_docstring_info: bool = True,
    strict_json_schema: bool = True,
) -> FuncSchema:
    """
    Given a Python function, extracts a `FuncSchema` from it, capturing the name, description,
    parameter descriptions, and other metadata.

    Args:
        func: The function to extract the schema from.
        docstring_style: The style of the docstring to use for parsing. If not provided, we will
            attempt to auto-detect the style.
        name_override: If provided, use this name instead of the function's `__name__`.
        description_override: If provided, use this description instead of the one derived from the
            docstring.
        use_docstring_info: If True, uses the docstring to generate the description and parameter
            descriptions.
        strict_json_schema: Whether the JSON schema is in strict mode. If True, we'll ensure that
            the schema adheres to the "strict" standard the OpenAI API expects. We **strongly**
            recommend setting this to True, as it increases the likelihood of the LLM producing
            correct JSON input.

    Returns:
        A `FuncSchema` object containing the function's name, description, parameter descriptions,
        and other metadata.
    """

    return _build_function_schema(
        func,
        docstring_style,
        name_override,
        description_override,
        use_docstring_info,
        strict_json_schema,
    )


def _alias_paths_overlap(left: list[str | int], right: list[str | int]) -> bool:
    """Return whether one path can select the other path's value or a parent of it."""
    for a, b in zip(left, right, strict=False):
        if a == b:
            continue
        # The first and last positions, for example, coincide in a one-item list.
        if isinstance(a, int) and isinstance(b, int) and (a < 0) != (b < 0):
            continue
        return False
    return True


def _add_independent_alias_names(fields: dict[str, Any]) -> None:
    """Accept the advertised name for a single path without splitting shared inputs."""
    proposals = {}
    for name, (_, field) in fields.items():
        alias = field.validation_alias
        if isinstance(alias, AliasPath):
            # Pydantic advertises the first one-key choice. Keep longer paths
            # first so an existing match still wins over the new name.
            proposals[name] = (
                AliasChoices(name, alias) if len(alias.path) == 1 else AliasChoices(alias, name)
            )
    if not proposals:
        return

    # Compare both sides before applying any change, including proposed names.
    paths = {}
    for name, (_, field) in fields.items():
        alias = proposals.get(name, field.validation_alias)
        paths[name] = (
            alias.convert_to_aliases()
            if isinstance(alias, AliasChoices)
            else [[name if alias is None else alias]]
        )

    for name, choices in proposals.items():
        # A sibling can validate a whole container or select an item within it.
        # Keep the declared binding even when an item is missing.
        if any(
            _alias_paths_overlap(path, other)
            for path in paths[name]
            for sibling, selectors in paths.items()
            if sibling != name
            for other in selectors
        ):
            continue
        ann, field = fields[name]
        fields[name] = (ann, FieldInfo.merge_field_infos(field, validation_alias=choices))


def _build_function_schema(
    func: Callable[..., Any],
    docstring_style: DocstringStyle | None,
    name_override: str | None,
    description_override: str | None,
    use_docstring_info: bool,
    strict_json_schema: bool,
    *,
    validators: dict[str, Any] | None = None,
) -> FuncSchema:
    # 1. Grab docstring info
    if use_docstring_info:
        doc_info = generate_func_documentation(func, docstring_style)
        param_descs = dict(doc_info.param_descriptions or {})
    else:
        doc_info = None
        param_descs = {}

    type_hints_with_extras = get_type_hints(func, include_extras=True)
    type_hints: dict[str, Any] = {}
    annotated_param_descs: dict[str, str] = {}
    param_metadata: dict[str, tuple[Any, ...]] = {}

    for name, annotation in type_hints_with_extras.items():
        if name == "return":
            continue

        stripped_ann, metadata = _strip_annotated(annotation)
        type_hints[name] = stripped_ann
        param_metadata[name] = metadata

        description = _extract_description_from_metadata(metadata)
        if description is not None:
            annotated_param_descs[name] = description

    for name, description in annotated_param_descs.items():
        param_descs.setdefault(name, description)

    # Ensure name_override takes precedence even if docstring info is disabled.
    func_name = name_override or (doc_info.name if doc_info else func.__name__)

    # 2. Inspect function signature and get type hints
    sig = inspect.signature(func)
    params = list(sig.parameters.items())
    takes_context = False
    filtered_params = []

    if params:
        first_name, first_param = params[0]
        # Prefer the evaluated type hint if available
        ann = type_hints.get(first_name, first_param.annotation)
        if ann is not inspect._empty:
            origin = get_origin(ann) or ann
            if origin is RunContextWrapper or origin is ToolContext:
                takes_context = True  # Mark that the function takes context
            else:
                filtered_params.append((first_name, first_param))
        else:
            filtered_params.append((first_name, first_param))

    # For parameters other than the first, raise error if any use RunContextWrapper or ToolContext.
    for name, param in params[1:]:
        ann = type_hints.get(name, param.annotation)
        if ann is not inspect._empty:
            origin = get_origin(ann) or ann
            if origin is RunContextWrapper or origin is ToolContext:
                raise UserError(
                    f"RunContextWrapper/ToolContext param found at non-first position in function"
                    f" {func.__name__}"
                )
        filtered_params.append((name, param))

    # We will collect field definitions for create_model as a dict:
    #   field_name -> (type_annotation, default_value_or_Field(...))
    fields: dict[str, Any] = {}
    model_config = ConfigDict()

    for name, param in filtered_params:
        ann = type_hints.get(name, param.annotation)
        default = param.default

        # If there's no type hint, assume `Any`
        if ann is inspect._empty:
            ann = Any

        # If a docstring param description exists, use it
        field_description = param_descs.get(name, None)

        # Let Pydantic combine all Field entries and retain other Annotated metadata,
        # including constrained type aliases and validators, in its original order.
        field_info_from_annotated = (
            FieldInfo.from_annotation(type_hints_with_extras[name])
            if param_metadata.get(name)
            else None
        )
        value_ann = ann
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            if field_info_from_annotated is not None and field_info_from_annotated.metadata:
                # Constraints apply to each value, not the collected container or its defaults.
                value_ann = Annotated[(ann, *cast(Any, field_info_from_annotated).metadata)]

        # Handle different parameter kinds
        if param.kind == param.VAR_POSITIONAL:
            # e.g. *args: extend positional args
            if get_origin(ann) is tuple:
                # Preserve a homogeneous tuple as the type of each positional argument.
                args_of_tuple = get_args(ann)
                if len(args_of_tuple) == 2 and args_of_tuple[1] is Ellipsis:
                    ann = list[value_ann]  # type: ignore
                # tuple[()] parameterizes an empty tuple and reports no args, while a bare
                # typing.Tuple is unparameterized and carries no element type to reject.
                elif hasattr(ann, "__args__"):
                    raise UserError(
                        f"Variadic parameter `*{name}` in function {func.__name__} is annotated"
                        f" with the fixed-length tuple `{ann}`. A variadic annotation describes"
                        " each positional argument, so use tuple[T, ...] or list[T] instead."
                    )
                else:
                    ann = list[Any]
            else:
                # If user wrote *args: int, treat as List[int]
                ann = list[value_ann]  # type: ignore

            # Default factory to empty list
            fields[name] = (
                ann,
                Field(default_factory=list, description=field_description),
            )

        elif param.kind == param.VAR_KEYWORD:
            if strict_json_schema:
                raise UserError(
                    f"Variadic keyword parameter `**{name}` in function {func.__name__} cannot"
                    " use a strict schema. Set strict_mode=False on the function tool"
                    " (or strict_json_schema=False on function_schema) and pass keyword arguments"
                    f" in the nested `{name}` object, or use explicit parameters for a strict tool."
                )
            # Reject flat keyword arguments instead of silently dropping them before invocation.
            model_config["extra"] = "forbid"
            # **kwargs handling: a ``**kwargs: X`` annotation applies to each keyword *value*
            # (PEP 484), so the collected container is always ``dict[str, X]``. Preserve the full
            # annotation as the value type -- mirroring the variadic-positional handling above,
            # where ``*args: X`` becomes ``list[X]`` (see #4655). A bare ``**kwargs`` has ``ann``
            # set to ``Any`` above, yielding ``dict[str, Any]``.
            ann = dict[str, value_ann]  # type: ignore

            fields[name] = (
                ann,
                Field(default_factory=dict, description=field_description),
            )

        else:
            # Normal parameter
            if field_info_from_annotated is not None:
                merged = FieldInfo.merge_field_infos(
                    field_info_from_annotated,
                    description=field_description or field_info_from_annotated.description,
                )
                if default is not inspect._empty and not isinstance(default, FieldInfo):
                    merged = FieldInfo.merge_field_infos(merged, default=default)
                elif isinstance(default, FieldInfo):
                    merged = FieldInfo.from_annotated_attribute(
                        cast(Any, Annotated[ann, merged]), default
                    )
                    if not any(
                        isinstance(item, FieldInfo) for item in param_metadata.get(name, ())
                    ):
                        # Without an Annotated Field, descriptions retain the same precedence
                        # as a plain annotation with a Field default below.
                        merged = FieldInfo.merge_field_infos(
                            merged, description=field_description or default.description
                        )
                fields[name] = (ann, merged)
            elif default is inspect._empty:
                # Required field
                fields[name] = (
                    ann,
                    Field(..., description=field_description),
                )
            elif isinstance(default, FieldInfo):
                # Parameter with a default value that is a Field(...)
                fields[name] = (
                    ann,
                    FieldInfo.merge_field_infos(
                        default, description=field_description or default.description
                    ),
                )
            else:
                # Parameter with a default value
                fields[name] = (
                    ann,
                    Field(default=default, description=field_description),
                )

    if strict_json_schema:
        _add_independent_alias_names(fields)

    # 3. Dynamically build a Pydantic model
    dynamic_model = create_model(
        f"{func_name}_args",
        __base__=BaseModel,
        __config__=model_config,
        __validators__=validators,
        **fields,
    )

    # 4. Build JSON schema from that model
    json_schema = dynamic_model.model_json_schema()
    if strict_json_schema:
        json_schema = ensure_strict_json_schema(json_schema)

    # 5. Return as a FuncSchema dataclass
    return FuncSchema(
        name=func_name,
        # Ensure description_override takes precedence even if docstring info is disabled.
        description=description_override or (doc_info.description if doc_info else None),
        params_pydantic_model=dynamic_model,
        params_json_schema=json_schema,
        signature=sig,
        takes_context=takes_context,
        strict_json_schema=strict_json_schema,
        return_annotation=type_hints_with_extras.get("return", sig.return_annotation),
    )
