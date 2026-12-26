"""Synchronous live input for a single event loop."""

from __future__ import annotations

import asyncio

from ..exceptions import UserError
from ._buffer import _RunInputBuffer


class InMemoryRunInputQueue(_RunInputBuffer):
    """Collect live user messages for one active run on the current event loop.

    ``RunInputQueue`` is an alias for this class. All operations are synchronous
    and use process-local memory. Use ``RemoteRunInputQueue`` when producers
    run in a different process, even on the same host.

    Pass the queue as ``RunConfig(input_queue=updates)``. Call ``updates.add_input(text)``
    from another task or a stream handler to queue a follow-up after the initial request.
    Call ``updates.steer(text)`` to interrupt an open request when safe. The runner checks
    new messages with input guardrails before including them in the next request.

    The queue holds up to 64 messages and 64 KiB of UTF-8 text in total. Both methods
    raise ``UserError`` before queuing or interrupting if a limit would be exceeded.
    Live messages awaiting a model response still count while the run is active.
    Limit each sender's rate and message size before forwarding untrusted input.

    A queued message can start another turn after the agent answers. End hooks and
    output guardrails can run more than once. Wait for ``Runner.run()`` to return or
    finish consuming ``result.stream_events()`` before you publish ``result.final_output``
    or close resources the run still needs.

    A local Session write that has started settles before cancellation so a saved
    message doesn't return to the queue. Configure timeouts on the Session client.
    Approvals, explicit stops and turn limits still apply. Unconsumed messages stay
    in this queue. Read ``updates.pending_input`` for a snapshot. Pass the queue
    again on resume or call ``updates.take_pending_input()`` after the run stops
    to remove the unread messages. The queue is local to this process.
    ``RunState`` does not save it, and nested agent tools do not inherit it.

    The runner raises ``UserError`` if a raw request would replace a queued
    message or a tool decision. Remove the ``input`` override for Responses
    or the ``messages`` override for Chat Completions before you retry.
    """

    def add_input(self, text: str) -> None:
        """Queue a user message without interrupting inference or tool execution.

        Call from the run's event loop. Each call adds a separate message, even
        when the text is identical. If the run ends before it can take the
        message, the text stays in ``pending_input``.
        """
        if not isinstance(text, str):
            raise TypeError("Live input must be a string")
        pending = self._messages + [message for message, _ in self._in_flight]
        byte_limit = 64 * 1024
        if (
            len(pending) >= 64
            or len(text) > byte_limit
            or len(text.encode()) + sum(len(message.encode()) for message in pending) > byte_limit
        ):
            raise UserError(
                "Live input is limited to 64 pending messages and 64 KiB of UTF-8 text."
            )
        self._messages.append(text)

    def steer(self, text: str) -> None:
        """Interrupt a replay-safe model request and queue text for the next turn.

        The runner drops unread output and restarts from accepted history. Already
        delivered stream events remain visible. Dispatched requests count toward the
        turn limit and may incur charges even without a reported token count.

        Once the runner accepts a response, its hooks and tools can finish. Steering
        also queues the text without interrupting when replay could repeat remote work,
        including hosted tools, mutable conversations, unstored response chains, saved
        prompts and raw request overrides. Use ``add_input()`` if your provider does
        other work that the runner cannot safely repeat.
        """
        self.add_input(text)
        if self._steering is not None:
            self._steering.set_result(None)
            # Only the request that was in flight should observe this signal.
            self._steering = asyncio.get_running_loop().create_future()

    def take_pending_input(self) -> list[str]:
        """Remove and return all queued messages in the order they arrived.

        If an active run owns the queue, this raises ``UserError`` without removing messages.

        If an input guardrail rejects a follow-up, ``state.clear_pending_input()`` does
        not remove it from the queue. After the run stops, call ``updates.take_pending_input()``.
        Use ``updates.add_input(text)`` to queue the replacement and any messages you
        want to keep before resuming with the same queue.

        If steering interrupted the first request in a stored response chain,
        ``state.pending_input`` may contain the original task. Keep it there when
        you replace the rejected message. The runner can't restore a hosted tool
        approval this way. Review the action again before you authorize it.

        To transfer messages to a paused ``RunState`` instead, call ``state.add_input(text)``
        for each returned string. Keep the list until you save the state.
        """
        if self._steering is not None:
            raise UserError("Cannot take pending input while an active run owns the queue")
        messages = self._messages
        self._messages = []
        return messages


RunInputQueue = InMemoryRunInputQueue
