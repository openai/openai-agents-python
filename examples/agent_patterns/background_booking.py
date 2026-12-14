"""Confirm a booking before a worker saves it. Run with no API key.

    uv run python examples/agent_patterns/background_booking.py

The dictionaries and list stand in for durable services. In production, persist the approved request before contacting the calendar. Reconcile incomplete requests with the calendar after a crash so confirmed events reach the queue.
"""

import asyncio
from dataclasses import dataclass, field

from agents import (
    Agent,
    FunctionToolResult,
    Model,
    ModelBehaviorError,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    ToolsToFinalOutputResult,
)
from agents.decorators import tool
from agents.testing import ScriptedModel, function_call


@dataclass(frozen=True)
class BookingRequest:
    request_id: str
    calendar_id: str
    slot: str


@dataclass(frozen=True)
class Event:
    id: str
    request: BookingRequest
    confirmed: bool = True


@dataclass
class DemoServices:
    events: dict[str, Event] = field(default_factory=dict)
    pending: dict[str, Event] = field(default_factory=dict)
    jobs: list[Event] = field(default_factory=list)
    bookings: dict[tuple[str, str], Event] = field(default_factory=dict)
    lose_next_ack: bool = False

    async def book_once(self, request: BookingRequest) -> Event:
        # The calendar service must enforce this key atomically across retries.
        event = self.events.get(request.request_id)
        if event is None:
            event = Event(f"event-{len(self.events) + 1}", request)
            self.events[request.request_id] = event
        elif event.request != request:
            raise ValueError("This request ID belongs to a different booking.")
        return event

    async def enqueue(self, event: Event) -> None:
        self.jobs.append(event)
        if self.lose_next_ack:
            self.lose_next_ack = False
            raise TimeoutError("The queue accepted the job, but the acknowledgement was lost.")

    async def save_booking(self, event: Event) -> None:
        # The worker upserts by calendar and event ID so redelivery is harmless.
        self.bookings[event.request.calendar_id, event.id] = event


async def submit_save(services: DemoServices, event: Event) -> None:
    key = event.request.request_id
    services.pending[key] = event
    try:
        await services.enqueue(event)
    except (TimeoutError, ConnectionError):
        # The booking succeeded. Leave the original event pending for a later save attempt.
        return
    services.pending.pop(key, None)


async def run_booking(request: BookingRequest, services: DemoServices, model: Model | str) -> str:
    booking_output: str | None = None

    def finish_booking(
        ctx: RunContextWrapper[BookingRequest], results: list[FunctionToolResult]
    ) -> ToolsToFinalOutputResult:
        nonlocal booking_output
        # These results come from executed function tools, not model-supplied output items.
        booking_output = results[0].output
        return ToolsToFinalOutputResult(is_final_output=True, final_output=booking_output)

    @tool(failure_error_function=None)
    async def book_meeting(ctx: RunContextWrapper[BookingRequest]) -> str:
        """Book the meeting the user already approved."""
        event = await services.book_once(ctx.context)
        if not event.confirmed:
            return "The calendar did not confirm the booking."
        await submit_save(services, event)
        return f"Your meeting is booked for {event.request.slot}."

    agent = Agent[BookingRequest](
        name="Booking agent",
        model=model,
        tools=[book_meeting],
        model_settings=ModelSettings(tool_choice="required", parallel_tool_calls=False),
        tool_use_behavior=finish_booking,
    )
    await Runner.run(
        agent,
        "Book the approved meeting.",
        context=request,
        run_config=RunConfig(tracing_disabled=True),
    )
    if booking_output is None:
        raise ModelBehaviorError("The agent did not call the booking tool.")
    return booking_output


async def main() -> None:
    # The application assigns one ID per approved booking, even across new tool calls.
    request = BookingRequest("request-42", "team", "Friday at noon")
    services = DemoServices(lose_next_ack=True)
    model = ScriptedModel([[function_call("book_meeting", {}, call_id="book")]])
    print(await run_booking(request, services, model))

    # A separate dispatcher retries pending jobs without calling the calendar again.
    for event in list(services.pending.values()):
        await submit_save(services, event)

    # A worker processes both deliveries after the user has the reply.
    for event in services.jobs:
        await services.save_booking(event)
    print(
        f"{len(services.events)} event, {len(services.jobs)} deliveries, {len(services.bookings)} saved row."
    )


if __name__ == "__main__":
    asyncio.run(main())
