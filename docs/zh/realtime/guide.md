---
search:
  exclude: true
---
# 实时智能体指南

本指南介绍OpenAI Agents SDK的实时层如何与Realtime API对应，以及 Python SDK 在此基础上提供了哪些额外行为。

!!! note "入门指引"

    如果你想使用 Python 的默认接入方式，请先阅读[快速入门](quickstart.md)。如果你正在决定应用应使用服务端 WebSocket 还是 SIP，请阅读[实时传输](transport.md)。Python SDK 不包含浏览器 WebRTC 传输。

## 概览 {#overview}

实时智能体与Realtime API保持长连接，因此模型可以增量处理文本和音频、以流式传输方式输出音频、调用工具并处理中断，无需在每轮对话中重新发起请求。

SDK 的主要组件包括：

- **RealtimeAgent**: 定义单个实时专家智能体的指令、工具、输出安全防护措施和任务转移
- **RealtimeRunner**: 将起始智能体接入实时传输层的会话工厂
- **RealtimeSession**: 发送输入、接收事件、跟踪历史记录并执行工具的实时会话
- **RealtimeModel**: 传输层抽象。默认使用OpenAI的服务端 WebSocket 实现。

## 会话生命周期 {#session-lifecycle}

典型的实时会话流程如下：

1. 创建一个或多个 `RealtimeAgent`。
2. 使用起始智能体创建 `RealtimeRunner`。
3. 调用 `await runner.run()` 获取 `RealtimeSession`。
4. 使用 `async with session:` 或 `await session.enter()` 进入会话。
5. 使用 `send_message()` 或 `send_audio()` 发送用户输入。
6. 遍历会话事件，直到对话结束。

与纯文本运行不同，`runner.run()` 不会立即生成最终结果。它返回一个实时会话对象，使本地历史记录、后台工具执行、安全防护措施的状态以及当前智能体配置与传输层保持同步。

默认情况下，`RealtimeRunner` 使用 `OpenAIRealtimeWebSocketModel`，因此 Python 默认通过服务端 WebSocket 连接到Realtime API。如果传入其他 `RealtimeModel`，会话生命周期和智能体功能保持不变，但连接机制可以不同。

当Realtime API服务器正常关闭默认 WebSocket 连接时，模型传输层会先发出一个 `disconnected` [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent]，然后发出一个 [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent]。`RealtimeSession` 会通过 `raw_model_event` 转发这两个事件，处理完已排队的事件，然后结束异步迭代，不抛出异常。调用方主动执行 `session.close()` 不会合成这些服务器断开连接事件。意外的 WebSocket 故障仍会走会话的异常处理路径，而不会像服务器正常关闭连接那样结束迭代。

## 智能体与会话配置 {#agent-and-session-configuration}

与常规的 `Agent` 类型相比，`RealtimeAgent` 的功能范围有意设得更窄：

- 模型在会话级别选择，而不是按智能体选择。
- 不支持structured outputs。
- 可以配置音色，但会话一旦生成过语音音频，就无法再更改音色。
- 实时智能体支持指令、函数工具、任务转移和输出安全防护措施。
- `RealtimeSession` 不会调用你传给 `RealtimeAgent` 的生命周期钩子。`RealtimeRunner` 不接受运行钩子。

要观察模型响应、工具调用和任务转移，请遍历[会话事件](#events-history-and-interruptions)。要决定是否允许执行函数工具，请使用[工具审批](#tool-approvals)。`tool_start` 事件不会暂停执行。

`RealtimeSessionModelSettings` 同时支持较新的嵌套式 `audio` 配置和较早的扁平别名。新代码推荐使用嵌套结构，新建实时智能体时建议从 `gpt-realtime-2.1` 开始：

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
- `tool_error_formatter`
- `tracing_disabled`

有关带类型定义的完整配置接口，请参阅 [`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] 和 [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings]。

### 输入转录设置 {#input-transcription-settings}

在 `audio.input.transcription` 下配置输入转录。需要低延迟的增量转录时，使用 `gpt-live-transcribe`；如果要在提交一轮音频后才开始转录，或者应用需要获取检测到的语言，则通过 WebSocket 使用 `gpt-transcribe`。Agents SDK会转发嵌套会话配置中各模型特有的正式发布（GA）版转录设置：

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

对于 `gpt-live-transcribe`，`prompt` 提供自由文本形式的录音上下文，`keywords` 列出音频中可能出现的确切词语，`languages` 列出预期的输入语言。此模型使用复数形式的 `languages`，而不是单数形式的 `language`；不要同时发送这两个字段。

此 SDK 锁定的OpenAI客户端版本仅在使用 `gpt-realtime-whisper` 时支持 `delay`。可按如下方式权衡该模型的延迟和准确率：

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

`delay` 设置接受 `minimal`、`low`、`medium`、`high` 或 `xhigh`。较低的值可更早生成部分文本，而较高的值可为转录模型提供更多音频上下文，从而可能提高识别准确率。请使用有代表性的音频进行基准测试，不要假定任何级别都有固定的延迟。

仅当需要在提交一轮音频后才开始转录，或应用需要获取检测到的语言时，才在通过 WebSocket 建立的实时会话中使用 `gpt-transcribe`。模型会自动将先前已转录的轮次用作上下文。`gpt-transcribe` 完成事件会在其 `languages` 输出字段中报告检测到的语言。这个输出字段不同于上文所示的 `gpt-live-transcribe` 预期语言输入字段。

将 `audio.input.turn_detection` 设置为 `None` 会禁用自动轮次检测。此时，应用必须提交音频轮次并控制响应的创建，具体方法见[手动响应控制](#manual-response-control)。有关模型行为、验证规则和延迟方面的建议，请参阅OpenAI API 的[实时转录指南](https://developers.openai.com/api/docs/guides/realtime-transcription)。

## 输入与输出 {#inputs-and-outputs}

### 文本与结构化用户消息 {#text-and-structured-user-messages}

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

结构化消息是向实时对话添加图像输入的主要方式。[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) 中的 Web 演示就是以这种方式转发 `input_image` 消息的。

### 音频输入 {#audio-input}

使用 [`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] 以流式传输方式发送原始音频字节：

```python
await session.send_audio(audio_bytes)
```

如果禁用了服务端轮次检测，你需要自行标记轮次边界。可以使用以下便捷的高级接口：

```python
await session.send_audio(audio_bytes, commit=True)
```

如果需要更底层的控制，也可以通过底层模型传输直接发送Realtime API客户端事件，例如 `input_audio_buffer.commit`。

### 手动响应控制 {#manual-response-control}

`session.send_message()` 通过高级接口发送用户输入，并自动启动响应。在某些配置下，将原始音频写入缓冲区**不会**自动启动响应。

在Realtime API层面，手动控制轮次意味着先发送 `session.update` 事件，将 `turn_detection` 设置为 `null`，然后自行发送 `input_audio_buffer.commit` 和 `response.create`。

手动管理轮次时，可以通过模型传输发送原始客户端事件：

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

这种方式适用于以下情形：

- 已禁用 `turn_detection`，且你希望自行决定何时让模型响应
- 希望在触发响应前检查用户输入，或决定是否放行
- 需要为带外响应提供自定义提示词

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) 中的 SIP 代码示例使用原始的 `response.create` 强制触发开场问候。

## 事件、历史记录与中断 {#events-history-and-interruptions}

`RealtimeSession` 会发出较高级别的 SDK 事件，同时也会转发原始模型事件，供你在需要时使用。

常用的会话事件包括：

- `audio`、`audio_end`、`audio_interrupted`
- `agent_start`、`agent_end`
- `tool_start`、`tool_end`、`tool_approval_required`
- `handoff`
- `history_added`、`history_updated`
- `guardrail_tripped`
- `input_audio_timeout_triggered`
- `error`
- `raw_model_event`

在 v0.27.0 及更高版本中，[`tool_start`][agents.realtime.events.RealtimeToolStart] 和 [`tool_end`][agents.realtime.events.RealtimeToolEnd] 提供可选的 `event.call_id`。当两个事件都存在时，使用此 ID 在同一会话内匹配它们。多个调用的工具名称和参数可能相同，完成顺序也可能与发起顺序不同；不要猜测没有 ID 的事件应与哪个事件匹配。被拒绝的调用可能只发出 `tool_end`，而不发出 `tool_start`，因此仅凭结束事件无法证明调用已执行或成功。序列化事件时，请显式复制 `call_id`：`dataclasses.asdict()` 和 `dataclasses.astuple()` 都会省略它。

对于界面状态，最实用的事件通常是 `history_added` 和 `history_updated`。它们以 `RealtimeItem` 对象的形式提供会话的本地历史记录，包括用户消息、助手消息和工具调用。

### 用量统计 {#usage-accounting}

当已完成的模型响应包含用量信息时，SDK 的OpenAI `RealtimeModel` 传输层会在 `raw_model_event` 中发出一个 [`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent]。其 `usage` 字段包含该响应的 token 计数，`input_tokens_details` 和 `output_tokens_details` 则提供可选的按模态细分数据。

会话还会将每个响应的用量累加到共享的 [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage] 中。要查看实时会话的累计用量，可在后续的高级事件（例如 `agent_end`）中从 `event.info.context.usage` 读取。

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

只有模型提供方在已完成的响应中包含用量信息时，SDK 才会报告用量。累计值仅涵盖该 `RealtimeSession` 收到的响应，不是跨会话的总量。

### 中断与播放跟踪 {#interruptions-and-playback-tracking}

使用内置的OpenAI实时传输时，`await session.interrupt()` 会请求取消当前模型响应，包括纯文本响应。如果应用会缓冲音频，请在会话发出 `audio_interrupted` 时停止本地播放。

对于低延迟的本地播放，默认的播放跟踪器通常就足够了。在远程播放或存在播放延迟的场景中，尤其是电话场景，请使用 [`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker]，以便在实际播放位置截断被中断的响应，而不是假定用户已经听到了所有生成的音频。

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py) 中的 Twilio 代码示例展示了这种用法。

中断响应不会取消正在运行的函数工具，也不会撤销其影响。使用 `async_tool_calls=True`（默认设置）时，会话在后台运行工具。模型可以在 SDK 发送工具结果之前回复后续消息。工具运行期间，SDK 不会发送占位结果。使用 `async_tool_calls=False` 时，会话在处理函数调用的过程中会等待工具执行完毕，这可能延迟回复。

例如，为每笔退款分配一个应用可在支付服务中查询的 ID。如果用户要求停止退款，请立即确认已收到停止请求。在告知结果或重试之前，请先按 ID 查询退款状态。即使支付服务暂时没有相关记录，工具仍有可能提交这笔退款。结果尚未确定时，请告知用户你正在核查，不要重试。

## 工具、审批、任务转移与安全防护措施 {#tools-approvals-handoffs-and-guardrails}

### 函数工具 {#function-tools}

实时智能体支持在实时对话中使用函数工具：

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

函数工具可以要求人工审批后才能执行。在这种情况下，会话会发出 `tool_approval_required`，并暂停工具的执行，直到你调用 `approve_tool_call()` 或 `reject_tool_call()`。

如果工具还配置了输入安全防护措施，则会在审批通过后、执行前立即运行这些检查。要在发出审批事件之前运行检查，请使用 `RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})` 创建运行器。通过审批前检查的调用，在获批后、执行前仍会再次接受检查。

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

有关具体的服务端审批循环，请参阅 [`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py)。[人工介入](../human_in_the_loop.md)文档也引用了此流程。

### 任务转移 {#handoffs}

实时任务转移允许一个智能体将正在进行的对话交给另一个专家智能体：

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

直接用作任务转移目标的 `RealtimeAgent` 对象会被自动封装。使用 `realtime_handoff(...)`，可以自定义名称、描述、验证、回调和可用性。实时任务转移**不**支持常规任务转移中的 `input_filter`。

### 安全防护措施 {#guardrails}

实时智能体支持针对智能体响应的输出安全防护措施，以及针对函数工具调用的输入安全防护措施。输出安全防护检查采用防抖机制：每次检查基于累积的输出文本和音频转录增量运行，而不是逐个检查每个部分增量；触发时会发出 `guardrail_tripped`，而不是抛出异常。单个增量最多只会安排一次检查。如果该增量跨过多个 `debounce_text_length` 阈值，SDK 会将下一个阈值移到这些阈值之后，而不会在后续较小的增量到来后再安排补做检查。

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

当音频转录触发实时输出安全防护措施时，会话会中断当前响应，强制执行 `response.cancel`，发出 `guardrail_tripped`，并发送一条注明所触发安全防护措施名称的后续用户消息，让模型生成替代响应。音频播放器仍应监听 `audio_interrupted`，并立即停止本地播放，因为触发时可能已有部分音频进入缓冲区。使用内置的OpenAI实时传输时，如果安全防护检查在被检查的响应结束后才完成，会话只会中断该响应中已缓冲的音频播放，不会取消之后启动的任何响应。对于纯文本输出，会话改为发送仅作用于该响应的 `response.cancel`；由于没有音频需要停止播放，因此不会发出 `audio_interrupted`。使用内置的OpenAI实时模型时，纯文本输出路径同样会发出 `guardrail_tripped` 事件并发送后续用户消息。

自定义 `RealtimeModel` 传输必须遵循 `RealtimeModelSendInterrupt.response_id` 和 `playback_only`，才能同样只中断来源响应的音频。自定义传输还必须重写 `RealtimeModel.send_event_if()`，才能支持纯文本输出路径的恢复消息。实现必须在传输层实际提交事件时重新检查传入的条件，或将条件检查与事件提交作为一个不可交错的操作执行。默认实现为安全起见会跳过恢复消息，因为如果只检查一次条件，之后再单独发送事件，就可能有另一个响应在检查与事件提交之间启动；响应仍会被取消，`guardrail_tripped` 事件仍会发出。

## SIP 与电话接入 {#sip-and-telephony}

Python SDK 通过 [`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel] 原生支持 SIP 附接流程。

当呼叫通过 Realtime Calls API 接入，而你希望将智能体会话附接到得到的 `call_id` 时，请使用此流程：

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

如果需要先接听呼叫，并且希望接听请求的载荷与根据智能体生成的会话配置一致，请使用 `OpenAIRealtimeSIPModel.build_initial_session_payload(...)`。完整流程见 [`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py)。

## 底层访问与自定义端点 {#low-level-access-and-custom-endpoints}

可以通过 `session.model` 访问底层传输对象。

适用场景包括：

- 通过 `session.model.add_listener(...)` 使用自定义监听器
- 发送 `response.create` 或 `session.update` 等原始客户端事件
- 通过 `model_config` 自定义处理 `url`、`headers` 或 `api_key`
- 通过 `call_id` 附接到现有的实时通话

`RealtimeModelConfig` 支持：

- `api_key`
- `url`
- `headers`
- `initial_model_settings`
- `playback_tracker`
- `call_id`

此仓库随附的 `call_id` 代码示例使用 SIP。Realtime API还在部分服务端控制流程中使用 `call_id`，但本仓库未提供这些流程的 Python 代码示例。

连接到 Azure OpenAI时，请传入正式发布（GA）版实时端点的 URL，并显式指定请求标头。例如：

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

如果传入 `headers`，SDK 不会自动添加 `Authorization`。使用实时智能体时，请避免使用旧版 Beta 路径（`/openai/realtime?api-version=...`）。

## 延伸阅读 {#further-reading}

- [实时传输](transport.md)
- [快速入门](quickstart.md)
- [OpenAI实时对话](https://developers.openai.com/api/docs/guides/realtime-conversations/)
- [OpenAI实时服务端控制](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
- [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)