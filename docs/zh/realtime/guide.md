---
search:
  exclude: true
---
# 实时智能体指南

本指南介绍OpenAI Agents SDK的实时层如何映射到OpenAI Realtime API，以及 Python SDK 在此基础上增加的额外行为。

!!! note "从这里开始"

    如果要使用默认的 Python 路径，请先阅读[快速入门](quickstart.md)。如果正在确定应用应使用服务器端 WebSocket 还是 SIP，请阅读[实时传输](transport.md)。浏览器 WebRTC 传输不属于 Python SDK。

## 概述 {#overview}

实时智能体与Realtime API保持长期连接，使模型可以增量处理文本和音频、以流式传输方式输出音频、调用工具并处理中断，而无须在每个轮次都重新发起请求。

主要 SDK 组件包括：

-   **RealtimeAgent**：一名实时专家的指令、工具、输出安全防护措施和任务转移
-   **RealtimeRunner**：将起始智能体连接到实时传输的会话工厂
-   **RealtimeSession**：发送输入、接收事件、跟踪历史记录和执行工具的实时会话
-   **RealtimeModel**：传输抽象。默认使用OpenAI的服务器端 WebSocket 实现。

## 会话生命周期 {#session-lifecycle}

典型的实时会话如下：

1. 创建一个或多个 `RealtimeAgent`。
2. 使用起始智能体创建 `RealtimeRunner`。
3. 调用 `await runner.run()` 获取 `RealtimeSession`。
4. 使用 `async with session:` 或 `await session.enter()` 进入会话。
5. 使用 `send_message()` 或 `send_audio()` 发送用户输入。
6. 迭代会话事件，直到对话结束。

与纯文本运行不同，`runner.run()` 不会立即生成最终结果。它会返回一个实时会话对象，使本地历史记录、后台工具执行、安全防护措施状态和当前智能体配置与传输层保持同步。

默认情况下，`RealtimeRunner` 使用 `OpenAIRealtimeWebSocketModel`，因此默认的 Python 路径是通过服务器端 WebSocket 连接到Realtime API。如果传入其他 `RealtimeModel`，仍会使用相同的会话生命周期和智能体功能，但连接机制可以不同。

当Realtime API服务器正常关闭默认 WebSocket 连接时，模型传输会发出一个 `disconnected` [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent]，随后发出一个 [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent]。`RealtimeSession` 会在 `raw_model_event` 中转发这两个事件，处理完已进入队列的事件，然后结束异步迭代且不引发异常。由调用方发起的 `session.close()` 不会生成这些服务器断开连接事件。意外的 WebSocket 故障仍会进入会话的异常处理路径，而不会像服务器正常关闭那样结束迭代。

## 智能体和会话配置 {#agent-and-session-configuration}

`RealtimeAgent` 的范围有意设置得比常规 `Agent` 类型更窄：

-   模型选择在会话级别配置，而不是按智能体配置。
-   不支持 structured outputs。
-   可以配置语音，但在会话已经生成语音音频后无法更改。
-   实时智能体支持指令、函数工具、任务转移和输出安全防护措施。
-   `RealtimeSession` 不会调用传递给 `RealtimeAgent` 的生命周期钩子。`RealtimeRunner` 不接受运行钩子。

如需观察模型响应、工具调用和任务转移，请迭代[会话事件](#events-history-and-interruptions)。如需决定函数工具是否可以运行，请使用[工具审批](#tool-approvals)。`tool_start` 事件不会暂停执行。

`RealtimeSessionModelSettings` 同时支持较新的嵌套 `audio` 配置和较旧的扁平别名。新代码应优先使用嵌套形式；对于新的实时智能体，请从 `gpt-realtime-2.1` 开始：

```python
runner = RealtimeRunner(
    starting_agent=agent,
    config={
        "model_settings": {
            "model_name": "gpt-realtime-2.1",
            "audio": {
                "input": {
                    "format": "pcm16",
                    "transcription": {"model": "gpt-4o-mini-transcribe"},
                    "turn_detection": {"type": "semantic_vad", "interrupt_response": True},
                },
                "output": {"format": "pcm16", "voice": "ash"},
            },
            "tool_choice": "auto",
        }
    },
)
```

实用的会话级设置包括：

-   `audio.input.format`、`audio.output.format`
-   `audio.input.transcription`
-   `audio.input.noise_reduction`
-   `audio.input.turn_detection`
-   `audio.output.voice`、`audio.output.speed`
-   `output_modalities`
-   `tool_choice`
-   `tracing`

`RealtimeRunner(config=...)` 上实用的运行级设置包括：

-   `async_tool_calls`
-   `output_guardrails`
-   `guardrails_settings.debounce_text_length`
-   `tool_error_formatter`
-   `tracing_disabled`

如需查看完整的类型化接口，请参阅 [`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] 和 [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings]。

### 输入转录设置 {#input-transcription-settings}

在 `audio.input.transcription` 下配置输入转录。使用 `gpt-live-transcribe` 获取低延迟的增量转录；或者，在提交音频轮次后才应开始转录，或应用需要输出检测到的语言时，通过 WebSocket 使用 `gpt-transcribe`。Agents SDK会在嵌套会话配置中转发模型特定的 GA 转录设置：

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

对于 `gpt-live-transcribe`，`prompt` 提供自由格式的录音上下文，`keywords` 列出音频中可能出现的字面术语，`languages` 列出预期输入语言。此模型使用复数形式的 `languages`，而不是单数形式的 `language`；不要同时发送这两个字段。

此 SDK 固定使用的OpenAI客户端版本仅在搭配 `gpt-realtime-whisper` 时支持 `delay`。按以下方式配置该模型在延迟和准确率之间的权衡：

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

`delay` 设置接受 `minimal`、`low`、`medium`、`high` 或 `xhigh`。较低的值可以更早生成部分文本，而较高的值会为转录模型提供更多音频上下文，并可能提高识别准确率。请使用具有代表性的音频进行基准测试，不要假定任何级别都有固定的时序表现。

仅当提交音频轮次后才应开始转录，或应用需要输出检测到的语言时，才在通过 WebSocket 连接的实时会话中使用 `gpt-transcribe`。该模型会自动将之前已转录的轮次用作上下文。`gpt-transcribe` 完成事件会在其 `languages` 输出字段中报告检测到的语言。此输出字段不同于上面所示的 `gpt-live-transcribe` 预期语言输入。

将 `audio.input.turn_detection` 设置为 `None` 会禁用自动轮次检测。随后，应用必须按照[手动响应控制](#manual-response-control)中的说明提交音频轮次并控制响应创建。有关模型行为、验证规则和延迟指导，请参阅OpenAI API的[实时转录指南](https://developers.openai.com/api/docs/guides/realtime-transcription)。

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

结构化消息是在实时对话中加入图像输入的主要方式。[`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py) 中的示例 Web 演示会以这种方式转发 `input_image` 消息。

### 音频输入 {#audio-input}

使用 [`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio] 以流式传输方式发送原始音频字节：

```python
await session.send_audio(audio_bytes)
```

如果禁用了服务器端轮次检测，则需要自行标记轮次边界。高级便捷方式如下：

```python
await session.send_audio(audio_bytes, commit=True)
```

如果需要更底层的控制，也可以通过底层模型传输直接发送 Realtime API 客户端事件，例如 `input_audio_buffer.commit`。

### 手动响应控制 {#manual-response-control}

`session.send_message()` 会通过高级路径发送用户输入，并为你启动响应。在某些配置中，原始音频缓冲**不会**自动执行相同操作。

在Realtime API层面，手动轮次控制是指发送一个 `session.update` 事件，将 `turn_detection` 设置为 `null`，然后自行发送 `input_audio_buffer.commit` 和 `response.create`。

如果正在手动管理轮次，可以通过模型传输发送原始客户端事件：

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

此模式适用于以下情况：

-   已禁用 `turn_detection`，并且你希望自行决定模型何时响应
-   希望在触发响应前检查用户输入或对其设置门控
-   需要为带外响应使用自定义提示词

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py) 中的 SIP 代码示例使用原始 `response.create` 强制发送开场问候。

## 事件、历史记录和中断 {#events-history-and-interruptions}

`RealtimeSession` 会发出更高级别的 SDK 事件，同时仍会在需要时转发原始模型事件。

重要的会话事件包括：

-   `audio`、`audio_end`、`audio_interrupted`
-   `agent_start`、`agent_end`
-   `tool_start`、`tool_end`、`tool_approval_required`
-   `handoff`
-   `history_added`、`history_updated`
-   `guardrail_tripped`
-   `input_audio_timeout_triggered`
-   `error`
-   `raw_model_event`

对 UI 状态最有用的事件通常是 `history_added` 和 `history_updated`。它们会以 `RealtimeItem` 对象形式公开会话的本地历史记录，其中包括用户消息、助手消息和工具调用。

### 用量统计 {#usage-accounting}

当已完成的模型响应包含用量信息时，SDK 的OpenAI `RealtimeModel` 传输会在 `raw_model_event` 中发出一个 [`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent]。其 `usage` 字段包含该响应的 token 数量，而 `input_tokens_details` 和 `output_tokens_details` 则提供可选的模态细分。

会话还会将每个响应的用量添加到共享的 [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage]。在后续的高级事件（例如 `agent_end`）中，从 `event.info.context.usage` 读取该信息，即可检查实时会话的累计用量。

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

仅当模型提供方在已完成的响应中包含用量信息时，才会报告用量。累计值涵盖该 `RealtimeSession` 收到的响应；它不是跨会话总计。

### 中断和播放跟踪 {#interruptions-and-playback-tracking}

使用内置OpenAI Realtime传输时，`await session.interrupt()` 会请求取消当前模型响应，包括纯文本响应。如果应用会缓冲音频，请在会话发出 `audio_interrupted` 时停止本地播放。

对于低延迟本地播放，默认播放跟踪器通常已经足够。在远程或延迟播放场景中，尤其是电话场景，请使用 [`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker]，以便在实际播放位置截断被中断的响应，而不是假设已经听完所有已生成的音频。

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py) 中的 Twilio 代码示例展示了此模式。

中断响应不会取消正在运行的函数工具，也不会撤销其影响。使用 `async_tool_calls=True`（默认值）时，会话会在后台运行该工具。模型可以在 SDK 发送工具结果之前回复后续消息。工具运行期间，SDK 不会发送占位结果。使用 `async_tool_calls=False` 时，会话在处理函数调用期间会等待工具完成，这可能会延迟回复。

例如，为每笔退款分配一个 ID，以便应用通过支付服务查询。如果用户要求停止退款，请立即确认停止请求。在报告结果或重试之前，先按 ID 检查退款。即使服务中尚无记录，工具仍可能提交退款。当结果未知时，请告知用户正在检查，并且不要重试。

## 工具、审批、任务转移和安全防护措施 {#tools-approvals-handoffs-and-guardrails}

### 函数工具 {#function-tools}

实时智能体支持在实时对话期间使用函数工具：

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

函数工具可以要求在执行前进行人工审批。发生这种情况时，会话会发出 `tool_approval_required`，并暂停工具运行，直到调用 `approve_tool_call()` 或 `reject_tool_call()`。

如果工具还有输入安全防护措施，这些安全防护措施会在审批后、执行前立即运行。若要在发出审批事件前运行这些安全防护措施，请使用 `RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})` 创建运行器。通过此预审批检查的调用在审批后、执行前仍会再次接受检查。

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

有关具体的服务器端审批循环，请参阅 [`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py)。[人工介入](../human_in_the_loop.md)文档也会指向此流程。

### 任务转移 {#handoffs}

实时任务转移允许一个智能体将实时对话转交给另一名专家：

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

直接用作任务转移的 `RealtimeAgent` 对象会被自动封装，而 `realtime_handoff(...)` 可用于自定义名称、描述、验证、回调和可用性。实时任务转移**不**支持常规任务转移的 `input_filter`。

### 安全防护措施 {#guardrails}

实时智能体支持针对智能体响应的输出安全防护措施，以及针对函数工具调用的输入安全防护措施。输出安全防护措施检查采用防抖机制：每次检查都针对累积的输出文本和音频转录增量运行，而不是针对每个部分增量运行，并且会发出 `guardrail_tripped`，而不是引发异常。单个增量最多安排一次检查。如果该增量跨越多个 `debounce_text_length` 边界，SDK 会将下一个边界推进到所有这些边界之后，而不会在后续出现较小增量时安排补偿检查。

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

当实时输出安全防护措施在音频转录上触发时，会话会中断当前响应，强制执行 `response.cancel`，发出 `guardrail_tripped`，并发送一条指出已触发安全防护措施的后续用户消息，以便模型生成替代响应。音频播放器仍应监听 `audio_interrupted` 并立即停止本地播放，因为触发时可能已有部分音频进入缓冲区。使用内置OpenAI Realtime传输时，如果安全防护措施检查在其所检查的响应结束后才完成，会话只会中断该响应的缓冲播放，不会取消之后开始的任何响应。对于纯文本输出，会话会改为发送一个限定于该响应的 `response.cancel`；由于没有音频播放需要停止，因此不会发出 `audio_interrupted`。使用内置OpenAI Realtime模型时，纯文本路径也会发出相同的 `guardrail_tripped` 事件和后续用户消息。

自定义 `RealtimeModel` 传输必须遵循 `RealtimeModelSendInterrupt.response_id` 和 `playback_only`，才能提供相同的限定源响应范围的音频中断行为。它们还必须重写 `RealtimeModel.send_event_if()`，以支持纯文本输出路径的恢复消息。实现必须在传输实际提交事件的边界重新检查所提供的条件，或者将条件检查与事件提交串行执行。默认实现会安全地跳过恢复消息，因为如果只检查一次条件，然后单独发送事件，那么在检查与事件提交之间可能会开始另一个响应；响应取消和 `guardrail_tripped` 事件仍会发生。

## SIP 和电话 {#sip-and-telephony}

Python SDK 通过 [`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel] 提供一流的 SIP 附加流程。

当呼叫通过 Realtime Calls API 到达，并且你希望将智能体会话附加到由此产生的 `call_id` 时，请使用此流程：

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

如果需要先接听呼叫，并希望接听载荷与根据智能体生成的会话配置保持一致，请使用 `OpenAIRealtimeSIPModel.build_initial_session_payload(...)`。完整流程请参阅 [`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py)。

## 底层访问和自定义端点 {#low-level-access-and-custom-endpoints}

可以通过 `session.model` 访问底层传输对象。

以下情况可使用此方式：

-   通过 `session.model.add_listener(...)` 使用自定义监听器
-   使用原始客户端事件，例如 `response.create` 或 `session.update`
-   通过 `model_config` 自定义处理 `url`、`headers` 或 `api_key`
-   使用 `call_id` 附加到现有实时呼叫

`RealtimeModelConfig` 支持：

-   `api_key`
-   `url`
-   `headers`
-   `initial_model_settings`
-   `playback_tracker`
-   `call_id`

此仓库随附的 `call_id` 代码示例使用 SIP。更广泛的Realtime API还会在某些服务器端控制流程中使用 `call_id`，但此处未将这些流程打包为 Python 代码示例。

连接 Azure OpenAI 时，请传入 GA Realtime 端点 URL 和显式请求头。例如：

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"api-key": "<your-azure-api-key>"},
    }
)
```

对于基于 token 的身份验证，请在 `headers` 中使用 bearer token：

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"authorization": f"Bearer {token}"},
    }
)
```

如果传入 `headers`，SDK 不会自动添加 `Authorization`。请避免将旧版 beta 路径（`/openai/realtime?api-version=...`）用于实时智能体。

## 延伸阅读 {#further-reading}

-   [实时传输](transport.md)
-   [快速入门](quickstart.md)
-   [OpenAI Realtime对话](https://developers.openai.com/api/docs/guides/realtime-conversations/)
-   [OpenAI Realtime服务器端控制](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
-   [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)