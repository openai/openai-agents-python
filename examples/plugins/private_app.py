"""Check assistant messages and refusals before printing any results."""

import json
from contextlib import closing

from demo_redact import redact_assistant
from fixtures import CHUNKS, SECRET, local_recorder, synthetic_client

from agents import (
    Agent,
    ModelRefusalError,
    OpenAIChatCompletionsModel,
    RunConfig,
    RunErrorHandlerResult,
    Runner,
    SQLiteSession,
)

EXPECTED = "Ticket: [redacted]. Ready."


def check_payload(payload):
    serialized = json.dumps(payload)
    assert all(value not in serialized for value in [SECRET, *CHUNKS])


async def run_case(field, plugin):
    recorder = local_recorder()
    requests = []
    refusals = []

    def handle_refusal(data):
        assert isinstance(data.error, ModelRefusalError)
        check_payload([str(data.error), data.run_data.history, data.run_data.output])
        refusals.append(data.error.refusal)
        # Preserve the actual refusal in SQLite without adding a second message.
        return RunErrorHandlerResult(data.error.refusal, include_in_history=False)

    raw = []
    messages = []
    events = []
    config = RunConfig(plugins=[plugin])
    async with synthetic_client(requests, assistant_field=field) as client:
        agent = Agent(name="Support", model=OpenAIChatCompletionsModel("synthetic", client))
        with closing(SQLiteSession("synthetic")) as session:
            result = Runner.run_streamed(
                agent,
                "status",
                session=session,
                run_config=config,
                error_handlers={"model_refusal": handle_refusal},
            )
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    events.append(event.data.type)
                    raw.append(event.data.model_dump(mode="json"))
                elif event.type == "run_item_stream_event":
                    events.append(event.name)
                    messages.append(event.item.raw_item.model_dump(mode="json"))
                else:
                    assert event.type == "agent_updated_stream_event"
                    assert event.new_agent.name == agent.name
                    events.append(event.type)
            stored = await session.get_items()

    kind, key = ("refusal", "refusal") if field == "refusal" else ("output_text", "text")
    assert len(requests) == 1 and requests[0]["stream"]
    assert events == [
        "agent_updated_stream_event",
        f"response.{kind}.delta",
        "response.completed",
        "message_output_created",
    ]
    delta, completed = raw
    (response,) = result.raw_responses
    output = [item.model_dump(mode="json") for item in response.output]
    items = [item.raw_item.model_dump(mode="json") for item in result.new_items]
    assert output == completed["response"]["output"] == messages == items
    assert len(output) == 1 and len(output[0]["content"]) == 1
    part = output[0]["content"][0]
    assert part["type"] == kind
    assert stored == result.to_input_list() and len(stored) == 2
    (saved,) = stored[1]["content"]
    assert stored[1]["role"] == "assistant" and saved["type"] == kind
    assert delta["delta"] == result.final_output == part[key] == saved[key] == EXPECTED
    assert refusals == ([EXPECTED] if field == "refusal" else [])

    spans = [record["span_data"] for record in recorder.records if "span_data" in record]
    (generation,) = [span for span in spans if span["type"] == "generation"]
    assert generation["model"] == "synthetic"
    assert generation["input"] is None and generation["output"] is None
    check_payload([raw, messages, output, items, stored, recorder.records])
    return {
        "events": events,
        "client": delta["delta"],
        "completed": completed["response"]["output"][0]["content"],
        "app": result.final_output,
        "refusals": refusals,
        "store": saved,
        "trace_include_sensitive_data": config.trace_include_sensitive_data,
        "trace": {key: generation[key] for key in ("type", "model", "input", "output")},
    }


async def main():
    assert SECRET in "".join(CHUNKS) and all(SECRET not in chunk for chunk in CHUNKS)
    plugin = redact_assistant(SECRET)
    proof = {
        "plugin": f"{plugin.name}@{plugin.version}",
        "provider_chunks_per_message": len(CHUNKS),
        "text": await run_case("content", plugin),
        "refusal": await run_case("refusal", plugin),
    }
    check_payload(proof)
    print(json.dumps(proof, indent=2))
