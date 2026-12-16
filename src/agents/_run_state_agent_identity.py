"""Stable agent graph identities shared by RunState, tool tracking, and sandbox resume."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import threading
from collections import Counter, deque
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, cast

from ._tool_identity import (
    get_function_tool_lookup_key_for_tool,
    get_function_tool_namespace,
    get_function_tool_qualified_name,
)
from .agent import Agent
from .handoffs import Handoff
from .logger import logger
from .sandbox.capabilities.capability import Capability
from .sandbox.config import MemoryGenerateConfig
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
    initial_agent: Agent[Any], *, edges: dict[int, dict[int, set[str]]] | None = None
) -> Iterator[Agent[Any]]:
    """Yield agents reachable from the starting agent in breadth-first order."""
    queue: deque[Agent[Any]] = deque([initial_agent])
    seen_agent_ids: set[int] = set()

    def remember(parent: Agent[Any], child: Agent[Any], edge: object) -> None:
        if edges is not None:
            aliases = edges.setdefault(id(parent), {}).setdefault(id(child), set())
            aliases.add(_stable_identity_text((parent.name, edge)))

    while queue:
        current = queue.popleft()
        current_id = id(current)
        if current_id in seen_agent_ids:
            continue
        seen_agent_ids.add(current_id)
        yield current

        for handoff_item in current.handoffs:
            handoff_agent: Any | None = None
            handoff_agent_name: str | None = None

            if isinstance(handoff_item, Handoff):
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
                    if handoff_agent_name:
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
                if edges is not None:
                    remember(
                        current,
                        handoff_agent,
                        (
                            "handoff",
                            getattr(handoff_item, "tool_name", None)
                            or Handoff.default_tool_name(handoff_agent),
                        ),
                    )
                queue.append(cast(Agent[Any], handoff_agent))

        # Include agent-as-tool instances so nested approvals can be restored.
        tools = getattr(current, "tools", None)
        if tools:
            for tool in tools:
                if not getattr(tool, "_is_agent_tool", False):
                    continue
                tool_agent = getattr(tool, "_agent_instance", None)
                tool_agent_name = getattr(tool_agent, "name", None)
                if tool_agent is not None and tool_agent_name:
                    if edges is not None:
                        remember(
                            current,
                            tool_agent,
                            (
                                "tool",
                                get_function_tool_lookup_key_for_tool(tool) or tool.name,
                            ),
                        )
                    queue.append(tool_agent)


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


def _agent_identity_signature(agent: Agent[Any]) -> str:
    signature: dict[str, Any] = {
        "agent_type": _identity_type_name(agent),
        "handoff_description": getattr(agent, "handoff_description", None),
        "instructions": _normalize_identity_value(getattr(agent, "instructions", None)),
        "prompt": _normalize_identity_value(getattr(agent, "prompt", None)),
        "model": _normalize_identity_value(getattr(agent, "model", None)),
        "model_settings": _normalize_identity_value(getattr(agent, "model_settings", None)),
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
        "mcp_servers": sorted(
            _stable_identity_text(server) for server in getattr(agent, "mcp_servers", [])
        ),
    }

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


def _agent_identity_sort_key(
    agent: Agent[Any],
    *,
    root_agent: Agent[Any],
    original_index: int,
) -> tuple[int, str, int]:
    return (
        0 if agent is root_agent else 1,
        _agent_identity_signature(agent),
        original_index,
    )


def _iter_agents_with_duplicate_names(initial_agent: Agent[Any]) -> Iterator[Agent[Any]]:
    # Unique names never need a signature, which may include non-copyable model state.
    agents = list(_iter_agent_graph(initial_agent))
    counts = Counter(agent.name for agent in agents)
    return (agent for agent in agents if counts[agent.name] > 1)


def _get_ambiguous_agent_ids(
    initial_agent: Agent[Any], inherited: Mapping[str, Agent[Any]] | None = None
) -> set[int]:
    """Find owners distinguishable only by graph traversal order."""
    groups: dict[tuple[str, int, str], list[int]] = {}
    for agent in _iter_agents_with_duplicate_names(initial_agent):
        priority, signature, _ = _agent_identity_sort_key(
            agent, root_agent=initial_agent, original_index=0
        )
        groups.setdefault((agent.name, priority, signature), []).append(id(agent))
    ambiguous = {agent_id for group in groups.values() if len(group) > 1 for agent_id in group}
    if ambiguous:
        # A validated route does not depend on the traversal tie-breaker.
        for key, agent in _build_agent_identity_map(initial_agent, inherited=inherited).items():
            if key.startswith(f"{agent.name}#memory-v1:"):
                ambiguous.discard(id(agent))
    return ambiguous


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


def _has_ambiguous_hook_identities(
    initial_agent: Agent[Any], inherited: Mapping[str, Agent[Any]] | None = None
) -> bool:
    """Whether removing hook state leaves an owner dependent on traversal order."""
    ambiguous = _get_ambiguous_agent_ids(initial_agent, inherited)
    return any(
        id(agent) in ambiguous and agent.hooks is not None and not callable(agent.hooks)
        for agent in _iter_agent_graph(initial_agent)
    )


def _root_is_nested_worker(root: Agent[Any], workers: set[int]) -> bool:
    """Can an agent tool see both memory workers below its own root?"""
    # A return path to the outer root also reaches all its peers. Walk
    # from every other agent tool in one pass, including disabled aliases.
    edges: dict[int, dict[int, set[str]]] = {}
    pending = [
        id(child)
        for owner in _iter_agent_graph(root, edges=edges)
        for tool in getattr(owner, "tools", ()) or ()
        if getattr(tool, "_is_agent_tool", False)
        and (child := getattr(tool, "_agent_instance", None)) is not None
        and id(child) not in workers
    ]
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if node == id(root):
            return True
        if node not in seen:
            seen.add(node)
            pending.extend(edges.get(node, {}))
    return False


def _memory_workers(group: list[Agent[Any]], root: Agent[Any]) -> list[Agent[Any]]:
    """Protect workers that can exchange positions in this run or an agent tool."""
    if len(group) < 2:
        return []
    workers = {
        id(agent)
        for agent in group
        if any(
            isinstance(getattr(cap, "generate", None), MemoryGenerateConfig)
            for cap in getattr(agent, "capabilities", ()) or ()
        )
    }
    if len(workers) < 2:
        return []
    # The root has a fixed ordinal unless a nested run can also select
    # it as a peer. Protect that run's enclosing registration and session.
    if len(workers) == 2 and id(root) in workers and not _root_is_nested_worker(root, workers):
        return []
    # Give every peer an explicit key. Otherwise a missing identity can fall back
    # to an unrelated sibling that still owns the bare name.
    return group


def _memory_checkpoint_keys(agents: Mapping[str, Agent[Any]], root: Agent[Any]) -> list[str] | None:
    """Require unique routes before saving or restoring a duplicate memory worker."""
    groups: dict[str, list[Agent[Any]]] = {}
    for agent in agents.values():
        groups.setdefault(agent.name, []).append(agent)
    # A child can have competing gateways to one locally unique worker.
    # Their roles came from the enclosing graph, which also owns the peer.
    keys = [key for key, agent in agents.items() if key.startswith(f"{agent.name}#memory-v1:")]
    if keys:
        return sorted(keys)
    return None if any(_memory_workers(group, root) for group in groups.values()) else []


def _memory_session_keys(
    sandbox: object, keys: list[str], agents: Mapping[str, Agent[Any]]
) -> list[str] | None:
    """Validate retained sessions independently of the next agent after a handoff."""
    if sandbox is None or not keys:
        return []
    if not isinstance(sandbox, dict):
        return None
    entries = sandbox.get("sessions_by_agent")
    summary = sandbox.get("current_agent_key")
    if not isinstance(entries, dict) or not isinstance(summary, str):
        return None
    retained = entries.get(summary)
    if not isinstance(retained, dict) or retained.get("agent_name") != sandbox.get(
        "current_agent_name"
    ):
        return None

    owners = {key: agents[key].name for key in keys}
    names = set(owners.values())
    result = []
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            return None
        name = entry.get("agent_name")
        if (
            key not in owners
            and "agent_key" not in entry
            and not (isinstance(name, str) and name in names)
        ):
            continue
        if (
            key not in owners
            or entry.get("agent_key") != key
            or name != owners[key]
            or not isinstance(entry.get("session_state"), dict)
        ):
            return None
        result.append(key)
    return sorted(result)


def _memory_worker_routes(
    agents: list[Agent[Any]], edges: dict[int, dict[int, set[str]]], workers: set[int]
) -> dict[int, str]:
    """Bind workers to declared aliases without evaluating dynamic handoff predicates."""
    root = id(agents[0])
    by_id = {id(agent): agent for agent in agents}
    names = {id(agent): agent.name for agent in agents}
    incoming: dict[int, list[tuple[int, list[str]]]] = {}
    for parent, targets in edges.items():
        for child, aliases in targets.items():
            # A delegate can return to the root with its own sandbox.
            # The visited set terminates cycles and the root has a unique role.
            incoming.setdefault(child, []).append((parent, sorted(aliases)))

    # Session fallback uses an agent's bare name. Include same-name peers of
    # parents so no such fallback can claim another owner's retained session.
    peers: dict[str, set[int]] = {}
    for node, name in names.items():
        peers.setdefault(name, set()).add(node)
    parents = deque(workers)
    relevant = set(workers)
    while parents:
        node = parents.popleft()
        adjacent = peers.pop(names[node], set())
        adjacent.update(parent for parent, _ in incoming.get(node, []))
        # An approved agent tool may delegate to an ordinary agent. Its
        # recipient needs a stable route too, even without a memory capability.
        for tool in by_id[node].tools:
            target = getattr(tool, "_agent_instance", None)
            if id(target) in by_id:
                adjacent.add(id(target))
        for owner in adjacent - relevant:
            relevant.add(owner)
            parents.append(owner)

    # Refine equal names by incoming and outgoing routes, including longer paths hidden
    # by disabled shortcuts. Keeping the previous group prevents merges, so
    # each pass splits a group or stops, even on cyclic graphs.
    groups = dict.fromkeys(relevant, 0)
    descriptions: dict[int, str] = {}
    count = 1
    while True:
        roles = {}
        for node in groups:
            sources = sorted((groups[parent], labels) for parent, labels in incoming.get(node, []))
            children = sorted(
                (groups[child], sorted(aliases))
                for child, aliases in edges.get(node, {}).items()
                if child in groups
            )
            roles[node] = json.dumps(
                (
                    names[node],
                    node == root,
                    groups[node],
                    sources,
                    children,
                    descriptions.get(node),
                ),
                separators=(",", ":"),
            )
        table = sorted(set(roles.values()))
        if len(table) == count and len(table) < len(roles) and not descriptions:
            # An ordinary handoff can distinguish two dispatchers several
            # hops downstream. Expand refinement only on a tie. Descendants
            # can supply evidence without requiring their own unique keys.
            if len(groups) < len(names):
                groups = dict.fromkeys(names, 0)
                count = 1
                continue
            # Enabled flags can swap between saves. For equal routes, use only
            # independent, model-free descriptions as a final tie-breaker. Keep
            # the text out of the checkpoint and reject any remaining tie.
            counts = dict.fromkeys(table, 0)
            for role in roles.values():
                counts[role] += 1
            for agent in agents:
                node = id(agent)
                if node in roles and counts[roles[node]] > 1:
                    description = _stable_identity_text(
                        [
                            _identity_type_name(agent),
                            agent.handoff_description,
                            # Outgoing aliases may distinguish parents even when
                            # their destinations need no protected identity.
                            sorted(
                                (names[child], sorted(aliases))
                                for child, aliases in edges.get(node, {}).items()
                                if child in names
                            ),
                            sorted(
                                get_function_tool_lookup_key_for_tool(tool) or tool.name
                                for tool in agent.tools
                                if isinstance(tool, FunctionTool)
                            ),
                            _normalize_identity_value(agent.instructions),
                            _normalize_identity_value(getattr(agent, "base_instructions", None)),
                        ]
                    )
                    descriptions[node] = hashlib.sha256(description.encode()).hexdigest()
            continue
        if len(table) == count:
            # Group numbers are meaningful only for this exact declared graph.
            digest = hashlib.sha256(json.dumps(table).encode()).hexdigest()
            return {node: f"{digest}:{roles[node]}" for node in relevant}
        ids = {role: index for index, role in enumerate(table)}
        groups = {node: ids[role] for node, role in roles.items()}
        count = len(table)


def _build_agent_identity_map(
    initial_agent: Agent[Any],
    *,
    memory_only: bool = False,
    inherited: Mapping[str, Agent[Any]] | None = None,
) -> dict[str, Agent[Any]]:
    """Build a stable identity map that preserves duplicate agent names."""
    edges: dict[int, dict[int, set[str]]] = {}
    ordered_agents = list(_iter_agent_graph(initial_agent, edges=edges))
    original_indices = {id(agent): index for index, agent in enumerate(ordered_agents)}
    literal_names = {agent.name for agent in ordered_agents}
    agents_by_name: dict[str, list[Agent[Any]]] = {}
    for agent in ordered_agents:
        agents_by_name.setdefault(agent.name, []).append(agent)

    agent_identity_map: dict[str, Agent[Any]] = {}
    used_identities: set[str] = set()

    protected = {
        id(worker)
        for group in agents_by_name.values()
        for worker in _memory_workers(group, initial_agent)
    }
    inherited_routes = {
        id(agent): key.removeprefix(f"{agent.name}#memory-v1:")
        for key, agent in (inherited or {}).items()
        if key.startswith(f"{agent.name}#memory-v1:")
        and id(agent) in original_indices
        and len(agents_by_name[agent.name]) > 1
    }
    if memory_only and not protected and not inherited_routes:
        return {}
    routes = _memory_worker_routes(ordered_agents, edges, protected) if protected else {}
    # Preserve the enclosing route for duplicate owners whose peers are
    # outside this child. A shared target does not imply a shared session.
    if not protected or routes:
        routes = {**inherited_routes, **routes}
    # A same-name parent can own the approval for a worker exposed as a tool.
    # Assign all affected owners atomically, so an ambiguous parent also blocks
    # the save even when the leaf workers themselves have distinct routes.
    owners = [
        agent
        for agent in ordered_agents
        if len(agents_by_name[agent.name]) > 1 and id(agent) in routes
    ]
    roles = {f"{agent.name}#memory-v1:{routes[id(agent)]}": agent for agent in owners}
    if len(roles) == len(owners) and not literal_names.intersection(roles):
        agent_identity_map.update(roles)
        used_identities.update(roles)
        assigned = {id(agent) for agent in owners}
    else:
        assigned = set()
    for agent_name, group in agents_by_name.items():
        if assigned:
            group = [agent for agent in group if id(agent) not in assigned]
            if not group:
                continue
        if len(group) > 1:
            group.sort(
                key=lambda candidate: _agent_identity_sort_key(
                    candidate,
                    root_agent=initial_agent,
                    original_index=original_indices[id(candidate)],
                ),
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


def _build_agent_identity_keys_by_id(
    initial_agent: Agent[Any], inherited: Mapping[str, Agent[Any]] | None = None
) -> dict[int, str]:
    """Build stable identity keys for the reachable agent graph."""
    return {
        id(agent): identity
        for identity, agent in _build_agent_identity_map(initial_agent, inherited=inherited).items()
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
