---
search:
  exclude: true
---
# 用量

SDK 会跟踪一次运行中所有模型调用的 token 用量。使用 `result.context_wrapper.usage` 可以监控用量并估算成本。

## 跟踪的指标 {#what-is-tracked}

- **requests**: 发出的 LLM API 调用次数
- **input_tokens**: 发送的输入 token 总数
- **output_tokens**: 接收的输出 token 总数
- **total_tokens**: 输入与输出 token 数之和
- **request_usage_entries**: 逐请求用量明细列表
- **details**:
  - `input_tokens_details.cached_tokens`
  - `input_tokens_details.cache_write_tokens`
  - `output_tokens_details.reasoning_tokens`

失败的模型轮次也可能计入这些总量。例如，如果模型在最后一次尝试中报告了用量，而流式传输的轮次随后以 `ModelBehaviorError` 结束，那么 `requests` 会计入运行器的重试。token 总数仅包含已报告的用量。如果某次尝试失败且未报告用量，SDK 就无法得知该次尝试消耗了多少 token。

如果 `result.stream_events()` 引发连接错误，应将本次运行的用量总计视为不完整。SDK 可能不会将最后一次请求及其 token 用量计入总量和 `request_usage_entries`。即使应用已收到包含该请求用量的 `response.completed` 事件，也可能发生这种情况。

## 运行用量的访问 {#accessing-usage-from-a-run}

执行 `Runner.run(...)` 后，可通过 `result.context_wrapper.usage` 获取用量。

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")
usage = result.context_wrapper.usage

print("Requests:", usage.requests)
print("Input tokens:", usage.input_tokens)
print("Output tokens:", usage.output_tokens)
print("Total tokens:", usage.total_tokens)
```

用量汇总涵盖运行期间的所有模型调用，包括产生工具调用或任务转移的模型调用。

如果 [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] 在运行结束前自动压缩历史记录，则该次 `responses.compact` 请求报告的用量也会计入同一次运行的总量。在运行之外手动调用 `run_compaction()` 时，没有所属的运行上下文，因此不会更新先前运行返回的用量对象。请参阅 [OpenAI Responses 压缩会话](sessions/index.md#openai-responses-compaction-sessions)。

### 第三方适配器的用量报告配置 {#enabling-usage-with-third-party-adapters}

不同的第三方适配器和提供商后端在用量报告方面有所不同。如果你通过第三方适配器访问模型，并且需要准确的 `result.context_wrapper.usage` 值：

- 使用 `AnyLLMModel` 时，如果上游提供商返回用量数据，适配器会自动传递这些数据。通过 Chat Completions 后端以流式传输方式接收响应时，可能需要设置 `ModelSettings(include_usage=True)` 才能收到包含用量数据的响应块。
- 使用 `LitellmModel` 时，某些提供商后端默认不报告用量，因此通常需要设置 `ModelSettings(include_usage=True)`。

请查看模型指南中[第三方适配器](models/index.md#third-party-adapters)一节针对各适配器的说明，并在计划部署的提供商后端上验证用量报告。

## 逐请求用量跟踪 {#per-request-usage-tracking}

使用 `request_usage_entries` 查看 SDK 为每次请求统计的 token 数。

```python
result = await Runner.run(agent, "What's the weather in Tokyo?")

for i, request in enumerate(result.context_wrapper.usage.request_usage_entries):
    print(f"Request {i + 1}: {request.input_tokens} in, {request.output_tokens} out")
```

当运行器成功重试模型请求时，`usage.requests` 会包含此前失败的尝试。对于每次未报告用量的失败尝试，`usage.request_usage_entries` 显示的 token 数为零。该次尝试的实际 token 数未知。

当 SDK 将一个 [`Usage`][agents.usage.Usage] 对象汇总到另一个对象中时，它会复制逐请求条目及其中嵌套的输入和输出 token 明细。之后修改源用量对象不会改变汇总对象的 `request_usage_entries`，修改汇总对象也不会改变源条目。

## 提供商原始用量数据的保留 {#preserving-provider-usage-payloads}

Agents SDK 会将提供商的用量数据规范化为 [`Usage`][agents.usage.Usage] 字段，为不同模型提供商提供统一口径的用量总计。如果应用必须保留提供商特有的用量字段，或区分字段缺失与提供商明确报告的零值，请将 [`ModelSettings.preserve_raw_usage`][agents.model_settings.ModelSettings.preserve_raw_usage] 设置为 `True`：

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

Agents SDK 将每个 [`ModelResponse.raw_usage`][agents.items.ModelResponse.raw_usage] 值保存为对应模型调用的提供商用量数据的独立快照，该快照与 JSON 兼容。Agents SDK 不会在整个运行过程中汇总 `raw_usage`。如果未启用保留功能、提供商未返回用量数据，或上游适配器已丢弃有关原始字段是否存在的信息，该值仍为 `None`。

`preserve_raw_usage` 仅保留模型适配器实际收到的用量数据；此设置不会向提供商请求用量。如果 Chat Completions 提供商要求在流式传输时显式请求用量，还需设置 `ModelSettings(include_usage=True)`。

目前，无论运行是否使用流式传输，`LitellmModel` 都不会填充 `ModelResponse.raw_usage`，因此 `preserve_raw_usage=True` 对该适配器无效。使用 `LitellmModel` 时，请继续使用规范化的 [`Usage`][agents.usage.Usage] 字段；如果需要知道提供商特有的字段是否存在，请选择支持保留原始用量数据的适配器。

## 会话中的用量访问 {#accessing-usage-with-sessions}

使用 `Session`（例如 `SQLiteSession`）时，每次调用 `Runner.run(...)` 都会返回该次运行的用量。会话保留对话历史作为上下文，但每次运行的用量独立统计。

```python
session = SQLiteSession("my_conversation")

first = await Runner.run(agent, "Hi!", session=session)
print(first.context_wrapper.usage.total_tokens)  # Usage for first run

second = await Runner.run(agent, "Can you elaborate?", session=session)
print(second.context_wrapper.usage.total_tokens)  # Usage for second run
```

请注意，虽然会话会在多次运行之间保留对话上下文，但每次调用 `Runner.run()` 返回的用量指标仅反映当次执行。使用会话时，之前的消息可能在每次运行中重新作为输入传入，从而影响后续轮次的输入 token 数。

## RunState 检查点中的用量 {#usage-in-runstate-checkpoints}

[`RunResult.to_state()`][agents.result.RunResult.to_state] 会为截至当前的累计用量创建一份独立快照。从该检查点恢复的运行以快照中记录的总量为起点，再累加自身模型调用的用量。恢复后的运行不会将这些新增用量计入原始 `RunResult`，也不会计入基于同一结果创建的其他检查点。

```python
first = await Runner.run(agent, "First request")
checkpoint_a = first.to_state()
checkpoint_b = first.to_state()

resumed_a = await Runner.run(agent, checkpoint_a)
resumed_b = await Runner.run(agent, checkpoint_b)

assert resumed_a.context_wrapper.usage is not first.context_wrapper.usage
assert resumed_b.context_wrapper.usage is not resumed_a.context_wrapper.usage
```

这种隔离也适用于 [`Usage`][agents.usage.Usage] 中的 `request_usage_entries` 列表。恢复嵌套的 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 运行是顶层运行独立统计规则的例外：恢复后的模型用量会像该嵌套运行先前的模型调用用量一样，汇总到当前外层运行的用量中。

## 钩子中的用量访问 {#using-usage-in-hooks}

如果使用 `RunHooks`，传给每个钩子的 `context` 对象都包含 `usage`。这样就可以在生命周期的关键节点记录用量。

```python
class MyHooks(RunHooks):
    async def on_agent_end(self, context: RunContextWrapper, agent: Agent, output: Any) -> None:
        u = context.usage
        print(f"{agent.name} → {u.requests} requests, {u.total_tokens} total tokens")
```

## API 参考 {#api-reference}

有关详细的 API 文档，请参阅：

- [`Usage`][agents.usage.Usage] - 用量跟踪数据结构
- [`RequestUsage`][agents.usage.RequestUsage] - 逐请求用量明细
- [`RunContextWrapper`][agents.run.RunContextWrapper] - 从运行上下文访问用量
- [`RunHooks`][agents.run.RunHooks] - 接入用量跟踪生命周期