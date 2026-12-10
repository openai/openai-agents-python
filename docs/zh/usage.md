---
search:
  exclude: true
---
# 用量

Agents SDK会自动追踪每次运行的 token 用量。你可以从运行上下文中访问这些数据，用于监控成本、实施限制或记录分析数据。

## 追踪内容 {#what-is-tracked}

- **requests**：发起的 LLM API 调用次数
- **input_tokens**：发送的输入 token 总数
- **output_tokens**：接收的输出 token 总数
- **total_tokens**：输入与输出之和
- **request_usage_entries**：每个请求的用量明细列表
- **details**：
  - `input_tokens_details.cached_tokens`
  - `input_tokens_details.cache_write_tokens`
  - `output_tokens_details.reasoning_tokens`

失败的模型轮次仍可能计入这些总数。例如，如果模型报告最终尝试的用量后，某个流式传输轮次以 `ModelBehaviorError` 结束，则 `requests` 会包含运行器的重试。token 总数仅包含已报告的用量。如果某次尝试失败且未报告用量，SDK 将无法确定它消耗了多少 token。

## 运行中的用量访问 {#accessing-usage-from-a-run}

在 `Runner.run(...)` 之后，通过 `result.context_wrapper.usage` 访问用量。

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")
usage = result.context_wrapper.usage

print("Requests:", usage.requests)
print("Input tokens:", usage.input_tokens)
print("Output tokens:", usage.output_tokens)
print("Total tokens:", usage.total_tokens)
```

用量会汇总运行期间的所有模型调用，包括生成工具调用或任务转移的模型调用。

当 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] 在运行结束前自动压缩历史记录时，该 `responses.compact` 请求报告的用量也会计入同一次运行的总用量。在运行之外手动调用 `run_compaction()` 时，没有所属的运行上下文，因此不会更新先前运行返回的用量对象。请参阅 [OpenAI Responses压缩会话](sessions/index.md#openai-responses-compaction-sessions)。

### 第三方适配器的用量启用 {#enabling-usage-with-third-party-adapters}

不同第三方适配器和提供商后端的用量报告方式各不相同。如果你通过第三方适配器访问模型，并且需要准确的 `result.context_wrapper.usage` 值：

- 使用 `AnyLLMModel` 时，如果上游提供商返回用量，该用量会自动传递。通过 Chat Completions后端对响应进行流式传输时，可能需要设置 `ModelSettings(include_usage=True)`，才能生成用量数据块。
- 使用 `LitellmModel` 时，某些提供商后端默认不报告用量，因此通常需要设置 `ModelSettings(include_usage=True)`。

请查看模型指南中[第三方适配器](models/index.md#third-party-adapters)部分的适配器专属说明，并在你计划部署的具体提供商后端上验证用量报告。

## 按请求的用量追踪 {#per-request-usage-tracking}

SDK 会在 `request_usage_entries` 中自动追踪每个 API 请求的用量，这有助于进行详细的成本计算和监控上下文窗口消耗。

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")

for i, request in enumerate(result.context_wrapper.usage.request_usage_entries):
    print(f"Request {i + 1}: {request.input_tokens} in, {request.output_tokens} out")
```

当 SDK 将一个 [`Usage`][agents.usage.Usage] 对象汇总到另一个对象中时，会复制按请求记录的条目及其嵌套的输入/输出 token 详情。之后修改源用量对象不会更改汇总对象的 `request_usage_entries`，修改汇总对象也不会更改源条目。

## 提供商用量载荷的保留 {#preserving-provider-usage-payloads}

Agents SDK会将提供商用量规范化为 [`Usage`][agents.usage.Usage] 字段，从而在不同模型提供商之间提供一致的总用量。当应用必须保留提供商特有的用量字段，或区分字段被省略与提供商报告值为零这两种情况时，请将 [`ModelSettings.preserve_raw_usage`][agents.model_settings.ModelSettings.preserve_raw_usage] 设置为 `True`：

```python
from agents import Agent, ModelSettings, Runner

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(preserve_raw_usage=True),
)
result = await Runner.run(agent, "What's the weather in Tokyo?")

for response in result.raw_responses:
    print(response.raw_usage)
```

对于每次模型调用，Agents SDK都会将每个 [`ModelResponse.raw_usage`][agents.items.ModelResponse.raw_usage] 值存储为提供商载荷的独立 JSON 兼容快照。Agents SDK不会在整个运行期间汇总 `raw_usage`。在禁用保留、提供商未返回用量载荷，或上游适配器已丢弃原始字段是否存在的信息时，该值仍为 `None`。

`preserve_raw_usage` 仅保留到达模型适配器的用量载荷；此设置不会向提供商请求用量。当流式传输的 Chat Completions提供商要求显式请求用量时，还需设置 `ModelSettings(include_usage=True)`。

目前，无论在流式传输还是非流式传输运行中，`LitellmModel` 都不会填充 `ModelResponse.raw_usage`，因此 `preserve_raw_usage=True` 对该适配器无效。使用 `LitellmModel` 时，请继续使用规范化的 [`Usage`][agents.usage.Usage] 字段；如果需要提供商特有的字段存在性信息，请选择支持保留原始用量的适配器。

## 会话中的用量访问 {#accessing-usage-with-sessions}

使用 `Session`（例如 `SQLiteSession`）时，每次调用 `Runner.run(...)` 都会返回该次特定运行的用量。会话会保留对话历史记录作为上下文，但每次运行的用量彼此独立。

```python
session = SQLiteSession("my_conversation")

first = await Runner.run(agent, "Hi!", session=session)
print(first.context_wrapper.usage.total_tokens)  # Usage for first run

second = await Runner.run(agent, "Can you elaborate?", session=session)
print(second.context_wrapper.usage.total_tokens)  # Usage for second run
```

请注意，尽管会话会在不同运行之间保留对话上下文，但每次调用 `Runner.run()` 返回的用量指标仅表示该次特定执行。在会话中，先前的消息可能会作为输入重新提供给每次运行，从而影响后续轮次的输入 token 数量。

## RunState检查点中的用量 {#usage-in-runstate-checkpoints}

[`RunResult.to_state()`][agents.result.RunResult.to_state] 会捕获截至当前累计用量的独立快照。从该检查点恢复的运行会以捕获的总用量为起点，并加上自身模型调用产生的用量。恢复后的运行不会将这些新增总用量添加到原始 `RunResult`，也不会添加到基于该结果创建的其他检查点。

```python
first = await Runner.run(agent, "First request")
checkpoint_a = first.to_state()
checkpoint_b = first.to_state()

resumed_a = await Runner.run(agent, checkpoint_a)
resumed_b = await Runner.run(agent, checkpoint_b)

assert resumed_a.context_wrapper.usage is not first.context_wrapper.usage
assert resumed_b.context_wrapper.usage is not resumed_a.context_wrapper.usage
```

这种隔离也适用于 [`Usage`][agents.usage.Usage] 中的 `request_usage_entries` 列表。恢复后的嵌套 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行是顶层独立计量的例外：其恢复后的模型用量会有意汇总到当前活动的外层运行用量中，就像该嵌套运行之前的模型调用一样。

## 钩子中的用量 {#using-usage-in-hooks}

如果你使用 `RunHooks`，传递给每个钩子的 `context` 对象都会包含 `usage`。这样便可在关键生命周期节点记录用量。

```python
class MyHooks(RunHooks):
    async def on_agent_end(self, context: RunContextWrapper, agent: Agent, output: Any) -> None:
        u = context.usage
        print(f"{agent.name} → {u.requests} requests, {u.total_tokens} total tokens")
```

## API 参考 {#api-reference}

有关详细的 API 文档，请参阅：

-   [`Usage`][agents.usage.Usage] - 用量追踪数据结构
-   [`RequestUsage`][agents.usage.RequestUsage] - 按请求的用量详情
-   [`RunContextWrapper`][agents.run.RunContextWrapper] - 从运行上下文访问用量
-   [`RunHooks`][agents.run.RunHooks] - 接入用量追踪生命周期