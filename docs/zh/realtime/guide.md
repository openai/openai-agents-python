---
search:
  exclude: true
---
# 实时智能体指南

本指南介绍OpenAI Agents SDK的实时层如何与Realtime API对应，以及 Python SDK 在此基础上提供了哪些额外功能。

!!! note "入门"

    如果想使用默认的 Python 方案，请先阅读[快速入门](quickstart.md)。如果正在决定应用应使用服务端 WebSocket 还是 SIP，请阅读[实时传输](transport.md)。Python SDK 不包含浏览器 WebRTC 传输。

## 概览 {#overview}

实时智能体与Realtime API保持长连接，因此模型可以增量处理文本和音频、流式传输音频输出、调用工具并处理中断，而无需在每轮对话中重新发起请求。

SDK 的主要组件包括：

- **RealtimeAgent**: 单个实时专用智能体的指令、工具、输出安全防护措施和任务转移
- **RealtimeRunner**: 将起始智能体与实时传输层连接起来的会话工厂
- **RealtimeSession**: 负责发送输入、接收事件、跟踪历史记录并执行工具的实时会话
- **RealtimeModel**: 传输层抽象，默认使用OpenAI的服务端 WebSocket 实现。

## 会话生命周期 {#session-lifecycle}

典型的实时会话流程如下：

1. 创建一个或多个 `RealtimeAgent`。
2. 使用起始智能体创建 `RealtimeRunner`。
3. 调用 `await runner.run()` 获取 `RealtimeSession`。
4. 使用 `async with session:` 或 `await session.enter()` 进入会话。
5. 使用 `send_message()` 或 `send_audio()` 发送用户输入。
6. 迭代处理会话事件，直至对话结束。

与纯文本运行不同，`runner.run()` 不会立即给出最终结果。它返回一个实时会话对象，使本地历史记录、后台工具执行、安全防护措施的状态以及当前智能体的配置与传输层保持同步。

默认情况下，`RealtimeRunner` 使用 `OpenAIRealtimeWebSocketModel`，因此 Python 的默认方案是通过服务端 WebSocket 连接到Realtime API。如果传入其他 `RealtimeModel`，会话生命周期和智能体功能保持不变，但连接方式可以不同。

当Realtime API服务器正常关闭默认的 WebSocket 连接时，模型传输层会先发出一个状态为 `disconnected` 的 [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent]，再发出一个 [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent]。`RealtimeSession` 会将这两个事件封装在 `raw_model_event` 中转发，处理完已入队的事件后结束异步迭代，不会引发异常。调用方主动发起 `session.close()` 时，不会生成这些服务端断开连接事件。意外的 WebSocket 故障仍会走会话的异常处理路径，而不会像服务端正常关闭连接那样结束迭代。

## 智能体和会话配置 {#agent-and-session-configuration}

`RealtimeAgent` 的功能范围有意设计得比常规 `Agent` 类型更窄：

- 模型在会话级别配置，而不是按智能体配置。
- 不支持structured outputs。
- 可以配置语音，但会话一旦生成过语音音频，就不能再更改。
- 实时智能体支持指令、函数工具、任务转移和输出安全防护措施。
- `RealtimeSession` 不会调用传给 `RealtimeAgent` 的生命周期钩子。`RealtimeRunner` 不接受运行钩子。

要观察模型响应、工具调用和任务转移，请迭代[会话事件](#events-history-and-interruptions)。要决定是否允许执行某个函数工具，请使用[工具审批](#tool-approvals)。`tool_start` 事件不会暂停执行。

`RealtimeSessionModelSettings` 同时支持较新的嵌套 `audio` 配置和旧版扁平别名。新代码应优先使用嵌套结构，新建实时智能体时建议从 `gpt-realtime-2.1` 开始：

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "model_name": "gpt-realtime-2.1",
            "audio": {
                "input": {
                    "format": "pcm16",
                    "transcription": {"model": "gpt-live-transcribe"},
                    "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
                },
                "output": {"format": "pcm16", "voice": "ash"},
            },
            "tool_choice": "auto",
        }
    },
)
```

常用的会话级设置包括：

- `audio.input.format`、`audio.output.format`
- `audio.input.transcription`
- `audio.input.noise_reduction`
- `audio.input.turn_detection`
- `audio.output.voice`、`audio.output.speed`
- `output_modalities`
- `tool_choice`
- `tracing`

`RealtimeRunner(config=...)` 上常用的运行级设置包括：

- `async_tool_calls`
- `output_guardrails`
- `guardrails_settings.debounce_text_length`
- 用于工具审批被拒绝时的 `tool_error_formatter`
- `tracing_disabled`

有关完整的类型化接口，请参阅 [`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] 和 [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings]。

在实时会话中，如果函数工具调用被拒绝且未提供明确的拒绝消息，`tool_error_formatter` 会收到 `kind="approval_rejected"`。显式指定的 `rejection_message` 优先。如果格式化函数返回 `None` 或引发异常，SDK 会保留默认的拒绝消息。

`RealtimeRunConfig.tool_error_formatter` 不会格式化函数工具异常或未知工具错误。常规的 `Runner` 通过 `RunConfig.tool_error_formatter` 支持更广泛的错误格式化。要在实时会话中自定义函数工具的错误消息，请按[函数工具错误处理](../tools.md#handling-errors-in-function-tools)中的方式，在 `@tool` 上设置 `failure_error_function`。只返回应用允许模型看到的详细信息。对于订单不存在之类的预期业务结果，可以直接从工具返回结果。

### 输入转录设置 {#input-transcription-settings}

从 Agents SDK `0.28.0` 开始，OpenAI的实时会话默认使用 `gpt-live-transcribe` 生成低延迟的增量转录结果。请在 `audio.input.transcription` 下配置输入转录。如果需要在音频轮次提交后才开始转录，或者应用需要输出检测到的语言，请通过 WebSocket 使用 `gpt-transcribe`。Agents SDK 会转发嵌套会话配置中该模型专用的 GA 转录设置：

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-live-transcribe",
                        "prompt": "A support call about the OpenAI Agents SDK.",
                        "keywords": ["RunState", "MCPServerManager"],
                        "languages": ["en", "ja"],
                    },
                    "turn_detection": None,
                }
            }
        }
    },
)
```

对于 `gpt-live-transcribe`，`prompt` 提供自由文本形式的录音背景信息，`keywords` 列出音频中可能出现的确切词语，`languages` 列出预期的输入语言。此模型使用复数形式的 `languages`，而不是单数形式的 `language`；不要同时发送这两个字段。

此 SDK 固定使用的OpenAI客户端版本仅支持将 `delay` 与 `gpt-realtime-whisper` 搭配使用。可按如下方式配置该模型在延迟与准确率之间的取舍：

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "audio": {
                "input": {
                    "transcription": {
                        "model": "gpt-realtime-whisper",
                        "delay": "low",
                    },
                    "turn_detection": None,
                }
            }
        }
    },
)
```

`delay` 设置接受 `minimal`、`low`、`medium`、`high` 或 `xhigh`。较低的值可能更早产出部分文本，较高的值则能为转录模型提供更多音频上下文，可能提高识别准确率。请使用有代表性的音频进行基准测试，不要假定任何级别都有固定的延迟。

仅当需要在音频轮次提交后才开始转录，或应用需要输出检测到的语言时，才在通过 WebSocket 建立的实时会话中使用 `gpt-transcribe`。模型会自动将先前已转录的轮次用作上下文。`gpt-transcribe` 完成事件会在 `languages` 输出字段中报告检测到的语言。此输出字段不同于上文所示的 `gpt-live-transcribe` 预期语言输入字段。

将 `audio.input.turn_detection` 设为 `None` 会禁用自动轮次检测。此时，应用必须按照[手动响应控制](#manual-response-control)中的说明提交音频轮次并控制响应的创建。有关模型行为、验证规则和延迟方面的建议，请参阅OpenAI API 的[实时转录指南](https://developers.openai.com/api/docs/guides/realtime-transcription)。

## 输入和输出 {#inputs-and-outputs}

### 文本和结构化用户消息 {#text-and-structured-user-messages}

使用 [`session.send_message()`][agents.realtime.session.RealtimeSession.send_message] 发送纯文本或结构化实时消息。

```python
from agents.realtime import RealtimeUserInputMessage

await session.send_message("Summarize what we discussed so far.")

message: RealtimeUserInputMessage = {
    "type": "message",
    "role": "user",
    "content": [
        {"type": "input_text", "text": "Describe this image."},
        {"type": "input_image", "image_url": image_data_url, "detail": "high"},
    ],
}
await session.send_message(message)
```

结构化消息是在实时对话中加入图像输入的主要方式。[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) 中的网页演示就是用这种方式转发 `input_image` 消息的。

### 音频输入 {#audio-input}

使用 [`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] 流式传输原始音频字节：

```python
await session.send_audio(audio_bytes)
```

如果禁用了服务端轮次检测，应用需要自行标记轮次边界。可以使用以下高级便捷接口：

```python
await session.send_audio(audio_bytes, commit=True)
```

如果需要更底层的控制，也可以通过底层模型传输层直接发送 `input_audio_buffer.commit` 等Realtime API客户端事件。

### 手动响应控制 {#manual-response-control}

`session.send_message()` 通过高级接口发送用户输入，并自动启动响应。在某些配置下，将原始音频写入缓冲区**不会**自动启动响应。

在Realtime API层面，要手动控制轮次，需发送一个 `session.update` 事件，将 `turn_detection` 设为 `null`，然后自行发送 `input_audio_buffer.commit` 和 `response.create`。

如果要手动管理轮次，可以通过模型传输层发送原始客户端事件：

```python
from agents.realtime.model_inputs import RealtimeModelSendRawMessage

await session.model.send_event(
    RealtimeModelSendRawMessage(
        message={
            "type": "response.create",
        }
    )
)
```

此方式适用于以下情况：

- `turn_detection` 已禁用，需要自行决定模型何时响应
- 希望在触发响应前检查用户输入，或决定是否放行
- 需要为带外响应提供自定义提示词

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) 中的 SIP 代码示例使用原始 `response.create` 事件主动触发开场问候。

## 事件、历史记录和中断 {#events-history-and-interruptions}

`RealtimeSession` 会发出更高层的 SDK 事件，同时也会转发原始模型事件，供需要时使用。

值得关注的会话事件包括：

- `audio`、`audio_end`、`audio_interrupted`
- `agent_start`、`agent_end`
- `tool_start`、`tool_end`、`tool_approval_required`
- `handoff`
- `history_added`、`history_updated`
- `guardrail_tripped`
- `input_audio_timeout_triggered`
- `error`
- `raw_model_event`

从 v0.27.0 起，[`tool_start`][agents.realtime.events.RealtimeToolStart] 和 [`tool_end`][agents.realtime.events.RealtimeToolEnd] 提供可选字段 `event.call_id`。当两个事件都存在时，可使用此 ID 在同一会话内匹配它们。不同调用可能使用相同的工具名称和实参，并以不同于发起顺序的次序结束；不要猜测没有 ID 的事件该与哪个事件匹配。被拒绝的调用可能发出 `tool_end` 而不发出 `tool_start`，因此单凭结束事件无法证明工具已执行或执行成功。序列化事件时，请显式复制 `call_id`：`dataclasses.asdict()` 和 `dataclasses.astuple()` 都会省略该字段。

对 UI 状态最有用的通常是 `history_added` 和 `history_updated`。它们以 `RealtimeItem` 对象的形式提供会话的本地历史记录，其中包括用户消息、助手消息和工具调用。

### 用量统计 {#usage-accounting}

当已完成的模型响应包含用量数据时，SDK 的OpenAI `RealtimeModel` 传输层会在 `raw_model_event` 中发出一个 [`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent]。其中，`usage` 字段包含该响应的词元计数，`input_tokens_details` 和 `output_tokens_details` 则提供可选的按模态细分数据。

会话还会将每条响应的用量累加到共享的 [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage] 中。要查看实时会话的累计用量，可以从 `agent_end` 等后续高级事件的 `event.info.context.usage` 中读取。

```python
from agents.realtime import RealtimeModelUsageEvent

async for event in session:
    if event.type == "raw_model_event" and isinstance(event.data, RealtimeModelUsageEvent):
        response_usage = event.data.usage
        print("Response tokens:", response_usage.total_tokens)
        print("Input modalities:", event.data.input_tokens_details)
        print("Output modalities:", event.data.output_tokens_details)
    elif event.type == "agent_end":
        session_usage = event.info.context.usage
        print("Session tokens:", session_usage.total_tokens)
```

只有在模型提供方随已完成的响应返回用量数据时，SDK 才会报告用量。累计值涵盖该 `RealtimeSession` 收到的响应，而不是跨会话的总用量。

### 中断和播放跟踪 {#interruptions-and-playback-tracking}

使用内置的OpenAI实时传输时，`await session.interrupt()` 会请求取消当前模型响应，包括纯文本响应。如果应用会缓冲音频，请在会话发出 `audio_interrupted` 时停止本地播放。

对于低延迟的本地播放，默认的播放跟踪器通常就够用。在远程播放或播放有延迟的场景中，尤其是在电话场景中，请使用 [`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker]，以便在实际播放位置截断被中断的响应，而不是假定已生成的音频都已被听到。

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py) 中的 Twilio 代码示例演示了这种做法。

中断响应不会取消正在运行的函数工具，也不会撤销它已产生的影响。使用 `async_tool_calls=True`（默认设置）时，会话会在后台运行工具。SDK 发送工具结果之前，模型可以回复后续消息。工具运行期间，SDK 不会发送占位结果。使用 `async_tool_calls=False` 时，会话会在处理函数调用的过程中等待工具执行完毕，这可能会延迟回复。

例如，为每笔退款分配一个 ID，让应用可以通过该 ID 向支付服务查询。如果用户要求停止退款，请立即确认已收到请求。在告知结果或重试之前，先按 ID 查询退款。即使支付服务暂时没有记录，工具仍可能提交退款。在结果未确定之前，请告诉用户正在核实，不要重试。

## 工具、审批、任务转移和安全防护措施 {#tools-approvals-handoffs-and-guardrails}

### 函数工具 {#function-tools}

实时智能体可以在实时对话中使用函数工具：

```python
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Get current weather for a city."""
    return f"The weather in {city} is sunny, 72F."


agent = RealtimeAgent(
    name="Assistant",
    instructions="You can answer weather questions.",
    tools=[get_weather],
)
```

### 工具审批 {#tool-approvals}

函数工具可以要求人工批准后才执行。需要审批时，会话会发出 `tool_approval_required`，并暂停工具执行，直到你调用 `approve_tool_call()` 或 `reject_tool_call()`。

如果工具还配置了输入安全防护措施，获批后，这些措施会在执行前立即运行。若要在发出审批事件之前运行这些措施，请在创建运行器时传入 `RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})`。通过审批前检查的调用，在获批后、执行前仍会接受一次检查。

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

有关完整的服务端审批循环，请参阅 [`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py)。[人在回路](../human_in_the_loop.md)文档也引用了此流程。

### 任务转移 {#handoffs}

实时任务转移允许一个智能体将当前对话交给另一个专用智能体：

```python
from agents.realtime import RealtimeAgent, realtime_handoff

billing_agent = RealtimeAgent(
    name="Billing Support",
    instructions="You specialize in billing issues.",
)

main_agent = RealtimeAgent(
    name="Customer Service",
    instructions="Triage the request and hand off when needed.",
    handoffs=[
        realtime_handoff(
            billing_agent,
            tool_description_override="Transfer to billing support",
        )
    ],
)
```

直接用于任务转移的 `RealtimeAgent` 对象会自动封装；`realtime_handoff(...)` 则允许自定义名称、描述、验证、回调和可用性。实时任务转移**不**支持常规任务转移中的 `input_filter`。

### 安全防护措施 {#guardrails}

实时智能体支持对智能体响应应用输出安全防护措施，以及对函数工具调用应用输入安全防护措施。输出安全防护检查采用防抖机制：每次检查针对累积的输出文本和音频转录增量运行，而不是在收到每个增量时都运行；检查触发防护时会发出 `guardrail_tripped`，而不是引发异常。单个增量最多安排一次检查。如果该增量跨越了多个 `debounce_text_length` 阈值，SDK 会将下一个检查阈值移到所有已跨越的阈值之后，而不会在收到后续小幅增量时补做检查。

```python
from agents.guardrail import GuardrailFunctionOutput, OutputGuardrail


def sensitive_data_check(context, agent, output):
    return GuardrailFunctionOutput(
        tripwire_triggered="password" in output,
        output_info=None,
    )


agent = RealtimeAgent(
    name="Assistant",
    instructions="...",
    output_guardrails=[OutputGuardrail(guardrail_function=sensitive_data_check)],
)
```

当输出安全防护措施因音频转录内容而触发时，会话会中断当前响应、强制执行 `response.cancel`、发出 `guardrail_tripped`，并发送一条注明所触发安全防护措施名称的后续用户消息，让模型生成替代响应。音频播放器仍应监听 `audio_interrupted` 并立即停止本地播放，因为安全防护措施触发时，部分音频可能已经进入缓冲区。使用内置的OpenAI实时传输时，如果安全防护检查完成时被检查的响应已经结束，会话只会中断该响应的缓冲音频播放，不会取消之后启动的响应。对于纯文本输出，会话改为发送仅针对该响应的 `response.cancel`；由于没有音频需要停止播放，因此不会发出 `audio_interrupted`。使用内置的OpenAI实时模型时，纯文本路径也会发出相同的 `guardrail_tripped` 事件并发送后续用户消息。

自定义 `RealtimeModel` 传输层必须遵循 `RealtimeModelSendInterrupt.response_id` 和 `playback_only`，才能实现同样仅中断来源响应音频的行为。还必须重写 `RealtimeModel.send_event_if()`，以支持纯文本输出路径中的恢复消息。实现必须在传输层实际提交事件时重新检查给定条件，或者将条件检查和事件提交作为不可交错的操作执行。默认实现出于安全考虑会跳过恢复消息，因为如果只检查一次条件，然后另行发送事件，另一个响应可能在检查和事件提交之间启动；响应取消和 `guardrail_tripped` 事件仍会照常发生。

## SIP 和电话接入 {#sip-and-telephony}

Python SDK 通过 [`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel] 原生支持 SIP 挂接流程。

当呼叫通过 Realtime Calls API 接入，且需要将智能体会话挂接到生成的 `call_id` 时，请使用此流程：

```python
from agents.realtime import RealtimeRunner
from agents.realtime.openai_realtime import OpenAIRealtimeSIPModel

runner = RealtimeRunner(starting_agent=agent, model=OpenAIRealtimeSIPModel())

async with await runner.run(
    model_config={
        "call_id": call_id_from_webhook,
    }
) as session:
    async for event in session:
        ...
```

如果需要先接听呼叫，并希望接听请求的载荷与根据智能体生成的会话配置一致，请使用 `OpenAIRealtimeSIPModel.build_initial_session_payload(...)`。完整流程见 [`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py)。

## 底层访问和自定义端点 {#low-level-access-and-custom-endpoints}

可以通过 `session.model` 访问底层传输对象。

适用场景包括：

- 通过 `session.model.add_listener(...)` 添加自定义监听器
- 使用 `response.create` 或 `session.update` 等原始客户端事件
- 通过 `model_config` 自定义 `url`、`headers` 或 `api_key` 的处理方式
- 通过 `call_id` 挂接到现有实时呼叫

`RealtimeModelConfig` 支持：

- `api_key`
- `url`
- `headers`
- `initial_model_settings`
- `playback_tracker`
- `call_id`

此仓库随附的 `call_id` 代码示例采用 SIP。Realtime API还在部分服务端控制流程中使用 `call_id`，但此仓库未提供这些流程的 Python 代码示例。

连接 Azure OpenAI 时，请传入 GA 版 Realtime 端点 URL，并显式指定请求头。例如：

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"api-key": "<your-azure-api-key>"},
    }
)
```

对于基于令牌的身份验证，请在 `headers` 中使用 Bearer 令牌：

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"authorization": f"Bearer {token}"},
    }
)
```

如果传入 `headers`，SDK 不会自动添加 `Authorization`。实时智能体应避免使用旧版测试路径（`/openai/realtime?api-version=...`）。

## 延伸阅读 {#further-reading}

- [实时传输](transport.md)
- [快速入门](quickstart.md)
- [OpenAI 实时对话](https://developers.openai.com/api/docs/guides/realtime-conversations/)
- [OpenAI 实时服务端控制](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
- [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)