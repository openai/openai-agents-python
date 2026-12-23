# Common agentic patterns

This folder contains examples of different common patterns for agents.

## Hosted multi-agent (experimental)

The Responses API can coordinate server-hosted GPT-5.6 subagents while the normal SDK Runner executes developer-defined function tools locally. See [`hosted_multi_agent_beta.py`](./hosted_multi_agent_beta.py) for non-streaming and streaming examples using the experimental model module.

## Deterministic flows

A common tactic is to break down a task into a series of smaller steps. Each task can be performed by an agent, and the output of one agent is used as input to the next. For example, if your task was to generate a story, you could break it down into the following steps:

1. Generate an outline
2. Generate the story
3. Generate the ending

Each of these steps can be performed by an agent. The output of one agent is used as input to the next.

See the [`deterministic.py`](./deterministic.py) file for an example of this.

## Handoffs and routing

In [`routing.py`](./routing.py), the triage agent uses the user's first message to choose a language specialist. The handoff makes the specialist the active agent and passes along the conversation history by default. The specialist stays active until another handoff or the end of the run.

Control does not automatically return to the previous agent. The [customer service example](../customer_service/main.py) registers handoffs back to the triage agent. The model decides whether to request a return handoff before the specialist produces final output.

## Agents as tools

Use `Agent.as_tool()` when the original agent should stay in control and receive the specialist's result. For example, a manager can call several translation agents and combine their translations in one answer.

See the [`agents_as_tools.py`](./agents_as_tools.py) file for an example of this. See the [`agents_as_tools_streaming.py`](./agents_as_tools_streaming.py) file for a streaming variant that taps into nested agent events via `on_stream`. See the [`agents_as_tools_structured.py`](./agents_as_tools_structured.py) file for a structured-input variant using `Agent.as_tool()` parameters.

## Answer while a specialist works

With `Agent.as_tool()`, the supervisor waits for the specialist's result. In [background_agents.py](./background_agents.py), the supervisor requests a billing check in its structured reply. The app starts a separate `Runner.run()` with `asyncio.create_task()`. The supervisor can then answer an upgrade question while billing checks a charge. The app waits for playback to finish before it reads out the billing result.

Run `uv run python examples/agent_patterns/background_agents.py` without an API key. The example scripts two questions and simulates playback. In a voice app, wait for the player to finish the audio. The end of the model stream can come earlier. Closing the chat cancels the local task.

## Forcing tool use

In [`forcing_tool_use.py`](./forcing_tool_use.py), the agent must call `get_weather` on the first turn. By default, the SDK resets tool choice after the lookup so the model can answer without another call. Use `-t first_tool` to return the weather data directly or `-t custom` to format it in Python.

## LLM-as-a-judge

In [`llm_as_a_judge.py`](./llm_as_a_judge.py), one agent writes a story outline and a second agent grades it. If the judge asks for changes, the writer uses the feedback in the next draft.

Each round includes one draft and one evaluation. The example stops when the judge approves the outline or after five rounds (three in automated mode). If no outline passes, the example marks the last draft as unapproved.

## Parallelization

Running multiple agents in parallel is a common pattern. This can be useful for both latency (e.g. if you have multiple steps that don't depend on each other) and also for other reasons e.g. generating multiple responses and picking the best one.

See the [`parallelization.py`](./parallelization.py) file for an example of this. It runs a translation agent multiple times in parallel, and then picks the best translation.

## Guardrails

Related to parallelization, you often want to run input guardrails to make sure the inputs to your agents are valid. For example, if you have a customer support agent, you might want to make sure that the user isn't trying to ask for help with a math problem.

You can definitely do this without any special Agents SDK features by using parallelization, but we support a special guardrail primitive. Guardrails can have a "tripwire" - if the tripwire is triggered, the agent execution will immediately stop and an `InputGuardrailTripwireTriggered` or `OutputGuardrailTripwireTriggered` exception will be raised.

This is really useful for latency: for example, you might have a very fast model that runs the guardrail and a slow model that runs the actual agent. You wouldn't want to wait for the slow model to finish, so guardrails let you quickly reject invalid inputs.

See the [`input_guardrails.py`](./input_guardrails.py) and [`output_guardrails.py`](./output_guardrails.py) files for examples.

## Human in the loop

You can pause runs for manual approval before executing sensitive tools. This is useful for operations like sending money, deleting data, or running destructive commands.

See [`human_in_the_loop.py`](./human_in_the_loop.py) for the base approval flow and [`human_in_the_loop_custom_rejection.py`](./human_in_the_loop_custom_rejection.py) for run-level tool error formatting when approvals are rejected.

See [`human_in_the_loop_server.py`](./human_in_the_loop_server.py) for a server-owned snapshot with owner-checked, single-use approval submissions. Its CLI simulates an authenticated client; HTTP authentication and shared production storage are application responsibilities. Never deserialize an unverified client-supplied `RunState` to collect approvals.
