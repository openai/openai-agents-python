"""Observe correlated function argument fragments without changing model events."""

from collections.abc import Awaitable, Callable
from typing import Any

from openai_agents.codex.hooks import ModelRequest, ToolArgumentsDelta


class _ToolArgumentsObserver:
    def __init__(
        self,
        request: ModelRequest,
        observe: Callable[[ToolArgumentsDelta], Awaitable[None]],
        *,
        chat_completions: bool,
    ) -> None:
        self.request_id = request.request_id
        self.thread_id = request.thread_id
        self.turn_id = request.turn_id
        self.observe = observe
        self.chat_completions = chat_completions
        self.items: dict[str, tuple[str, str, str | None]] = {}

    def _item_id(self, event: dict[str, Any], item_id: str) -> str:
        if not self.chat_completions:
            return item_id
        # The Chat converter uses one placeholder ID for all items. Only its
        # output index is stable per call. Leave the forwarded events untouched.
        index = event.get("output_index")
        if type(index) is not int or index < 0:
            raise ValueError("Chat Completions argument observation requires an output index")
        return f"chat_function_{index}"

    async def __call__(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "response.output_item.added":
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") != "function_call":
                return
            item_id, call_id, name = (item.get(key) for key in ("id", "call_id", "name"))
            namespace = item.get("namespace")
            if (
                not isinstance(item_id, str)
                or not item_id
                or not isinstance(call_id, str)
                or not call_id
                or not isinstance(name, str)
                or not name
            ):
                raise ValueError("Function argument observation requires item, call and tool IDs")
            if namespace is not None and not isinstance(namespace, str):
                raise ValueError("Function argument observation requires a string namespace")
            item_id = self._item_id(event, item_id)
            if item_id in self.items:
                raise ValueError("Function argument observation received a duplicate item ID")
            self.items[item_id] = (call_id, name, namespace)
        elif kind == "response.function_call_arguments.delta":
            item_id, delta = event.get("item_id"), event.get("delta")
            if not isinstance(item_id, str):
                raise ValueError("Function argument fragment has no item ID")
            item_id = self._item_id(event, item_id)
            if item_id not in self.items:
                raise ValueError("Function argument fragment has no matching added item")
            call_id, name, namespace = self.items[item_id]
            if event.get("call_id", call_id) != call_id or not isinstance(delta, str):
                raise ValueError("Function argument fragment does not match its call")
            await self.observe(
                ToolArgumentsDelta(
                    request_id=self.request_id,
                    thread_id=self.thread_id,
                    turn_id=self.turn_id,
                    item_id=item_id,
                    call_id=call_id,
                    name=name,
                    namespace=namespace,
                    delta=delta,
                )
            )
        elif kind == "response.output_item.done":
            item = event.get("item")
            if (
                isinstance(item, dict)
                and item.get("type") == "function_call"
                and isinstance(item.get("id"), str)
            ):
                self.items.pop(self._item_id(event, item["id"]), None)
