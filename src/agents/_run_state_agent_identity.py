"""Stable agent graph identities shared by RunState, tool tracking, and sandbox resume."""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import json
import threading
from collections import Counter, deque
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from openai.types.shared.reasoning import Reasoning

from ._tool_identity import (
    get_function_tool_approval_keys,
    get_function_tool_lookup_key_for_tool,
    get_function_tool_namespace,
    get_function_tool_qualified_name,
)
from ._tool_invocation import tool_invocation_identity_and_scope
from .agent import Agent
from .handoffs import Handoff
from .logger import logger
from .model_settings import ModelSettings
from .sandbox.capabilities.capability import Capability
from .sandbox.session.base_sandbox_session import BaseSandboxSession
from .tool import (
    ApplyPatchTool,
    ComputerTool,
    FunctionTool,
    HostedMCPTool,
    LocalShellTool,
    ShellTool,
)


def _iter_agent_graph(
    initial_agent: Agent[Any], *, include_declared: bool = True, include_agent_tools: bool = True
) -> Iterator[Agent[Any]]:
    """Yield agents reachable from the starting agent in breadth-first order."""
    queue: deque[Agent[Any]] = deque([initial_agent])
    seen_agent_ids: set[int] = set()

    while queue:
        current = queue.popleft()
        current_id = id(current)
        if current_id in seen_agent_ids:
            continue
        seen_agent_ids.add(current_id)
        yield current

        queue.extend(
            target
            for link, target in _agent_links(current, include_declared=include_declared)
            if include_agent_tools or not isinstance(link, FunctionTool)
        )


def _agent_links(
    current: Agent[Any], *, include_declared: bool = True
) -> Iterator[tuple[Any, Agent[Any]]]:
    """Use the same targets for traversal and checkpoint ownership checks."""
    for handoff_item in current.handoffs:
        handoff_agent: Any | None = None
        handoff_agent_name: str | None = None

        if isinstance(handoff_item, Handoff):
            # Custom callbacks can select a target only known at invocation time.
            if include_declared:
                for target in handoff_item.target_agents:
                    yield handoff_item, target
            # Some custom/mocked Handoff subclasses bypass dataclass initialization.
            # Prefer agent_name, then legacy name fallback used in tests.
            candidate_name = getattr(handoff_item, "agent_name", None) or getattr(
                handoff_item, "name", None
            )
            if isinstance(candidate_name, str):
                handoff_agent_name = candidate_name

            handoff_ref = getattr(handoff_item, "_agent_ref", None)
            handoff_agent = handoff_ref() if callable(handoff_ref) else None
            if handoff_agent is None:
                # Backward-compatibility fallback for custom legacy handoff objects that store
                # the target directly on `.agent`. New code should prefer `handoff()` objects.
                legacy_agent = getattr(handoff_item, "agent", None)
                if legacy_agent is not None:
                    handoff_agent = legacy_agent
                    logger.debug(
                        "Using legacy handoff `.agent` fallback while building agent map. "
                        "This compatibility path is not recommended for new code."
                    )
            if handoff_agent_name is None:
                candidate_name = getattr(handoff_agent, "name", None)
                handoff_agent_name = candidate_name if isinstance(candidate_name, str) else None
            if handoff_agent is None or not hasattr(handoff_agent, "handoffs"):
                if handoff_agent_name and not handoff_item.target_agents:
                    logger.debug(
                        "Skipping unresolved handoff target while building agent map: %s",
                        handoff_agent_name,
                    )
                continue
        else:
            # Backward-compatibility fallback for custom legacy handoff wrappers that expose
            # the target directly on `.agent` without inheriting from `Handoff`.
            legacy_agent = getattr(handoff_item, "agent", None)
            if legacy_agent is not None:
                handoff_agent = legacy_agent
                logger.debug(
                    "Using legacy non-`Handoff` `.agent` fallback while building agent map."
                )
            else:
                handoff_agent = handoff_item
            candidate_name = getattr(handoff_agent, "name", None)
            handoff_agent_name = candidate_name if isinstance(candidate_name, str) else None

        if handoff_agent is not None and handoff_agent_name:
            yield handoff_item, cast(Agent[Any], handoff_agent)

    # Include agent-as-tool instances so nested approvals can be restored.
    tools = getattr(current, "tools", None)
    if tools:
        for tool in tools:
            if not getattr(tool, "_is_agent_tool", False):
                continue
            tool_agent = getattr(tool, "_agent_instance", None)
            tool_agent_name = getattr(tool_agent, "name", None)
            if tool_agent is not None and tool_agent_name:
                yield tool, tool_agent


def _skill_owner_routes(
    agents: Mapping[str, Agent[Any]], owners: set[str]
) -> list[tuple[str | None, list[tuple[tuple[str, ...], int]]]] | None:
    """Number the paths to same-name owners by route order, independently of agent ordinals."""
    keys = {id(agent): key for key, agent in agents.items()}
    parents: dict[str, set[str]] = {}
    outgoing: dict[str, dict[tuple[str, ...], set[str]]] = {}
    for key, agent in agents.items():
        for link, target in _agent_links(agent):
            child = keys[id(target)]
            if isinstance(link, FunctionTool):
                lookup = get_function_tool_lookup_key_for_tool(link)
                if lookup is None:
                    return None
                route: tuple[str, ...] = ("tool", *lookup)
            else:
                route = (
                    "handoff",
                    getattr(link, "tool_name", None) or Handoff.default_tool_name(target),
                )
            parents.setdefault(child, set()).add(key)
            outgoing.setdefault(key, {}).setdefault(route, set()).add(child)

    # Keep only ancestors of the owners. Never evaluate enablement callbacks here.
    relevant = set(owners)
    pending = list(owners)
    while pending:
        for parent in parents.get(pending.pop(), set()):
            if parent not in relevant:
                relevant.add(parent)
                pending.append(parent)

    # The identity map starts with the root. Intermediate agents may have tied ordinals.
    root = next(iter(agents))
    positions = {root: 0}
    queue = deque([root])
    paths = []
    while queue:
        current = queue.popleft()
        edges = []
        for route, targets in sorted(outgoing.get(current, {}).items()):
            if targets.isdisjoint(relevant):
                continue
            if len(targets) != 1:
                return None
            child = next(iter(targets))
            if child not in positions:
                positions[child] = len(positions)
                queue.append(child)
            edges.append((route, positions[child]))
        paths.append((current if current in owners else None, edges))
    return paths


def _allocate_unique_agent_identity(agent_name: str, used_identities: set[str]) -> str:
    """Return a deterministic identity key without colliding with literal agent names."""
    candidate = agent_name
    next_index = 1
    while candidate in used_identities:
        next_index += 1
        candidate = f"{agent_name}#{next_index}"
    used_identities.add(candidate)
    return candidate


def _identity_type_name(value: Any) -> str:
    return f"{type(value).__module__}.{type(value).__qualname__}"


def _callable_identity_name(value: Any) -> str:
    module = getattr(value, "__module__", type(value).__module__)
    qualname = getattr(value, "__qualname__", type(value).__qualname__)
    return f"{module}.{qualname}"


def _normalize_identity_value(value: Any) -> Any:
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, bytes | bytearray):
        return {"type": "bytes", "length": len(value)}
    if callable(value):
        return {"callable": _callable_identity_name(value)}
    if dataclasses.is_dataclass(value):
        return {
            "dataclass": _identity_type_name(value),
            "value": _normalize_identity_value(dataclasses.asdict(cast(Any, value))),
        }
    if hasattr(value, "model_dump"):
        try:
            dumped = value.model_dump(exclude_unset=True)
        except TypeError:
            dumped = value.model_dump()
        return {
            "model": _identity_type_name(value),
            "value": _normalize_identity_value(dumped),
        }
    if isinstance(value, Mapping):
        return {
            str(key): _normalize_identity_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [_normalize_identity_value(item) for item in value]

    value_name = getattr(value, "name", None)
    if isinstance(value_name, str):
        return {"type": _identity_type_name(value), "name": value_name}
    return {"type": _identity_type_name(value)}


def _stable_identity_text(value: Any) -> str:
    return json.dumps(
        _normalize_identity_value(value),
        sort_keys=True,
        separators=(",", ":"),
    )


def _tool_identity_signature(tool: Any) -> dict[str, Any]:
    signature: dict[str, Any] = {
        "type": _identity_type_name(tool),
        "name": getattr(tool, "name", None),
    }
    namespace = get_function_tool_namespace(tool)
    if namespace is not None:
        signature["namespace"] = namespace
    qualified_name = get_function_tool_qualified_name(tool)
    if qualified_name is not None:
        signature["qualified_name"] = qualified_name
    if hasattr(tool, "environment"):
        signature["environment"] = _normalize_identity_value(tool.environment)
    if getattr(tool, "_is_agent_tool", False):
        nested_agent = getattr(tool, "_agent_instance", None)
        signature["agent_tool_target"] = getattr(nested_agent, "name", None)
    return signature


_THREADING_LOCK_TYPES = (type(threading.Lock()), type(threading.RLock()))


def _is_capability_runtime_only_value(value: Any) -> bool:
    return isinstance(
        value,
        (
            BaseSandboxSession,
            asyncio.Event,
            asyncio.Lock,
            asyncio.Semaphore,
            asyncio.Condition,
            threading.Event,
            *_THREADING_LOCK_TYPES,
        ),
    )


def _normalize_capability_identity_value(
    value: Any,
    *,
    seen: set[int] | None = None,
) -> Any:
    if seen is None:
        seen = set()

    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, bytes | bytearray):
        return {"type": "bytes", "length": len(value)}
    if callable(value):
        return {"callable": _callable_identity_name(value)}
    if _is_capability_runtime_only_value(value):
        return {"runtime_only": _identity_type_name(value)}
    if isinstance(
        value,
        ApplyPatchTool | ComputerTool | FunctionTool | HostedMCPTool | LocalShellTool | ShellTool,
    ):
        return _tool_identity_signature(value)

    object_id = id(value)
    if object_id in seen:
        return {"recursive": _identity_type_name(value)}

    if dataclasses.is_dataclass(value):
        seen.add(object_id)
        try:
            merged_fields = {
                field.name: getattr(value, field.name) for field in dataclasses.fields(value)
            }
            if hasattr(value, "__dict__"):
                for name, item in vars(value).items():
                    if name.startswith("_") or name in merged_fields:
                        continue
                    merged_fields[name] = item
            return {
                "dataclass": _identity_type_name(value),
                "value": {
                    name: _normalize_capability_identity_value(
                        item,
                        seen=seen,
                    )
                    for name, item in sorted(merged_fields.items())
                },
            }
        finally:
            seen.remove(object_id)

    if isinstance(value, Capability):
        seen.add(object_id)
        try:
            merged_fields = {}
            for name, field_info in value.__class__.model_fields.items():
                if field_info.exclude or name.startswith("_") or name == "session":
                    continue
                merged_fields[name] = getattr(value, name)
            return {
                "capability": _identity_type_name(value),
                "value": {
                    name: _normalize_capability_identity_value(
                        item,
                        seen=seen,
                    )
                    for name, item in sorted(merged_fields.items())
                },
            }
        finally:
            seen.remove(object_id)

    if hasattr(value, "model_dump"):
        seen.add(object_id)
        try:
            try:
                dumped = value.model_dump(mode="json", round_trip=True)
            except TypeError:
                dumped = value.model_dump(mode="json")
            return {
                "model": _identity_type_name(value),
                "value": _normalize_capability_identity_value(dumped, seen=seen),
            }
        finally:
            seen.remove(object_id)

    if isinstance(value, Mapping):
        seen.add(object_id)
        try:
            return {
                str(key): _normalize_capability_identity_value(item, seen=seen)
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            }
        finally:
            seen.remove(object_id)

    if isinstance(value, set | frozenset):
        seen.add(object_id)
        try:
            normalized_items = [
                _normalize_capability_identity_value(item, seen=seen) for item in value
            ]
            return sorted(normalized_items, key=_stable_identity_text)
        finally:
            seen.remove(object_id)

    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        seen.add(object_id)
        try:
            return [_normalize_capability_identity_value(item, seen=seen) for item in value]
        finally:
            seen.remove(object_id)

    if hasattr(value, "__dict__"):
        seen.add(object_id)
        try:
            return {
                "object": _identity_type_name(value),
                "value": {
                    name: _normalize_capability_identity_value(item, seen=seen)
                    for name, item in sorted(vars(value).items())
                    if not name.startswith("_")
                },
            }
        finally:
            seen.remove(object_id)

    value_name = getattr(value, "name", None)
    if isinstance(value_name, str):
        return {"type": _identity_type_name(value), "name": value_name}
    return {"type": _identity_type_name(value)}


def _capability_identity_signature(capability: Any) -> dict[str, Any]:
    return {
        "type": _identity_type_name(capability),
        "value": _normalize_capability_identity_value(capability),
    }


def _handoff_identity_signature(handoff_item: Agent[Any] | Handoff[Any, Any]) -> dict[str, Any]:
    if isinstance(handoff_item, Handoff):
        tool_name = getattr(handoff_item, "tool_name", None)
        if not isinstance(tool_name, str):
            tool_name = getattr(handoff_item, "name", None)
        agent_name = getattr(handoff_item, "agent_name", None)
        return {
            "type": _identity_type_name(handoff_item),
            "tool_name": tool_name,
            "agent_name": agent_name if isinstance(agent_name, str) else None,
            "input_filter": _normalize_identity_value(getattr(handoff_item, "input_filter", None)),
            "nest_handoff_history": getattr(handoff_item, "nest_handoff_history", None),
        }

    return {
        "type": _identity_type_name(handoff_item),
        "agent_name": getattr(handoff_item, "name", None),
    }


def _hook_identity_signature(hooks: Any) -> Any:
    """Keep the legacy type discriminator, without lifecycle instance state."""
    if hooks is None:
        return None
    # Match the normalization categories used by the legacy capability serializer.
    # Keeping their spelling preserves ordering between different hook types.
    if callable(hooks):
        return {"callable": _callable_identity_name(hooks)}
    if dataclasses.is_dataclass(hooks):
        return {"dataclass": _identity_type_name(hooks)}
    if hasattr(hooks, "model_dump"):
        return {"model": _identity_type_name(hooks)}
    return {"object": _identity_type_name(hooks)}


def _model_settings_source(agent: Agent[Any]) -> tuple[bool, tuple[str, ...]]:
    """Track model selection separately from fields the caller left implicit."""
    implicit = agent._implicit_request_fields()
    settings = agent.model_settings
    if not implicit:
        return settings._builtin_reasoning_source() is not None, ()
    builtin = "_agent_builtin_model_defaults" in settings.__dict__
    return builtin, tuple(sorted(implicit))


def _identity_model_settings(agent: Agent[Any]) -> ModelSettings:
    settings = agent.model_settings
    builtin, implicit = _model_settings_source(agent)
    if not builtin:
        return settings

    # Keep the v0.30.0 sort order for SDK defaults without changing inference.
    # Reconstructing ModelSettings would coerce unrelated in-place edits such as 0 to 0.0.
    identity_settings = copy.copy(settings)
    if not implicit or "reasoning" in implicit:
        identity_settings.reasoning = Reasoning(effort="none")
    if "verbosity" in implicit:
        identity_settings.verbosity = "low"
    return identity_settings


def _agent_identity_signature(agent: Agent[Any]) -> str:
    signature: dict[str, Any] = {
        "agent_type": _identity_type_name(agent),
        "handoff_description": getattr(agent, "handoff_description", None),
        "instructions": _normalize_identity_value(getattr(agent, "instructions", None)),
        "prompt": _normalize_identity_value(getattr(agent, "prompt", None)),
        "model": _normalize_identity_value(getattr(agent, "model", None)),
        "model_settings": _normalize_identity_value(_identity_model_settings(agent)),
        "mcp_config": _normalize_capability_identity_value(getattr(agent, "mcp_config", None)),
        "hooks": _hook_identity_signature(agent.hooks),
        "input_guardrails": sorted(
            _stable_identity_text(_normalize_capability_identity_value(guardrail))
            for guardrail in getattr(agent, "input_guardrails", [])
        ),
        "output_guardrails": sorted(
            _stable_identity_text(_normalize_capability_identity_value(guardrail))
            for guardrail in getattr(agent, "output_guardrails", [])
        ),
        "output_type": _normalize_identity_value(getattr(agent, "output_type", None)),
        "tool_use_behavior": _normalize_capability_identity_value(
            getattr(agent, "tool_use_behavior", None)
        ),
        "reset_tool_choice": getattr(agent, "reset_tool_choice", None),
        "tools": sorted(
            _stable_identity_text(_tool_identity_signature(tool))
            for tool in getattr(agent, "tools", [])
        ),
        "handoffs": sorted(
            _stable_identity_text(_handoff_identity_signature(handoff_item))
            for handoff_item in getattr(agent, "handoffs", [])
        ),
        "mcp_servers": sorted(_stable_identity_text(server) for server in agent._all_mcp_servers()),
    }

    if binding := agent._skill_plan.skills:
        if binding.resource_pins:
            signature["skill_resources"] = sorted(binding.resource_pins)
        if binding.scripts:
            signature["skill_scripts"] = sorted(s.script_id for s in binding.scripts)
        if binding.selected:
            signature["selected_skills"] = [s._pin for s in binding.selected]
        signature["skill_tools"] = sorted(tool.name for tool in binding.tools)
        # Only the ordinal derived from this ordering is persisted, never the skill snapshot.
        signature["skills"] = sorted(
            (entry.skill.source, entry.skill.name, entry.skill._pin)
            for entry in agent._skill_plan.registrations
        )

    default_manifest = getattr(agent, "default_manifest", None)
    if default_manifest is not None:
        signature["default_manifest"] = _normalize_capability_identity_value(default_manifest)

    base_instructions = getattr(agent, "base_instructions", None)
    if base_instructions is not None:
        signature["base_instructions"] = _normalize_identity_value(base_instructions)

    capabilities = getattr(agent, "capabilities", None)
    if isinstance(capabilities, Sequence):
        signature["capabilities"] = sorted(
            _stable_identity_text(_capability_identity_signature(capability))
            for capability in capabilities
        )

    return _stable_identity_text(signature)


def _agent_identity_group_key(agent: Agent[Any], *, root_agent: Agent[Any]) -> tuple[int, str]:
    """Group agents by the ordering available to released checkpoints."""
    return (0 if agent is root_agent else 1, _agent_identity_signature(agent))


def _iter_agents_with_duplicate_names(initial_agent: Agent[Any]) -> Iterator[Agent[Any]]:
    # Unique names never need a signature, which may include non-copyable model state.
    agents = list(_iter_agent_graph(initial_agent))
    counts = Counter(agent.name for agent in agents)
    return (agent for agent in agents if counts[agent.name] > 1)


def _agent_identity_groups(
    initial_agent: Agent[Any],
) -> dict[tuple[str, int, str], list[Agent[Any]]]:
    """Group namesakes by the priority and signature used for released ordinals."""
    groups: dict[tuple[str, int, str], list[Agent[Any]]] = {}
    for agent in _iter_agents_with_duplicate_names(initial_agent):
        priority, signature = _agent_identity_group_key(agent, root_agent=initial_agent)
        groups.setdefault((agent.name, priority, signature), []).append(agent)
    return groups


def _get_ambiguous_agent_ids(initial_agent: Agent[Any]) -> set[int]:
    groups = _agent_identity_groups(initial_agent)
    return {id(agent) for group in groups.values() if len(group) > 1 for agent in group}


def _has_legacy_hook_identity_ambiguity(initial_agent: Agent[Any]) -> bool:
    """Whether old ordinal identities could depend on unrecorded hook state."""
    seen_prefixes: set[tuple[str, str]] = set()
    for agent in _iter_agents_with_duplicate_names(initial_agent):
        # Root priority is independent of its signature and always sorts first.
        if agent is initial_agent or agent.hooks is None or callable(agent.hooks):
            continue
        signature = json.loads(_agent_identity_signature(agent))
        # The signature is sorted by JSON field name. Earlier configuration and
        # the hook type precede hook instance state, so they cannot be reordered
        # by changing that state. Later fields cannot provide this guarantee.
        prefix = _stable_identity_text(
            {key: value for key, value in signature.items() if key <= "hooks"}
        )
        key = (agent.name, prefix)
        if key in seen_prefixes:
            return True
        seen_prefixes.add(key)
    return False


def _unresolved_skill_owner(
    initial_agent: Agent[Any], current: Agent[Any], agents: Mapping[str, Agent[Any]]
) -> bool:
    """A resumed tool call uses the active parent's binding, even for a nested approval."""
    if any(current is agent for agent in agents.values()):
        if sum(agent.name == current.name for agent in agents.values()) == 1:
            return False
        if id(current) not in _get_ambiguous_agent_ids(initial_agent):
            return False

    # Inspect all possible owners, including a name fallback to a generated identity.
    candidates = [current]
    candidates.extend(
        agent
        for key, agent in agents.items()
        if agent is not current and current.name in (key, agent.name)
    )
    return any(
        agent._skill_plan.plugins.count or agent._skill_plan.skills
        for candidate in candidates
        for agent in _iter_agent_graph(candidate)
    )


def _has_ambiguous_reasoning_override(
    groups: dict[tuple[str, int, str], list[Agent[Any]]],
) -> bool:
    # A helper override replaced the base Reasoning in v0.30.0 but can retain it today.
    # Nested edits are indistinguishable from retained values, even for the same application.
    uncertain = {
        key: source
        for key, group in groups.items()
        for agent in group
        if (source := agent.model_settings._builtin_reasoning_source()) is not None
        and source.uncertain
    }
    if not uncertain:
        return False

    # Only another reasoning object with the same preceding sort fields can change the ordinal.
    seen: dict[tuple[str, int, str], object | None] = {}
    for group_key, group in groups.items():
        name, priority, text = group_key
        signature = json.loads(text)
        settings = signature["model_settings"]
        fields = settings["value"]
        if fields["reasoning"] is None:
            continue
        settings["value"] = {k: v for k, v in fields.items() if k < "reasoning"}
        prefix = _stable_identity_text(
            {k: v for k, v in signature.items() if k <= "model_settings"}
        )
        key = (name, priority, prefix)
        shared = uncertain.get(group_key)
        if shared is not None and len(group) > 1:
            return True
        # Aliases had the same value even after a nested edit, so later fields still order them.
        if seen.setdefault(key, shared) is not shared:
            return True
    return False


def _model_order_groups(
    groups: dict[tuple[str, int, str], list[Agent[Any]]],
) -> list[set[int]]:
    """Group agents whose saved ordinals may move with the model defaults."""
    # Earlier sort fields and root priority keep their order across changes
    # to the model and its settings. JSON settings carry no source marker.
    buckets: dict[tuple[str, int, str], set[int]] = {}
    for (name, priority, text), group in groups.items():
        prefix = {k: v for k, v in json.loads(text).items() if k < "model"}
        buckets.setdefault((name, priority, _stable_identity_text(prefix)), set()).update(
            id(agent) for agent in group
        )

    return [peers for peers in buckets.values() if len(peers) > 1]


@dataclasses.dataclass
class _HandoffPath:
    transfers: dict[str, tuple[Agent[Any], Agent[Any]]]
    response_agents: list[Agent[Any]]


def _fixed_handoff_path(
    root: Agent[Any], saved: Mapping[str, Any], outputs: Mapping[str, Any], requests: set[str]
) -> _HandoffPath | None:
    """Follow executed transfers in response order, without invoking application callbacks."""
    transfers: dict[str, str] = {}
    response_visits: list[int] = []
    invocations = saved["context"].get("tool_invocations", {})
    for response in saved.get("model_responses", []):
        # A transfer changes the sender only for subsequent responses.
        response_visits.append(len(transfers))
        for call in response.get("output", []):
            if call.get("type") != "function_call":
                continue
            call_id = call["call_id"]
            record = invocations.get(call_id)
            if not record or not record.get("executed"):
                continue
            # The wrapper also records completed calls from earlier runs. A
            # filtered dispatch with no registered output remains incomplete.
            if record.get("completed") and call_id not in outputs and call_id not in requests:
                continue
            identity = tool_invocation_identity_and_scope(call, invocation_role="handoff")
            if identity is None or identity[2] != record["approval_scope"]:
                continue
            if identity[3] != record["fingerprint"]:
                return None
            if call_id in transfers:
                if not record.get("completed"):
                    return None
                continue

            # Only the first handoff executes. An ignored sibling ID may be used on a later turn.
            transfers[call_id] = call["name"]
            break

    if not outputs.keys() <= transfers.keys():
        return None

    # A visit is named by its arrival, the next departure or the current agent.
    # Filters may remove the output, but model responses retain the ordered requests.
    names = {len(transfers): saved["current_agent"]["name"]}
    for index, call_id in enumerate(transfers):
        if call_id in outputs:
            item = outputs[call_id]
            for visit, field in ((index, "source_agent"), (index + 1, "target_agent")):
                name = item[field]["name"]
                if names.setdefault(visit, name) != name:
                    return None
    if names.get(0, root.name) != root.name:
        return None

    sender = root
    path: dict[str, tuple[Agent[Any], Agent[Any]]] = {}
    for index, (call_id, tool_name) in enumerate(transfers.items(), start=1):
        target: Agent[Any] | None = None
        for route in sender.handoffs:
            if isinstance(route, Handoff):
                if route.is_enabled is False or route.tool_name != tool_name:
                    continue
                candidate = route._agent_ref() if route._agent_ref is not None else None
            else:
                if Handoff.default_tool_name(route) != tool_name:
                    continue
                candidate = route
            if not isinstance(candidate, Agent):
                return None
            if index in names and candidate.name != names[index]:
                continue
            # Conditional aliases can agree on a destination without running their predicates.
            if target is not None and candidate is not target:
                return None
            target = candidate
        if target is None:
            return None
        path[call_id] = sender, target
        sender = target
    visits = [root, *(target for _, target in path.values())]
    return _HandoffPath(path, [visits[visit] for visit in response_visits])


def _restore_handoff_identities(
    root: Agent[Any],
    agents: dict[str, Agent[Any]],
    saved: Mapping[str, Any],
    groups: list[set[int]],
) -> tuple[dict[str, str], _HandoffPath | None] | None:
    """Resolve saved owners and translate tracker and sandbox keys to the live graph."""

    def saved_key(ref: Any) -> str:
        return ref if isinstance(ref, str) else ref.get("identity", ref["name"])

    current = saved_key(saved["current_agent"])
    decisions: dict[str, set[str]] = {}
    for entry in saved["context"].get("function_tool_approvals", []):
        decisions.setdefault(saved_key(entry["agent"]), set()).add(entry["tool_key"])
    tracker = saved.get("tool_use_tracker", {})
    candidates: dict[str, set[int]] = {}
    live = {id(agent): key for key, agent in agents.items()}
    # Earlier visits must keep their owners when a later interruption is saved again.
    sandbox = saved.get("sandbox") or {}
    session_keys = set(sandbox.get("sessions_by_agent") or {})
    if isinstance(sandbox_key := sandbox.get("current_agent_key"), str):
        session_keys.add(sandbox_key)
    owners = set(tracker) | decisions.keys() | {current} | session_keys
    for peers in groups:
        keys = {live[peer] for peer in peers}
        candidates.update((key, peers.copy()) for key in keys & owners)
    if not candidates:
        return {}, None

    # An approved handoff commits before input filtering. Its output may move
    # into original_input while the request survives in the paused turn. Skipped
    # duplicates have no local request. Ignored and failed calls have tool results.
    outputs: dict[str, Any] = {}
    requests: set[str] = set()
    results: set[str] = set()
    for history in ("generated_items", "session_items"):
        for item in saved.get(history, []):
            if item.get("type") == "handoff_output_item":
                outputs[item["raw_item"]["call_id"]] = item
            elif item.get("type") == "handoff_call_item":
                requests.add(item["raw_item"]["call_id"])
            elif item.get("type") == "tool_call_output_item":
                results.add(item["raw_item"].get("call_id"))
    path = _fixed_handoff_path(root, saved, outputs, requests - results)
    if path is None:
        return None
    destination = next(reversed(path.transfers.values()))[1] if path.transfers else root
    visited = {id(target) for _, target in path.transfers.values()}
    for saved_owner, choices in candidates.items():
        if saved_owner == current:
            choices.intersection_update({id(destination)})
        elif saved_owner in tracker or saved_owner in session_keys:
            choices.intersection_update(visited)
        # A shared wrapper can retain decisions for agents absent from this run.
        # Only exclude owners whose configured tools are known without discovery.
        if saved_owner in decisions and len(choices) > 1:
            for peer in choices.copy():
                agent = agents[live[peer]]
                if type(agent) is not Agent or agent._all_mcp_servers():
                    continue
                tool_keys = {
                    key
                    for tool in agent._local_tools()
                    if isinstance(tool, FunctionTool)
                    for key in get_function_tool_approval_keys(
                        tool_name=tool.name,
                        tool_namespace=get_function_tool_namespace(tool),
                        tool_lookup_key=get_function_tool_lookup_key_for_tool(tool),
                        allow_bare_name_alias=True,
                    )
                }
                if not decisions[saved_owner] <= tool_keys:
                    choices.remove(peer)

    # A filter that copies an item can lose its suffix. Only explicit identities
    # can bind earlier keys. The final owner comes from the path itself.
    for call_id, item in outputs.items():
        source, target = path.transfers[call_id]
        for field, agent in (("source_agent", source), ("target_agent", target)):
            identity = item[field].get("identity")
            if identity in candidates:
                candidates[identity].intersection_update({id(agent)})

    # Only forced assignments are safe. A proven destination cannot own a
    # second key, even when the other transfer was removed by a history filter.
    renamed: dict[str, str] = {}
    positions = live.copy()
    while candidates:
        key = next((k for k, choices in candidates.items() if len(choices) == 1), None)
        if key is None:
            return None
        owner = candidates.pop(key).pop()
        for choices in candidates.values():
            choices.discard(owner)
        # Swap the displaced entry as well to preserve a one-to-one identity map.
        position = positions[owner]
        positions[id(agents[key])] = position
        agents[key], agents[position] = agents[position], agents[key]
        if key != live[owner]:
            renamed[key] = live[owner]
    return renamed, path


def _has_ambiguous_agent_owners(
    groups: dict[tuple[str, int, str], list[Agent[Any]]],
) -> bool:
    """Whether a checkpoint would rely on an ambiguous owner."""
    for group in groups.values():
        if len(group) == 1:
            continue
        # Released ordinals record neither the source of a default nor the original order.
        # The live graph can break ties by source, but using that order for old data is unsafe.
        source = _model_settings_source(group[0])
        if any(
            (agent.hooks is not None and not callable(agent.hooks))
            or agent._skill_plan.skills is not None
            or _model_settings_source(agent) != source
            for agent in group
        ):
            return True
    return _has_ambiguous_reasoning_override(groups)


def _build_agent_identity_map(
    initial_agent: Agent[Any], *, include_declared: bool = True
) -> dict[str, Agent[Any]]:
    """Build a stable identity map that preserves duplicate agent names."""
    ordered_agents = list(_iter_agent_graph(initial_agent, include_declared=include_declared))
    literal_names = {agent.name for agent in ordered_agents}
    agents_by_name: dict[str, list[Agent[Any]]] = {}
    for agent in ordered_agents:
        agents_by_name.setdefault(agent.name, []).append(agent)

    agent_identity_map: dict[str, Agent[Any]] = {}
    used_identities: set[str] = set()

    for agent_name, group in agents_by_name.items():
        if len(group) > 1:
            # Live tool and sandbox snapshots need stable keys even without a JSON round trip.
            # Python's stable sort preserves traversal order for remaining ties.
            group.sort(
                key=lambda candidate: (
                    _agent_identity_group_key(candidate, root_agent=initial_agent),
                    _model_settings_source(candidate),
                    # The released projection can hide distinct live efforts on helper overlays.
                    _stable_identity_text(candidate.model_settings.reasoning)
                    if candidate.model_settings._builtin_reasoning_source() is not None
                    else "",
                )
            )

        base_agent = group[0]
        used_identities.add(agent_name)
        agent_identity_map[agent_name] = base_agent

        next_index = 2
        for duplicate_agent in group[1:]:
            candidate = f"{agent_name}#{next_index}"
            while candidate in used_identities or candidate in literal_names:
                next_index += 1
                candidate = f"{agent_name}#{next_index}"
            used_identities.add(candidate)
            agent_identity_map[candidate] = duplicate_agent
            next_index += 1

    return agent_identity_map


def _has_declared_targets(agents: Mapping[str, Agent[Any]]) -> bool:
    return any(
        isinstance(route, Handoff) and route.target_agents
        for agent in agents.values()
        for route in agent.handoffs
    )


def _declared_handoff_conflicts(root: Agent[Any], agents: Mapping[str, Agent[Any]]) -> set[int]:
    """Identify new namesakes and owners whose existing keys a declaration displaces."""
    fixed = _build_agent_identity_map(root, include_declared=False)
    fixed_ids = {id(agent) for agent in fixed.values()}
    counts = Counter(agent.name for agent in agents.values())
    conflicts = {
        id(agent)
        for agent in agents.values()
        if id(agent) not in fixed_ids and counts[agent.name] > 1
    }
    # Even an alias can change traversal order, and a literal name can claim a suffix.
    for key, owner in fixed.items():
        if agents.get(key) is not owner:
            conflicts.add(id(owner))
            if key in agents:
                conflicts.add(id(agents[key]))
    return conflicts


def _has_unsafe_declared_handoffs(root: Agent[Any], agents: Mapping[str, Agent[Any]]) -> bool:
    """Check each possible run root before discovery can modify a caller's context."""
    if not _has_declared_targets(agents):
        return False
    if _declared_handoff_conflicts(root, agents):
        return True
    # A parent can reach both destinations through fixed links absent from a child's graph.
    children = {
        id(child): child
        for agent in agents.values()
        for link, child in _agent_links(agent)
        if isinstance(link, FunctionTool)
    }
    for child in children.values():
        if child is root:
            continue
        child_agents = _build_agent_identity_map(child)
        if _has_declared_targets(child_agents) and _declared_handoff_conflicts(child, child_agents):
            return True
    return False


def _build_agent_identity_keys_by_id(initial_agent: Agent[Any]) -> dict[int, str]:
    """Build stable identity keys for the reachable agent graph."""
    return {
        id(agent): identity for identity, agent in _build_agent_identity_map(initial_agent).items()
    }


def _build_agent_map(initial_agent: Agent[Any]) -> dict[str, Agent[Any]]:
    """Build a map of agent names to agents by traversing handoffs.

    Args:
        initial_agent: The starting agent.

    Returns:
        Dictionary mapping agent names to agent instances.
    """
    agent_map: dict[str, Agent[Any]] = {}
    for agent in _iter_agent_graph(initial_agent):
        agent_map.setdefault(agent.name, agent)

    return agent_map
