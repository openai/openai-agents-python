# Models

For most agents, start with the default OpenAI provider and the Responses API. Omit `model` to use the [default model](#default-model), or pass a model name to [`Agent`][agents.agent.Agent] to choose one for that agent.

```python
from agents import Agent

assistant = Agent(name="Assistant")
researcher = Agent(name="Researcher", model="gpt-6.2-sol")
```

## Choosing a model setup

| Goal | Where to start |
| --- | --- |
| Set a model for one agent, a run, or your application | [OpenAI models](#openai-models) |
| Connect to another provider | [Non-OpenAI models](#non-openai-models) and [third-party adapters](#third-party-adapters) |
| Use different models for different agents | [Mixing models in one workflow](#mixing-models-in-one-workflow) |
| Reuse a connection across Responses API calls | [Responses WebSocket transport](#responses-websocket-transport) |
| Run subagents on OpenAI infrastructure | [Hosted multi-agent](#hosted-multi-agent-experimental) |
| Tune reasoning or give the model more time to verify its work | [Advanced OpenAI Responses settings](#advanced-openai-responses-settings) and [persistent reasoning](../running_agents.md#persistent-reasoning) |
| Limit how long a model call can take or retry failures | [Model-call timeouts](#model-call-timeouts) and [runner-managed retries](#runner-managed-retries) |

## OpenAI models

By default, the SDK resolves OpenAI model names to [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel], which uses the [Responses API](https://platform.openai.com/docs/api-reference/responses). If your application requires the [Chat Completions API](https://platform.openai.com/docs/api-reference/chat), use [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] or call [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api].

### Default model

With the default OpenAI provider, the SDK checks these settings in order and uses the first setting that has a value.

1. **For the entire run**, `RunConfig.model` overrides the model on every agent in that run.
2. **For one agent**, `Agent.model` sets the model for that agent.
3. **For your application**, `OPENAI_DEFAULT_MODEL` sets the default when neither the run nor the agent specifies a model.

If you leave all three unset, the SDK uses [`gpt-6-luna`](https://developers.openai.com/api/docs/models/gpt-6-luna). With the default Responses settings, the SDK sets `verbosity="low"` and leaves reasoning effort to the API (currently `"medium"`). To keep the model used in SDK 0.30.0, set `OPENAI_DEFAULT_MODEL=gpt-5.6-luna`.

To change the application default, set the environment variable before starting your application.

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

To override an agent's model for a single run, pass a `RunConfig` to `Runner.run()`. In this example, the run uses `gpt-6.2-sol` and the agent keeps its original model for later runs.

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", model="gpt-5.6-luna")

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

If you previously used a saved OpenAI prompt to select a model or configure its settings, set `Agent.model` and `Agent.model_settings` explicitly. Build the instructions and run input in your application code. See [Migrating from saved prompts](../agents.md#prompt-templates).

<a id="gpt-5-models"></a>
<a id="non-gpt-5-models"></a>

### Reasoning and verbosity

Start with the defaults for your chosen model. For example, the SDK sets low text verbosity for [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) and leaves reasoning effort to the API. GPT-6.2 Sol rejects `effort="none"`.

When neither the agent nor the run specifies a model and the default is `gpt-6-luna`, the SDK sets implicit reasoning effort to `"none"` for requests with `temperature`, `top_p` or log probabilities. If you explicitly set `model="gpt-6-luna"`, [set the compatible effort yourself](#mixing-models-in-one-workflow) when using those options. The SDK preserves explicit reasoning settings.

For Chat Completions with GPT-6 Luna and function tools, the OpenAI adapter supplies `reasoning_effort="none"` when you omit the effort. Use the Responses API for tool calls with reasoning enabled.

To reduce reasoning time, try a lower effort supported by the model. Use [`ModelSettings`][agents.model_settings.ModelSettings] to adjust reasoning effort and text verbosity independently.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"),
)
```

Check the [reasoning guide](https://developers.openai.com/api/docs/guides/reasoning) for the effort levels each model and API supports. For more control over how the model reasons across turns, see [reasoning mode and context](#reasoning-mode-and-context).

### ComputerTool model selection

For browser tasks, try [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) to interpret screenshots and choose actions. Set `model="gpt-6.1-terra"` on the agent and register [`ComputerTool`][agents.tool.ComputerTool].

The [built-in default model](#default-model), `gpt-6-luna`, also supports computer use.

The model on the Responses request determines which payload the SDK sends. GPT-6.1 Terra and GPT-6 Luna use the built-in `computer` tool. Explicit `computer-use-preview` requests keep the older `computer_use_preview` payload.

With a registered [`ComputerTool`][agents.tool.ComputerTool], `tool_choice="computer"`, `"computer_use"`, and `"computer_use_preview"` are normalized to the built-in selector that matches the effective request model. If no `ComputerTool` is registered, those strings continue to behave like ordinary function names.

See [Tools](../tools.md#computertool-and-the-responses-computer-tool) for details on computer tool payloads and provider factories.

### Responses-only tool features

The following tool features are supported only with OpenAI Responses models:

-   [`ToolSearchTool`][agents.tool.ToolSearchTool]
-   [`tool_namespace()`][agents.tool.tool_namespace]
-   `@function_tool(defer_loading=True)` and other deferred-loading Responses tool surfaces
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool], `allowed_callers`, and `tool_choice="programmatic_tool_calling"`

These features are rejected on Chat Completions models and on non-Responses backends. When you use deferred-loading tools, add `ToolSearchTool()` to the agent and let the model load tools through `auto` or `required` tool choice instead of forcing bare namespace names or deferred-only function names. See [Hosted tool search](../tools.md#hosted-tool-search) and [Programmatic Tool Calling](../tools.md#programmatic-tool-calling) for setup details and current constraints.

### Regional OpenAI endpoints

The SDK recognizes regional OpenAI hosts such as `eu.api.openai.com` over HTTPS and secure WebSockets. These endpoints are eligible for SDK-generated `prompt_cache_key` values. A custom proxy hostname does not receive an automatically generated key.

For Chat Completions on regional endpoints, the SDK requests streaming usage by default and omits `store` unless you set it explicitly. Only the global `https://api.openai.com` endpoint gets the SDK default of `store=True`.

On both global and regional Chat Completions endpoints, the SDK sends `ModelSettings.max_tokens` as `max_completion_tokens` unless you supply `extra_body` or set `max_completion_tokens` or `prediction` in `extra_args`. Setting `max_tokens` both directly and in `extra_args` raises `TypeError` before the SDK sends the request.

### Responses WebSocket transport

By default, OpenAI Responses API requests use HTTP transport. You can opt in to websocket transport when using the OpenAI Responses provider path.

#### Basic setup

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

This affects OpenAI Responses models that result when the default OpenAI provider resolves a model name (including string model names such as `"gpt-6.2-sol"`).

Transport selection happens when the SDK resolves a model name into a model instance. If you pass a concrete [`Model`][agents.models.interface.Model] object, its transport is already fixed: [`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] uses websocket, [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] uses HTTP, and [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] stays on Chat Completions. If you pass `RunConfig(model_provider=...)`, that provider controls transport selection instead of the global default.

#### Provider or run-level setup

You can also configure websocket transport per provider or per run:

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses_websocket=True,
    # Optional; if omitted, OPENAI_WEBSOCKET_BASE_URL is used when set.
    websocket_base_url="wss://your-proxy.example/v1",
    # Optional low-level websocket keepalive settings.
    responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

Providers that route through the SDK's OpenAI integration also accept optional agent registration config. This is an advanced option for cases where your OpenAI setup expects provider-level registration metadata such as a harness ID.

```python
from agents import (
    Agent,
    OpenAIAgentRegistrationConfig,
    OpenAIProvider,
    RunConfig,
    Runner,
)

provider = OpenAIProvider(
    use_responses_websocket=True,
    agent_registration=OpenAIAgentRegistrationConfig(harness_id="your-harness-id"),
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

#### Advanced routing with `MultiProvider`

If you need prefix-based model routing (for example mixing `openai/...` and `any-llm/...` model names in one run), use [`MultiProvider`][agents.MultiProvider] and set `openai_use_responses_websocket=True` there instead.

`MultiProvider` keeps two historical defaults:

-   `openai/...` is treated as an alias for the OpenAI provider, so `openai/gpt-6.2-sol` is routed as model `gpt-6.2-sol`.
-   Unknown prefixes raise `UserError` instead of being passed through.

When you point the OpenAI provider at an OpenAI-compatible endpoint that expects literal namespaced model IDs, opt into the pass-through behavior explicitly. In websocket-enabled setups, keep `openai_use_responses_websocket=True` on the `MultiProvider` as well:

```python
from agents import Agent, MultiProvider, RunConfig, Runner

provider = MultiProvider(
    openai_base_url="https://openrouter.ai/api/v1",
    openai_api_key="...",
    openai_use_responses_websocket=True,
    openai_prefix_mode="model_id",
    unknown_prefix_mode="model_id",
)

agent = Agent(
    name="Assistant",
    instructions="Be concise.",
    model="openai/gpt-6.2-sol",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

Use `openai_prefix_mode="model_id"` when a backend expects the literal `openai/...` string. Use `unknown_prefix_mode="model_id"` when the backend expects other namespaced model IDs such as `openrouter/openai/gpt-6.2-sol`. These options also work on `MultiProvider` outside websocket transport; this example keeps websocket enabled because it is part of the transport setup described in this section. The same options are also available on [`responses_websocket_session()`][agents.responses_websocket_session].

If you need the same provider-level registration metadata while routing through `MultiProvider`, pass `openai_agent_registration=OpenAIAgentRegistrationConfig(...)` and it will be forwarded to the underlying OpenAI provider.

If you use a custom OpenAI-compatible endpoint or proxy, websocket transport also requires a compatible websocket `/responses` endpoint. In those setups you may need to set `websocket_base_url` explicitly.

#### Notes

-   This is the Responses API over websocket transport, not the [Realtime API](../realtime/guide.md). It does not apply to Chat Completions. It applies to non-OpenAI providers only if they support the Responses websocket `/responses` endpoint.
-   Install the `websockets` package if it is not already available in your environment.
-   You can use [`Runner.run_streamed()`][agents.run.Runner.run_streamed] directly after enabling websocket transport. For multi-turn workflows where you want to reuse the same websocket connection across turns (and nested agent-as-tool calls), the [`responses_websocket_session()`][agents.responses_websocket_session] helper is recommended. See the [Running agents](../running_agents.md) guide and [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py).
-   For long reasoning turns or networks with latency spikes, customize websocket keepalive behavior with `responses_websocket_options`. Increase `ping_timeout` to tolerate delayed pong frames, or set `ping_timeout=None` to disable heartbeat timeouts while keeping pings enabled. Prefer HTTP/SSE transport when reliability is more important than websocket latency.
-   By default the SDK disables the incoming message-size limit (`max_size=None`). For long-lived agent processes behind proxies or in memory-constrained containers, set `responses_websocket_options={"max_size": 8 * 1024 * 1024}` to bound per-message memory usage.
-   The [Responses API WebSocket service](https://developers.openai.com/api/docs/guides/websocket-mode) processes one response at a time on each connection and limits each connection to 60 minutes. Open a new connection after that limit; use multiple connections when you need parallel runs.
-   The service keeps only the most recent response in connection-local memory. A failed `4xx` or `5xx` turn evicts from that memory the response referenced by `previous_response_id`. After reconnecting, a stored response can still be continued when available, but `store=False` and ZDR flows have no persisted fallback. Start a new chain with `previous_response_id=None` and send the full input context, or rebuild that context from locally managed session state.

### Hosted multi-agent (experimental)

With the [Responses API multi-agent beta](https://developers.openai.com/api/docs/guides/responses-multi-agent), a supported model can create and coordinate subagents on OpenAI infrastructure. You still use `Runner` to run the agent, and your application executes the function tools you define.

This integration is experimental and uses the Responses WebSocket transport so local function outputs can be returned to an active hosted agent with `response.inject`. It requires a build of `openai[realtime]` version 2.45.0 or later that exposes `client.beta.responses.connect`. The interface and beta item schemas may change before general availability.

#### Configure the model

Import the model from the experimental module and assign it to an SDK `Agent`:

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

Constructing `OpenAIHostedMultiAgentModel` enables `multi_agent.enabled` and sends the `OpenAI-Beta: responses_multi_agent=v1` WebSocket header. The model uses the default OpenAI client unless `openai_client` is provided. If `max_concurrent_subagents` is omitted, the service default is used.

#### Local function tools

All hosted agents share the model and tools configured for the request. The Responses API decides which hosted agent calls a function. The normal SDK Runner executes the function locally and injects a `function_call_output` with the same call ID into the active WebSocket response, which lets the service resume the original hosted caller. Function execution still passes through the Runner's normal guardrails, hooks, and failure conversion. SDK tool approval interruptions are not supported: any function tool whose `needs_approval` setting is not `False` is rejected before the request is sent.

Use `get_hosted_agent_metadata()` when a tool needs caller-aware logging or authorization:

```python
from typing import Any

from agents.decorators import tool
from agents.extensions.experimental.hosted_multi_agent import get_hosted_agent_metadata
from agents.tool_context import ToolContext


@tool
def lookup_document(ctx: ToolContext[Any], section: str) -> str:
    metadata = get_hosted_agent_metadata(ctx)
    caller = metadata.agent_name if metadata else "unknown"
    print(f"tool caller: {caller}; call ID: {ctx.tool_call_id}")
    return f"Contents for {section}"
```

Hosted agent names are observational metadata, not a local routing mechanism. Route outputs with the call ID supplied by the SDK. For side-effecting tools, use that call ID as an idempotency key and enforce any required authorization in application code before or during tool execution; do not use `needs_approval` with this model. Tool arguments and outputs cross the Responses API boundary.

#### Output and streaming behavior

Only a message attributed to `/root` with phase `final_answer` becomes a normal final message. The experimental adapter filters subagent messages and hosted orchestration records out of the high-level `RunResult`; the SDK never executes those records as local functions.

Raw streaming continues to expose beta Responses events, including hosted output items and `response.inject.created` acknowledgements. The adapter divides one active provider response into SDK-visible logical model turns when a function call is ready, then resumes that same provider response after the Runner produces an output. Use `get_hosted_agent_metadata()` with a raw hosted item or a `ToolContext` to identify the hosted agent to which the item or tool call is attributed.

#### Relationship to SDK orchestration

Hosted multi-agent is separate from SDK handoffs and agents-as-tools:

-   Hosted multi-agent creates subagents on the OpenAI service. Your application does not create or schedule those subagents.
-   SDK handoffs change the active local SDK `Agent`. They are rejected when this experimental model is used because every hosted agent receives the same handoff tools, which would create conflicting ownership.
-   Agents-as-tools remain available, but using them creates nested client-side and server-side orchestration. Evaluate the additional latency, cost, and tool exposure deliberately.

#### Current limitations

The experimental model rejects `reasoning.summary`, `max_tool_calls`, and caller-supplied `multi_agent` or `betas` overrides. The Responses `/compact` endpoint is not supported by the beta, although an explicit `context_management.compact_threshold` may be used because the service automatically compacts each hosted agent context independently.

One `OpenAIHostedMultiAgentModel` instance owns at most one active hosted response at a time. If a run is abandoned while waiting for local function output, call `await model.close()` to release its WebSocket. Restoring an in-flight hosted response in a different process or event loop is not currently supported.

See the [OpenAI Multi-agent guide](https://developers.openai.com/api/docs/guides/tools-multi-agent) for the underlying Responses API beta behavior. See [`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py) for non-streaming and streaming SDK usage.

## Non-OpenAI models

If you need a non-OpenAI provider, start with the SDK's built-in provider integration points. In many setups, this is enough without adding a third-party adapter. Examples for each pattern live in [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/).

### Ways to integrate non-OpenAI providers

| Approach | Use it when | Scope |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | One OpenAI-compatible endpoint should be the default for most or all agents | Global default |
| [`ModelProvider`][agents.models.interface.ModelProvider] | One custom provider should apply to a single run | Per run |
| [`Agent.model`][agents.agent.Agent.model] | Different agents need different providers or concrete model objects | Per agent |
| Third-party adapter | You need provider coverage or routing from an adapter because the built-in paths do not provide it | See [Third-party adapters](#third-party-adapters) |

You can integrate other LLM providers with these built-in paths:

1. [`set_default_openai_client`][agents.set_default_openai_client] is useful in cases where you want to globally use an instance of `AsyncOpenAI` as the LLM client. This is for cases where the LLM provider has an OpenAI compatible API endpoint, and you can set the `base_url` and `api_key`. See a configurable example in [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py).
2. [`ModelProvider`][agents.models.interface.ModelProvider] is at the `Runner.run` level. This lets you say "use a custom model provider for all agents in this run". See a configurable example in [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py).
3. [`Agent.model`][agents.agent.Agent.model] lets you specify the model on a specific Agent instance. This enables you to mix and match different providers for different agents. See a configurable example in [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py).

If your provider accepts [live input](../running_agents.md#send-input-to-an-active-run), [`Model.get_live_input_mode()`][agents.models.interface.Model.get_live_input_mode] tells the runner when to deliver it. The default, `"steer"`, allows the runner to interrupt a request after it checks the tools and conversation settings. Return `"queue"` if canceling a request could leave remote work running. Return `"defer"` while the provider needs other input first, such as a tool result.

In cases where you do not have an API key from `platform.openai.com`, we recommend disabling tracing via `set_tracing_disabled()`, or setting up a [different tracing processor](../tracing.md).

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    In these examples, we use the Chat Completions API/model, because many LLM providers still do not support the Responses API. If your LLM provider does support it, we recommend using Responses.

### Report progress or pause a run

If you implement a custom [`Model`][agents.models.interface.Model], set `end_turn=False` on [`ModelResponse`][agents.items.ModelResponse] to request another turn after a progress message. To pause before the next model call, set `checkpoint_reason` to a reason your app can handle. Only return a checkpoint when you can replay the output and no action awaits execution.

For a stream, validate the terminal event and yield the copy returned by [`Model.with_turn_decision()`][agents.models.interface.Model.with_turn_decision]. The runner uses the adapter's decision. Fields with the same names in the raw event don't control the run.

## Third-party adapters

Reach for a third-party adapter only when the SDK's built-in provider integration points are not enough. If you are using OpenAI models only with this SDK, prefer the built-in [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] path instead of Any-LLM or LiteLLM. Third-party adapters are for cases where you need to combine OpenAI models with non-OpenAI providers, or need provider coverage or routing that only an adapter provides. Adapters add another compatibility layer between the SDK and the upstream model provider, so feature support and request semantics can vary by provider. The SDK currently includes Any-LLM and LiteLLM as best-effort, beta adapter integrations.

### Any-LLM

Any-LLM support is included on a best-effort, beta basis for cases where you need Any-LLM-managed provider coverage or routing.

Depending on the upstream provider path, Any-LLM may use the Responses API, Chat Completions-compatible APIs, or provider-specific compatibility layers.

The Any-LLM adapter requires Python 3.11 or later. On Python 3.10, pip installs the base SDK but skips the dependencies for the `any-llm` extra.

If you need Any-LLM, install `openai-agents[any-llm]`, then start from [`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) or [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py). You can use `any-llm/...` model names with [`MultiProvider`][agents.MultiProvider], instantiate `AnyLLMModel` directly, or use `AnyLLMProvider` at run scope. If you need to pin the model surface explicitly, pass `api="responses"` or `api="chat_completions"` when constructing `AnyLLMModel`.

For the `gemini` provider, the SDK's Any-LLM adapter defaults to Chat Completions because the SDK sends a list of input items and the Gemini Responses adapter expects a string. Explicitly selecting an API still requires provider support for that API and the input format. If you request `api="responses"` and the provider reports no Responses support, the SDK raises `UserError`.

On the Any-LLM Chat Completions path, [`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] remains a nested `extra_body` argument. The Agents SDK does not merge that mapping into Any-LLM's top-level call arguments, so keep provider-specific request-body fields inside the `extra_body` mapping.

Any-LLM remains a third-party adapter layer, so provider dependencies and capability gaps are defined upstream by Any-LLM rather than by the SDK. Usage metrics are propagated automatically when the upstream provider returns them, but streamed Chat Completions backends may require `ModelSettings(include_usage=True)` before they emit usage chunks. Validate the exact provider backend you plan to deploy if you depend on structured outputs, tool calling, usage reporting, or Responses-specific behavior.

### LiteLLM

LiteLLM support is included on a best-effort, beta basis for cases where you need LiteLLM-specific provider coverage or routing.

If you need LiteLLM, install `openai-agents[litellm]`, then start from [`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) or [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py). You can use `litellm/...` model names or instantiate [`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel] directly.

Some providers accessed through the LiteLLM adapter do not populate SDK usage metrics by default. If you need usage reporting, pass `ModelSettings(include_usage=True)` and validate the exact provider backend you plan to deploy if you depend on structured outputs, tool calling, usage reporting, or adapter-specific routing behavior.

If LiteLLM emits Pydantic serializer warnings for response objects, you can opt in to the SDK's compatibility patch before importing the LiteLLM adapter:

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

The patch is disabled by default and is enabled only for `1` or `true` values. It suppresses a specific class of LiteLLM response-serialization warnings by wrapping a private LiteLLM logging helper, so treat it as a targeted workaround rather than a general serialization setting. Because it depends on a private LiteLLM API, validate it again when upgrading LiteLLM and remove the environment variable when the upstream warning no longer occurs.

## Mixing models in one workflow

A triage agent can use a fast model and hand off complex requests to an agent with a more capable model. Set `model` on each agent and leave `RunConfig.model` unset so the runner respects each agent's choice.

If you want to choose the starting model based on the request, see [optional classification with the Decisions API](#decisions-api).

Pass a model name to use the default provider, or set `RunConfig.model_provider` to a [`ModelProvider`][agents.models.interface.ModelProvider] that resolves the names in your workflow. You can also pass a [`Model`][agents.models.interface.Model] instance directly to an agent.

The example below uses both Responses and Chat Completions to show the two ways to specify a model. For most workflows, use the same API across agents. If you mix APIs, check that both support the tools and features your workflow needs.

```python
import asyncio

from agents import Agent, Runner, AsyncOpenAI, OpenAIChatCompletionsModel

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You only speak Spanish.",
    model="gpt-6.2-sol",  # (1)!
)

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model=OpenAIChatCompletionsModel(  # (2)!
        model="gpt-6.2-sol", openai_client=AsyncOpenAI()
    ),
)

triage_agent = Agent(
    name="Triage agent",
    instructions="Handoff to the appropriate agent based on the language of the request.",
    handoffs=[spanish_agent, english_agent],
    model="gpt-6-luna",
)


async def main():
    result = await Runner.run(triage_agent, input="Hola, ¿cómo estás?")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

1.  Sets the name of an OpenAI model directly.
2.  Provides a [`Model`][agents.models.interface.Model] implementation.

You can also tune each agent separately. For example, to use a custom temperature with `gpt-6-luna`, set reasoning effort to `"none"`.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(temperature=0.1, reasoning=Reasoning(effort="none")),
)
```

### Mixing models across providers

Check what each provider supports before passing conversation history and tools between agents. Omit unsupported tools, filter out multimodal inputs for text-only models, and validate the output if a provider cannot enforce a structured output schema.

## Advanced OpenAI Responses settings

### Reasoning mode and context

For difficult tasks, `reasoning.mode="pro"` lets supported models spend more time on an answer. Use `reasoning.context` to control whether the model can use reasoning from earlier turns. Check support for each setting separately. For example, this combination works with GPT-5.6 Sol on the Responses API.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Deep research agent",
    model="gpt-5.6-sol",
    model_settings=ModelSettings(
        reasoning=Reasoning(
            mode="pro",
            effort="max",
            context="all_turns",
        ),
    ),
)
```

Of these three settings, the Chat Completions adapter forwards only `reasoning.effort`. It ignores `mode` and `context` with a warning. To turn that warning into an error, set `strict_feature_validation=True` on the OpenAI provider.

When using `context="all_turns"`, preserve the conversation through `previous_response_id`, a server-side Responses API conversation, or by including prior reasoning items in the next request. For stateless `store=False` calls, request `reasoning.encrypted_content` in the response, then include those reasoning items as input in the next request.

### Reasoning deadlines

Use [persistent reasoning](../running_agents.md#persistent-reasoning) to give the model time to check its work across multiple calls. To control how much reasoning the model uses on a request, set `reasoning.effort` instead. You can't combine the two settings.

Use the standard OpenAI Responses model with a top-level agent. A parent can't resume a checkpoint from an [agent used as a tool](../agents.md#manager-agents-as-tools). Run that agent separately or leave the deadline off the child. A top-level agent with a deadline can still call ordinary tools.

Leave `truncation` unset. The SDK reserves the `clock` namespace for the hosted tool. Persistent reasoning doesn't support Chat Completions, `conversation_id`, `OpenAIConversationsSession`, or [hosted multi-agent](#hosted-multi-agent-experimental). You can use local history or [chain stored responses](../results.md#server-managed-continuation) with `previous_response_id`.

Keep the worker's model, provider and deadline settings consistent on resume. When you stage a renewal alongside an approved tool, the runner resolves the model and checks the OpenAI adapter and deadline settings before running the tool, including when you use a model name or the default. A previous deadline checkpoint alone doesn't guarantee this early check for a model name. See [how to resume an expired deadline](../running_agents.md#resume-in-another-process).

### Common advanced `ModelSettings` options

When you are using the OpenAI Responses API, several request fields already have direct `ModelSettings` fields, so you do not need `extra_args` for them.

- `parallel_tool_calls`: Allow or forbid multiple tool calls in the same turn.
- `truncation`: Set `"auto"` to let the Responses API drop the oldest conversation items instead of failing when context would overflow.
- `store`: Control whether the generated response is stored server-side for later retrieval. This matters for follow-up workflows that rely on response IDs, and for session compaction flows that may need to fall back to local input when `store=False`.
- `context_management`: Configure server-side context handling such as Responses compaction with `compact_threshold`.
- `prompt_cache_retention`: Configure extended retention for earlier model families, for example
  with `"24h"`.
- `prompt_cache_options`: Select implicit or explicit prompt caching. On GPT-5.6 and later models that support explicit caching, you can set the cache TTL to `"30m"`.
- `response_include`: Request richer response payloads such as `web_search_call.action.sources`, `file_search_call.results`, or `reasoning.encrypted_content`.
- `top_logprobs`: To request top-token log probabilities, choose a model that supports disabling reasoning and set `reasoning={"effort": "none"}`. The SDK also adds `message.output_text.logprobs` automatically.
- `retry`: Opt in to runner-managed retry settings for model calls. See [Runner-managed retries](#runner-managed-retries).

```python
from agents import Agent, ModelSettings

research_agent = Agent(
    name="Research agent",
    model="gpt-6.1-terra",
    model_settings=ModelSettings(
        parallel_tool_calls=False,
        truncation="auto",
        store=True,
        context_management=[{"type": "compaction", "compact_threshold": 200000}],
        prompt_cache_options={"mode": "explicit", "ttl": "30m"},
        response_include=["web_search_call.action.sources"],
        reasoning={"effort": "none"},
        top_logprobs=5,
    ),
)
```

With explicit prompt caching, add a breakpoint to the content part that ends the reusable prefix. The same `ModelSettings.prompt_cache_options` field is passed through on Responses and Chat Completions requests, and the Chat Completions converter preserves breakpoints on text, image, audio, and file content parts.

```python
from agents import Runner

result = await Runner.run(
    research_agent,
    [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Reusable background material...",
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                },
                {
                    "type": "input_text",
                    "text": "Analyze the latest question.",
                },
            ],
        }
    ],
)
```

`prompt_cache_retention` remains available for earlier model families that use the legacy
retention control. Do not combine a direct `ModelSettings` field with the same key in
`extra_args`.

When you set `store=False`, the Responses API does not keep that response available for later server-side retrieval. This is useful for stateless or zero-data-retention style flows, but it also means features that would otherwise reuse response IDs need to rely on locally managed state instead. For example, [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] switches its default `"auto"` compaction path to input-based compaction when the last response was not stored. See the [Sessions guide](../sessions/index.md#openai-responses-compaction-sessions).

Server-side compaction is different from [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession]. `context_management=[{"type": "compaction", "compact_threshold": ...}]` is sent with each Responses API request, and the API can emit compaction items as part of the response when the rendered context crosses the threshold. `OpenAIResponsesCompactionSession` calls the standalone `responses.compact` endpoint between turns and rewrites the local session history.

### Passing `extra_args`

Use `extra_args` when you need provider-specific or newer request fields that the SDK does not expose directly at the top level yet.

When you use an OpenAI model, `extra_args` can pass optional parameters to both the Responses API and Chat Completions API (for example, `user` and `service_tier`). For supported models, set `extra_args={"service_tier": "fast"}` to use [Fast mode](https://developers.openai.com/api/docs/guides/fast-mode); `"priority"` remains equivalent. Do not also set the same request field through a direct `ModelSettings` field.

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(
        temperature=0.1,
        reasoning=Reasoning(effort="none"),
        extra_args={"service_tier": "flex", "user": "user_12345"},
    ),
)
```

For [background mode](https://developers.openai.com/api/docs/guides/background), use the Responses API directly. `OpenAIResponsesModel` forwards `extra_args={"background": True}`, but `Runner.run()` doesn't poll for completion. If the API returns `queued` or `in_progress`, the run can return an empty `final_output` while the request is still running.

If you already started a background response and the run returned [`result.last_response_id`][agents.result.RunResultBase.last_response_id], check the response status before submitting another request. With the same `AsyncOpenAI` client, call `await client.responses.retrieve(result.last_response_id)`. Retrieving the response doesn't resume the agent run.

## Model-call timeouts

Set [`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] to a positive number of seconds to bound each model-call attempt. The timeout applies to streaming and non-streaming calls and covers the complete attempt, including transport waits. It does not limit the full agent run, function-tool execution, or retry backoff.

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

If an attempt exceeds the limit, the SDK cancels the attempt and waits for its cleanup to finish before raising [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError]. When runner-managed retries are enabled, the SDK passes the timeout failure to the retry policy with `context.normalized.is_timeout` set to `True`; for example, `retry_policies.network_error()` matches that classification. Each permitted retry receives a new per-attempt timeout. The SDK still applies the normal [replay-safety rules](#safety-boundaries) before retrying.

## Runner-managed retries

To let the runner retry a failed model call, set a policy in `ModelSettings(retry=...)`. The policy applies only at runtime. When a [retry is safe](#safety-boundaries), the runner can repeat that call without rerunning tools from earlier turns.

The [OpenAI Python client](https://github.com/openai/openai-python#retries) also retries some HTTP requests by default, including rate limit errors (429). On the first attempt at a stateless model call, the client can retry before the runner sees the error. These requests do not count toward `ModelRetrySettings.max_retries`.

To give the runner sole control over retries for these errors, set `max_retries=0` on the `AsyncOpenAI` or `AsyncAzureOpenAI` client you pass to the model. The example below uses `retry_policies.retry_after()` to respect the server's requested delay and a backoff for responses without a delay.

On the Responses websocket transport, `retry_policies.provider_suggested()` recognizes pre-response overload frames and code-less `server_error` frames as retry suggestions. This does not enable retries by itself: you still need `ModelRetrySettings`, and the normal replay-safety checks still apply. If any response event has already arrived, the SDK does not replay the request.

```python
from agents import Agent, ModelRetrySettings, ModelSettings, retry_policies

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(
        retry=ModelRetrySettings(
            max_retries=4,
            backoff={
                "initial_delay": 0.5,
                "max_delay": 5.0,
                "multiplier": 2.0,
                "jitter": True,
            },
            policy=retry_policies.any(
                retry_policies.provider_suggested(),
                retry_policies.retry_after(),
                retry_policies.network_error(),
                retry_policies.http_status([408, 409, 429, 500, 502, 503, 504]),
            ),
        )
    ),
)
```

`ModelRetrySettings` has three fields:

<div class="field-table" markdown="1">

| Field | Type | Notes |
| --- | --- | --- |
| `max_retries` | `int | None` | Number of retry attempts allowed after the initial request. |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | Default delay strategy when the policy retries without returning an explicit delay. `backoff.max_delay` caps this computed backoff delay only. It does not cap explicit delays returned by a policy or retry-after hints. |
| `policy` | `RetryPolicy | None` | Callback that decides whether to retry. This field is runtime-only and is not serialized. |

</div>

A retry policy receives a [`RetryPolicyContext`][agents.retry.RetryPolicyContext] with:

- `attempt` and `max_retries` so you can make attempt-aware decisions.
- `stream` so you can branch between streamed and non-streamed behavior.
- `error` for raw inspection.
- `normalized` facts such as `status_code`, `retry_after`, `error_code`, `is_network_error`, `is_timeout`, and `is_abort`.
- `provider_advice` when the underlying model adapter can supply retry guidance.
- `response_started`, `replay_safety`, and `stateful_request` as stable replay-safety facts captured before the policy runs. `replay_safety` is `"safe"`, `"unsafe"`, or `"unknown"`; `stateful_request` is true when the request uses `previous_response_id` or `conversation_id`.

The policy can return either:

- `True` / `False` for a simple retry decision.
- A [`RetryDecision`][agents.retry.RetryDecision] when you want to override the delay, attach a diagnostic reason, or explicitly approve a narrowly scoped unsafe replay.

The SDK exports ready-made helpers on `retry_policies`:

| Helper | Behavior |
| --- | --- |
| `retry_policies.never()` | Always opts out. |
| `retry_policies.provider_suggested()` | Follows provider retry advice when available. |
| `retry_policies.network_error()` | Matches transient transport and timeout failures. |
| `retry_policies.http_status([...])` | Matches selected HTTP status codes. |
| `retry_policies.retry_after()` | Retries only when a retry-after hint is available, using that delay. This helper treats the retry-after value as an explicit policy delay, so `backoff.max_delay` does not cap it. |
| `retry_policies.any(...)` | Retries when any nested policy opts in. |
| `retry_policies.all(...)` | Retries only when every nested policy opts in. |

When you compose policies, `provider_suggested()` is the safest first building block because it preserves provider vetoes and replay-safety approvals when the provider can distinguish them.

### Safety boundaries

Some failures are never retried:

- Abort errors.
- Streamed runs after output has already started in a way that would make replay unsafe.
- Requests with a separate local-side-effect replay veto, including Programmatic Tool Calling requests, unless the provider has independently marked the replay safe.

Provider-marked unsafe failures are also blocked by default. For a non-streaming request without a separate local-side-effect veto, an application can accept the provider-side replay risk by returning `RetryDecision(retry=True, approve_unsafe_replay=True)`. Check `context.response_started`, `context.replay_safety`, and `context.stateful_request` before granting this approval, and grant it only when repeating provider-side work is acceptable. An ordinary `RetryDecision(retry=True)` never bypasses replay protection, and `approve_unsafe_replay=True` cannot authorize streamed retries or local side effects.

Stateful follow-up requests using `previous_response_id` or `conversation_id` fail closed when replay safety is unknown. For those requests, non-provider predicates such as `network_error()` or `http_status([500])` are not enough by themselves. Include a replay-safe approval from the provider, typically via `retry_policies.provider_suggested()`, or explicitly approve a non-streaming failure that the provider marked unsafe as described above.

A request can trigger remote work if it offers a hosted MCP tool or forwards an MCP approval response. The runner blocks retries for these requests when replay safety is unknown. If a Responses WebSocket request times out after the runner sends it, the tool may already have run. A missing result can mean the service is still processing the action or the lookup is out of date.

If the service prevents duplicates with an idempotency key, reuse the same key and action parameters while that guarantee remains valid. Otherwise, retry only after the service confirms that earlier attempts did not perform the action and can no longer do so. See [Recovering after a crash](../human_in_the_loop.md#recovering-after-a-crash).

### Runner and agent merge behavior

`retry` and `retry.backoff` merge field by field. Each non-`None` field in `RunConfig.model_settings` takes precedence over the same field in `Agent.model_settings`. Agent fields remain in effect when the corresponding run-level fields are unset.

- To share a retry policy while keeping per-agent retry limits, set `policy` in `RunConfig.model_settings.retry` and leave its `max_retries` unset. Set `max_retries` on each agent.
- An explicit run-level `max_retries=0` disables runner-managed retries, even if an agent sets a positive retry limit.
- If an agent sets `backoff.initial_delay=0` and `RunConfig` sets only `backoff.max_delay=0.2`, the merged backoff uses both values.
- `policy` is runtime-only, so serialized `ModelSettings` keep `max_retries` and `backoff` but omit the callback itself.

For fuller examples, see [`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) and the [adapter-backed retry example](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py).

## Troubleshooting non-OpenAI providers

### Tracing client error 401

If you get errors related to tracing, this is because traces are uploaded to OpenAI servers, and you don't have an OpenAI API key. You have three options to resolve this:

1. Disable tracing entirely: [`set_tracing_disabled(True)`][agents.set_tracing_disabled].
2. Set an OpenAI key for tracing: [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]. This API key will only be used for uploading traces, and must be from [platform.openai.com](https://platform.openai.com/).
3. Use a non-OpenAI trace processor. See the [tracing docs](../tracing.md#custom-tracing-processors).

### Responses API support

The SDK uses the Responses API by default, but many other LLM providers still do not support it. You may see 404s or similar issues as a result. To resolve, you have two options:

1. Call [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api]. This works if you are setting `OPENAI_API_KEY` and `OPENAI_BASE_URL` via environment vars.
2. Use [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]. There are examples [here](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/).

### Chat Completions compatibility options

When you start a Chat Completions run, omit `conversation_id` and `previous_response_id` and keep `auto_previous_response_id=False`. Otherwise, the runner can send a tool result without the matching call. On resume, these defaults leave the settings saved in `RunState` unchanged.

To [keep history across runs](../running_agents.md#choose-a-memory-strategy), use a session or pass `result.to_input_list()` with the next user message. If you redact data in `call_model_input_filter`, check earlier items each time the runner includes them.

The OpenAI Chat Completions adapter warns when it ignores an explicit conversation ID, response ID, or legacy `prompt` configuration. It also warns when it replaces a tool result that has no text. Set `strict_feature_validation=True` to raise an error in these cases. With `auto_previous_response_id=True` alone, a fresh run has no response ID to validate.

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses=False,
    strict_feature_validation=True,
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

If you use [`MultiProvider`][agents.MultiProvider], pass `openai_strict_feature_validation=True` instead.

The OpenAI Chat Completions API can return audio output, but [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] does not currently convert audio output into Agents SDK run items. If a non-streaming message or streaming delta contains audio output, the adapter raises `AgentsException("Audio is not currently supported")` instead of returning a partial or empty result. Use [Realtime agents](../realtime/guide.md) or [Voice agents](../voice/quickstart.md) for SDK-managed audio workflows.

If a streaming or non-streaming Chat Completions response ends with `finish_reason="length"` before producing assistant text, a tool call, or a refusal, the adapter raises [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError]. The SDK treats this empty result as token- or reasoning-budget exhaustion, not as a content-policy refusal, so model-refusal handlers do not run for it.

Some providers return `finish_reason="content_filter:<reason>"` with no text, refusal, or tool calls. To recognize these responses as refusals, set `recognize_extended_content_filter=True` on `OpenAIChatCompletionsModel`. This also handles a bare `content_filter` with a missing message and applies to streaming, including buffered streams. By default, the adapter synthesizes a refusal only for a bare `content_filter` with an empty message or an empty stream.

To wait for the full arguments before the SDK emits any function calls, set `buffer_streamed_tool_calls=True`. The SDK then emits the calls when the Chat Completions stream ends.

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

For [`MultiProvider`][agents.MultiProvider], use `openai_buffer_streamed_tool_calls=True`.

The SDK uses each tool call's `index` to match argument fragments to the right call. If the provider omits the index, the SDK can combine arguments from different calls. With buffering enabled, it can reject the response instead. If your provider returns complete calls without streaming, use `await Runner.run(agent, prompt)` with the same model.

### Missing tool results on later turns

If a Chat Completions request omits a saved tool result, use `await session.get_items()` to compare the `call_id` values on the `function_call` items. When different calls share an ID across turns, the runner can omit earlier results and send the latest call under the wrong user message.

The provider or gateway should assign a unique ID to each new call in the conversation and keep the original ID when replaying the same call. Updating the provider or gateway leaves existing session history unchanged.

### Structured outputs support

Some model providers don't have support for [structured outputs](https://platform.openai.com/docs/guides/structured-outputs). This sometimes results in an error that looks something like this:

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

This is a shortcoming of some model providers - they support JSON outputs, but don't allow you to specify the `json_schema` to use for the output. We are working on a fix for this, but we suggest relying on providers that do have support for JSON schema output, because otherwise your app will often break because of malformed JSON.

## Decisions API (optional) {#decisions-api}

If your application needs to classify a request before choosing a model, you can call the [OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) separately. For example, the [model router](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/model_router.py) maps a classification to an allowed model name, then passes `agent.clone(model=...)` to the runner. Your application chooses the fallback when the classifier declines to answer.

Decisions does not implement the SDK's `Model` interface. Call `AsyncOpenAI.decisions.create()` directly from your application. The [runnable examples](https://github.com/openai/openai-agents-python/tree/main/examples/decisions) also show how to use the result in two other places.

- **Before the agent starts**, a [blocking input guardrail](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/classify.py) uses `@input_guardrail(run_in_parallel=False)` to check whether a text request is in scope.
- **Before a function tool runs**, a [content review check](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/tool_risk_gate.py) uses `@tool_input_guardrail` to reject a call or a `needs_approval` callback to request human approval.

Configure any custom credentials or base URL on the client you create. `set_default_openai_client()` does not configure a separate `AsyncOpenAI` instance. The examples use `async with AsyncOpenAI() as client` to close the client after use.

### Read answers by name

A Decisions request can contain predicate, choice, and score questions. Look up each answer by question name and check its `type` before reading type-specific fields. For example, this check requires a predicate answer with a probability of at least `0.8`.

```python
from openai import AsyncOpenAI


async def is_support_request(client: AsyncOpenAI, text: str) -> bool:
    decision = await client.decisions.create(
        model="gpt-6-luna",
        input=text,
        questions=[
            {
                "type": "predicate",
                "name": "in_scope",
                "instructions": "Is this a request for help with a software product?",
            }
        ],
    )
    answers = {answer.name: answer for answer in decision.answers}
    answer = answers.get("in_scope")
    if answer is None or answer.type != "predicate":
        return False
    return answer.probability >= 0.8
```

Choose a threshold using labeled examples from your application. A refusal applies to one question. Other questions in the same response can still return answers. This check returns `False` for a refusal or a missing answer and lets API errors propagate.

### Define the integration boundary

- **Routing** applies only to the starting agent. The example does not select models for handoffs or reroute a resumed run. The text-only examples use the input you supply. They do not retrieve server-held history or convert attachments.
- **Content review** checks announcement arguments and simulates publication. Enforce user permissions separately in trusted application code.
- **Conditional approval** uses a callable `needs_approval`. When a decorated function tool with this callback needs argument conversion, defaults, or application-defined validation, the SDK skips the callback and requires manual approval. After explicit approval, the SDK resumes the call without reevaluating the callback. Tool input guardrails can run again before invocation. See [human-in-the-loop](../human_in_the_loop.md) and [tool guardrails](../guardrails.md#tool-guardrails).
- **Usage** for a direct Decisions call is available on the native response. The runner does not automatically include that usage in `RunResult.context_wrapper.usage` or an Agents SDK generation span.
