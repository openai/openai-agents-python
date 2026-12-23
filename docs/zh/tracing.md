---
search:
  exclude: true
---
# 追踪

Agents SDK内置追踪功能，可全面记录智能体运行期间发生的事件，包括LLM生成、工具调用、任务转移、安全防护措施，甚至自定义事件。通过[追踪仪表板](https://platform.openai.com/traces)，你可以在开发和生产环境中调试、可视化和监控工作流。

!!!note

    追踪默认启用。常见的禁用方式有三种：

    1. 设置环境变量 `OPENAI_AGENTS_DISABLE_TRACING=1`，在全局禁用追踪
    2. 在代码中使用 [`set_tracing_disabled(True)`][agents.set_tracing_disabled]，在全局禁用追踪
    3. 将 [`agents.run.RunConfig.tracing_disabled`][] 设为 `True`，仅对单次运行禁用追踪

***在零数据保留（ZDR）政策下使用OpenAI API的组织无法使用追踪功能。***

## 追踪记录与跨度 {#traces-and-spans}

- **追踪记录**表示工作流中一次端到端的操作。每条追踪记录由多个跨度组成，具有以下属性：
    - `workflow_name`：工作流或应用的逻辑名称，例如“代码生成”或“客户服务”。
    - `trace_id`：追踪记录的唯一 ID。如果未传入，系统会自动生成。必须采用 `trace_<32_alphanumeric>` 格式。
    - `group_id`：可选的分组 ID，用于关联同一对话中的多条追踪记录。例如，可以使用聊天会话 ID。
    - `disabled`：如果为 True，则不记录此追踪。
    - `metadata`：追踪记录的可选元数据。
- **跨度**表示有开始时间和结束时间的操作。跨度包含：
    - `started_at` 和 `ended_at` 时间戳。
    - `trace_id`，表示该跨度所属的追踪记录。
    - `parent_id`，指向该跨度的父跨度（如果有）。
    - `span_data`，包含有关该跨度的信息。例如，`AgentSpanData` 包含有关智能体的信息，`GenerationSpanData` 包含有关LLM生成的信息，等等。

## 默认追踪 {#default-tracing}

默认情况下，SDK 会追踪以下操作：

- 整个 `Runner.{run, run_sync, run_streamed}()` 由 `trace()` 包裹。
- 每次运行器调用都由 `task_span()` 包裹。
- 每个模型轮次都由 `turn_span()` 包裹。
- 每次智能体运行都由 `agent_span()` 包裹。
- LLM生成由 `generation_span()` 包裹。
- 每次函数工具调用都由 `function_span()` 包裹。
- 安全防护措施由 `guardrail_span()` 包裹。
- 任务转移由 `handoff_span()` 包裹。
- 音频输入（语音转文本）由 `transcription_span()` 包裹。
- 音频输出（文本转语音）由 `speech_span()` 包裹。
- SDK 可能会将相关的音频跨度归到 `speech_group_span()` 下。

默认的追踪名称是字面字符串 `Agent workflow`。你可以在使用 `trace` 时设置此名称，也可以通过 [`RunConfig`][agents.run.RunConfig] 配置名称和其他属性。

如果希望层级结构更紧凑，可以针对单次运行关闭任务跨度和轮次跨度的自动记录。智能体、生成、函数、安全防护措施、任务转移和自定义跨度仍会记录。

```python
from agents import RunConfig, Runner

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(tracing={"include_task_and_turn_spans": False}),
)
```

此外，你还可以设置[自定义追踪处理器](#custom-tracing-processors)，将追踪数据发送到其他目的地，以替代默认目的地或作为补充。

## 长时间运行的工作进程与即时导出 {#long-running-workers-and-immediate-exports}

默认的 [`BatchTraceProcessor`][agents.tracing.processors.BatchTraceProcessor] 会在追踪开始时将追踪记录加入队列，并在各跨度结束时将其加入队列。它每隔几秒导出一批数据；如果队列达到大小阈值，则会提前导出。进程正常退出时，它会做最后一次导出尝试。追踪记录可能会在最后一个跨度到达之前就出现在[追踪仪表板](https://platform.openai.com/traces)中。

对于长时间运行的工作进程，通常可以依赖后台导出。要在作业结束时发送缓冲的数据，请在退出 `trace()` 代码块后调用 [`flush_traces()`][agents.tracing.flush_traces]。如果在智能体仍在运行时执行刷新，尚未结束的跨度会留待后续批次导出。

```python
from agents import Runner, flush_traces, trace


@celery_app.task
def run_agent_task(prompt: str):
    try:
        with trace("celery_task"):
            result = Runner.run_sync(agent, prompt)
        return result.final_output
    finally:
        flush_traces()
```

```python
from fastapi import BackgroundTasks, FastAPI
from agents import Runner, flush_traces, trace

app = FastAPI()


def process_in_background(prompt: str) -> None:
    try:
        with trace("background_job"):
            Runner.run_sync(agent, prompt)
    finally:
        flush_traces()


@app.post("/run")
async def run(prompt: str, background_tasks: BackgroundTasks):
    background_tasks.add_task(process_in_background, prompt)
    return {"status": "queued"}
```

使用默认处理器时，`flush_traces()` 会阻塞，直到导出尝试结束。如果导出器用尽重试次数，它会记录错误并丢弃该批次。即使交付失败，该调用也可能正常返回。

如果缺少某个跨度，请检查 SDK 日志中是否有导出错误或队列已满的记录。`/v1/traces/ingest` 返回 HTTP `204 No Content` 响应，表示服务已接受该批次。仪表板可能需要更长时间才能显示这些数据。要确认工具调用是否成功，请查看[工具结果](results.md#input-next-turn-history-and-new-items)或运行抛出的异常。

禁用追踪会阻止默认提供程序创建新的追踪记录和跨度，但不会丢弃其处理器已缓冲的数据。通过 `set_tracing_disabled(True)` 或 `OPENAI_AGENTS_DISABLE_TRACING=1` 禁用追踪后，[`flush_traces()`][agents.tracing.flush_traces] 仍可将这些已缓冲的数据导出。

## 更高层级的追踪 {#higher-level-traces}

有时，你可能希望将对 `run()` 的多次调用纳入同一条追踪记录。为此，可以使用 `trace()` 包裹整段代码。

```python
from agents import Agent, Runner, trace


async def main():
    agent = Agent(name="Joke generator", instructions="Tell funny jokes.")

    with trace("Joke workflow"):  # (1)!
        first_result = await Runner.run(agent, "Tell me a joke")
        second_result = await Runner.run(agent, f"Rate this joke: {first_result.final_output}")
        print(f"Joke: {first_result.final_output}")
        print(f"Rating: {second_result.final_output}")
```

1. 由于对 `Runner.run` 的两次调用都由 `with trace()` 包裹，因此两次运行会纳入同一条总追踪记录，而不是各自创建一条追踪记录。

## 追踪记录的创建 {#creating-traces}

你可以使用 [`trace()`][agents.tracing.trace] 函数创建追踪记录。追踪需要显式开始和结束，有两种方式：

1. **推荐**：将追踪记录用作上下文管理器，即 `with trace(...) as my_trace`。这样会在适当的时机自动开始和结束追踪。
2. 也可以手动调用 [`trace.start()`][agents.tracing.Trace.start] 和 [`trace.finish()`][agents.tracing.Trace.finish]。

当前追踪记录通过 Python 的 [`contextvar`](https://docs.python.org/3/library/contextvars.html) 跟踪，因此能自动适应并发执行。如果手动开始和结束追踪，请将 `mark_as_current` 传给 `start()`，并将 `reset_current` 传给 `finish()`，以更新当前追踪记录。

## 跨度的创建 {#creating-spans}

默认情况下，[跨度辅助函数][agents.tracing.create]会将跨度添加到当前活动的追踪记录中。在一条追踪记录内，SDK 会将新跨度嵌套在当前跨度下，并通过 Python 的 [`ContextVar`](https://docs.python.org/3/library/contextvars.html) 跟踪当前跨度。

如果没有活动的追踪记录，且省略了 `parent`，SDK 会跳过通过 [`custom_span()`][agents.tracing.custom_span] 创建的跨度。在该跨度内执行运行可能会产生一条空的追踪记录。

要同时记录自定义跨度和运行，请在调用 `custom_span()` **之前**开始追踪。如果已有活动的追踪记录，请在其中创建跨度。

```python
from agents import Agent, RunConfig, Runner, custom_span, trace


async def run_with_span(agent: Agent, prompt: str):
    with trace("Support workflow"):
        with custom_span("Answer question"):
            return await Runner.run(
                agent,
                prompt,
                run_config=RunConfig(trace_include_sensitive_data=False),
            )
```

此示例关闭了该次运行的[敏感数据采集](#sensitive-data)。SDK 仍会记录自定义跨度的名称，以及传给 `custom_span()` 的所有数据。

运行器使用活动追踪记录的密钥。如果使用单独的追踪密钥，请通过 `tracing={"api_key": tracing_key}` 将其传给 `trace()`。

## 敏感数据 {#sensitive-data}

某些跨度可能会采集敏感数据。

`generation_span()` 存储LLM生成的输入和输出，`function_span()` 存储函数调用的输入和输出。这些内容可能包含敏感数据，因此你可以通过 [`RunConfig.trace_include_sensitive_data`][agents.run.RunConfig.trace_include_sensitive_data] 禁止采集这些数据。

对于需要审批的函数工具，暂停以等待审批的跨度不会将 SDK 的内部结果封装对象存为工具输出。如果应用使用自定义拒绝消息拒绝调用，只有当 `trace_include_sensitive_data` 为 `True` 时，函数跨度才会将该消息存为输出和错误文本。如果该设置为 `False`，跨度会省略输出，并使用通用错误文本 `Tool execution rejected`。

类似地，音频跨度默认包含以 Base64 编码的输入和输出 PCM 音频数据。你可以配置 [`VoicePipelineConfig.trace_include_sensitive_audio_data`][agents.voice.pipeline_config.VoicePipelineConfig.trace_include_sensitive_audio_data]，关闭对此类音频数据的采集。

默认情况下，`trace_include_sensitive_data` 为 `True`。无需修改代码即可设置默认值：在运行应用之前，将环境变量 `OPENAI_AGENTS_TRACE_INCLUDE_SENSITIVE_DATA` 导出为 `true/1` 或 `false/0`。

当 `trace_include_sensitive_data` 为 `False` 时，Responses 模型跨度会省略请求输入和响应输出。对于发往OpenAI官方端点的调用，跨度仍会包含 Responses API 的 `response_id`，作为关联元数据。对于自定义端点，SDK 会在脱敏后的跨度中省略该标识符。

## 自定义追踪处理器 {#custom-tracing-processors}

追踪功能的总体架构如下：

- 初始化时，SDK 会创建一个全局 [`TraceProvider`][agents.tracing.provider.TraceProvider]，负责创建追踪记录。
- SDK 会为 `TraceProvider` 配置一个 [`BatchTraceProcessor`][agents.tracing.processors.BatchTraceProcessor]，由它将追踪记录和跨度分批发送给 [`BackendSpanExporter`][agents.tracing.processors.BackendSpanExporter]，再由后者分批导出到OpenAI后端。

如果要将追踪数据发送到其他后端、同时发送到多个后端，或修改导出器的行为，可以通过以下两种方式自定义默认配置：

1. [`add_trace_processor()`][agents.tracing.add_trace_processor] 可**添加**一个追踪处理器，在追踪记录和跨度就绪时接收它们。这样，你可以自行处理追踪数据，同时继续将其发送到OpenAI后端。
2. [`set_trace_processors()`][agents.tracing.set_trace_processors] 可用你自己的追踪处理器**替换**默认处理器。除非你加入一个负责发送到OpenAI后端的 `TracingProcessor`，否则追踪记录不会发送到该后端。

### 导出前脱敏 {#redaction-before-export}

追踪处理器是相互独立的观察者。默认提供程序会捕获某个处理器回调抛出的异常，并继续调用其他已注册的处理器。因此，即使先注册脱敏处理器、再注册导出器，脱敏失败时，导出器仍会收到数据。通过 `add_trace_processor()` 添加处理器也不会取消注册默认的OpenAI导出器。

如果只有脱敏成功后才允许导出，请将脱敏和交付放在同一个由应用控制的导出器中。使用 `set_trace_processors()`，将默认处理器替换为配置了该导出器的 `BatchTraceProcessor`。导出器应复制序列化后的载荷，对副本进行脱敏，并且只将脱敏后的结果发送到目的地。如果序列化、复制或脱敏失败，请在调用目的地之前丢弃整个批次。记录一条固定的失败消息，不要包含载荷、异常文本或堆栈回溯。

[追踪数据脱敏示例代码](https://github.com/openai/openai-agents-python/blob/main/examples/basic/trace_redaction.py)演示了如何使用现有追踪 API 组合这些组件。示例代码仅将事件类别以及用于关联追踪记录和跨度的 ID 打印到本地控制台，不会进行任何 API 调用。其允许列表不包含名称、元数据、错误或跨度数据。调用方提供的 ID 不得包含敏感信息，否则应用必须将这些 ID 映射为安全值。此诊断输出不符合OpenAI追踪数据接收接口的架构；如果应用要将数据发送到某个后端，必须提供与该后端兼容的脱敏策略和目的地。

脱敏器和目的地都由受信任的应用代码实现。它们各自都不得记录或发送原始数据。批处理器可在后台导出、显式刷新或关闭期间调用导出器，因此必须确保回调在这些执行场景中都能安全运行。失败的批次会被丢弃，但后续批次仍可导出。替换处理器只影响之后的回调，不会清除先前注册的处理器已缓冲的数据。请在创建追踪记录或运行智能体之前完成替换配置。


## 非OpenAI模型的追踪 {#tracing-with-non-openai-models}

使用非OpenAI模型时，你可以向追踪导出器提供OpenAI API密钥，无需禁用追踪，即可在OpenAI追踪仪表板中免费使用追踪功能。有关适配器的选择和设置注意事项，请参阅模型指南中的[第三方适配器](models/index.md#third-party-adapters)一节。

```python
import os
from agents import set_tracing_export_api_key, Agent
from agents.extensions.models.any_llm_model import AnyLLMModel

tracing_api_key = os.environ["OPENAI_API_KEY"]
set_tracing_export_api_key(tracing_api_key)

model = AnyLLMModel(
    model="your-provider/your-model-name",
    api_key="your-api-key",
)

agent = Agent(
    name="Assistant",
    model=model,
)
```

如果只需为单次运行使用不同的追踪密钥，请通过 `RunConfig` 传入密钥，而不是更改全局导出器。

```python
from agents import Runner, RunConfig

await Runner.run(
    agent,
    input="Hello",
    run_config=RunConfig(tracing={"api_key": "sk-tracing-123"}),
)
```

## 补充说明 {#additional-notes}
- 可以在OpenAI追踪仪表板中免费查看追踪记录。


## 生态系统集成 {#ecosystem-integrations}

以下社区和供应商提供的集成支持OpenAI Agents SDK的追踪 API。

各集成由其维护者提供支持。列入此列表不代表OpenAI认可该集成或对其进行了安全认证。如需申请添加新条目，请遵循[集成收录标准](https://github.com/openai/openai-agents-python/blob/main/CONTRIBUTING.md#tracing-integration-listings)。

### 外部追踪处理器列表 {#external-tracing-processors-list}

- [Weights & Biases](https://docs.wandb.ai/weave/guides/integrations/agents/openai-agents-sdk)
- [Arize Phoenix](https://arize.com/docs/phoenix/integrations/llm-providers/openai/openai-agents-sdk-tracing)
- [Future AGI](https://docs.futureagi.com/docs/tracing/auto/openai_agents/)
- [MLflow（自托管/开源）](https://mlflow.org/docs/latest/tracing/integrations/openai-agent)
- [MLflow（Databricks 托管）](https://docs.databricks.com/aws/en/mlflow3/genai/tracing/integrations/openai-agent)
- [Braintrust](https://www.braintrust.dev/docs/integrations/agent-frameworks/openai-agents-sdk)
- [Pydantic Logfire](https://pydantic.dev/docs/logfire/integrations/llms/openai/#openai-agents)
- [AgentOps](https://docs.agentops.ai/v1/integrations/agentssdk)
- [Scorecard](https://docs.scorecard.io/features/tracing#agent-frameworks)
- [Respan](https://docs.respan.ai/docs/integrations/openai-agents-sdk)
- [LangSmith](https://docs.langchain.com/langsmith/trace-openai)
- [Maxim AI](https://www.getmaxim.ai/docs/sdk/python/integrations/openai/agents-sdk)
- [Comet Opik](https://www.comet.com/docs/opik/integrations/openai_agents)
- [Langfuse](https://langfuse.com/integrations/frameworks/openai-agents)
- [Langtrace](https://docs.langtrace.ai/supported-integrations/llm-frameworks/openai-agents-sdk)
- [Okahu-Monocle](https://github.com/monocle2ai/monocle)
- [Galileo](https://docs.galileo.ai/how-to-guides/third-party-integrations/openai-agent-integration)
- [Portkey AI](https://portkey.ai/docs/integrations/agents/openai-agents)
- [LangDB AI](https://docs.langdb.ai/getting-started/working-with-agent-frameworks/working-with-openai-agents-sdk/)
- [Agenta](https://agenta.ai/docs/observability/integrations/openai-agents)
- [PostHog](https://posthog.com/docs/ai-observability/installation/openai-agents)
- [Traccia](https://traccia.ai/docs/integrations/openai-agents/)
- [PromptLayer](https://docs.promptlayer.com/features/observability/traces/integrations#openai-agents-sdk)
- [HoneyHive](https://docs.honeyhive.ai/v2/integrations/openai-agents)
- [Asqav](https://www.asqav.com/docs/integrations#openai-agents)
- [Datadog](https://docs.datadoghq.com/llm_observability/instrumentation/auto_instrumentation/?tab=python#openai-agents)
- [Latitude](https://docs.latitude.so/telemetry/frameworks/openai-agents)
- [DProvenanceKit](https://dprovenance.dev/openai-agents/)
- [Tuning Engines](https://github.com/cerebrixos-org/tuning-engines-cli/tree/main/packages/tuning-agents#openai-agents-sdk)
- [Laminar](https://laminar.sh/docs/tracing/integrations/openai-agents-sdk)
- [Noveum](https://github.com/Noveum/noveum-trace/blob/main/docs/OPENAI_AGENTS_INTEGRATION.md)