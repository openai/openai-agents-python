---
search:
  exclude: true
---
# 快速入门

Python SDK 中的实时智能体是基于 Realtime API 构建的低延迟服务端智能体，通过 WebSocket 进行通信。

!!! note "Python SDK 的传输范围"

    Python SDK **不**提供浏览器端 WebRTC 传输。本页仅介绍由 Python 管理、通过服务端 WebSocket 建立的实时会话。此 SDK 适用于服务端编排、工具、审批和电话集成。另请参阅[实时传输](transport.md)。

## 前置条件 {#prerequisites}

- Python 3.10 或更高版本
- OpenAI API 密钥
- 对 OpenAI Agents SDK 有基本了解

## 安装 {#installation}

如果尚未安装 OpenAI Agents SDK，请先安装：

```bash
pip install openai-agents
```

## 服务端实时会话的创建 {#create-a-server-side-realtime-session}

### 1. 导入实时组件 {#1-import-the-realtime-components}

```python
import asyncio

from agents.realtime import RealtimeAgent, RealtimeRunner
```

### 2. 定义起始智能体 {#2-define-the-starting-agent}

```python
agent = RealtimeAgent(
    name="Assistant",
    instructions="You are a helpful voice assistant. Keep responses short and conversational.",
)
```

### 3. 配置运行器 {#3-configure-the-runner}

编写新代码时，建议采用 `audio.input` / `audio.output` 的嵌套会话设置结构。创建新的实时智能体时，建议先使用 `gpt-realtime-2.1`。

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
                    "turn_detection": {
                        "type": "semantic_vad",
                        "interrupt_response": True,
                    },
                },
                "output": {
                    "format": "pcm16",
                    "voice": "ash",
                },
            },
        }
    },
)
```

### 4. 启动会话并发送输入 {#4-start-the-session-and-send-input}

`runner.run()` 返回一个 `RealtimeSession`。进入会话上下文时会建立连接。

```python
async def main() -> None:
    session = await runner.run()

    async with session:
        await session.send_message("Say hello in one short sentence.")

        async for event in session:
            if event.type == "audio":
                # Forward or play event.audio.data.
                pass
            elif event.type == "history_added":
                print(event.item)
            elif event.type == "agent_end":
                # One assistant turn finished.
                break
            elif event.type == "error":
                print(f"Error: {event.error}")


if __name__ == "__main__":
    asyncio.run(main())
```

`session.send_message()` 接受普通字符串或结构化实时消息。要发送原始音频数据块，请使用 [`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio]。

## 本快速入门未涵盖的内容 {#what-this-quickstart-does-not-include}

- 麦克风采集和扬声器播放代码。请参阅 [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime) 中的实时智能体代码示例。
- SIP / 电话接入流程。请参阅[实时传输](transport.md)和 [SIP 章节](guide.md#sip-and-telephony)。

## 关键设置 {#key-settings}

基本会话正常运行后，通常接下来会用到以下设置：

- `model_name`
- `audio.input.format`、`audio.output.format`
- `audio.input.transcription`
- `audio.input.noise_reduction`
- `audio.input.turn_detection`，用于自动轮次检测
- `audio.output.voice`
- `tool_choice`、`tracing`
- `async_tool_calls`、`tool_execution.pre_approval_tool_input_guardrails`、`guardrails_settings.debounce_text_length`、`tool_error_formatter`

`input_audio_format`、`output_audio_format`、`input_audio_transcription` 和 `turn_detection` 等旧版扁平别名仍可使用，但新代码建议采用嵌套的 `audio` 设置。

要手动控制对话轮次，请使用[实时智能体指南](guide.md#manual-response-control)中介绍的底层 `session.update` / `input_audio_buffer.commit` / `response.create` 流程。

有关完整的配置结构，请参阅 [`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig] 和 [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings]。

## 连接选项 {#connection-options}

在环境变量中设置 API 密钥：

```bash
export OPENAI_API_KEY="your-api-key-here"
```

也可以在启动会话时直接传入密钥：

```python
session = await runner.run(model_config={"api_key": "your-api-key"})
```

`model_config` 还支持以下选项：

- `url`: 自定义 WebSocket 端点
- `headers`: 自定义请求头
- `call_id`: 接入现有实时通话。本仓库介绍的是 SIP 接入流程。
- `playback_tracker`: 报告用户实际听到了多长时间的音频

如果显式传入 `headers`，SDK **不会**自动添加 `Authorization` 请求头。

连接 Azure OpenAI 时，请将 `model_config["url"]` 设置为正式发布（GA）的 Realtime 端点 URL，并显式传入请求头。使用实时智能体时，请避免使用旧版 beta 路径（`/openai/realtime?api-version=...`）。有关详细信息，请参阅[实时智能体指南](guide.md#low-level-access-and-custom-endpoints)。

## 后续步骤 {#next-steps}

- 阅读[实时传输](transport.md)，了解如何在服务端 WebSocket 和 SIP 之间选择。
- 阅读[实时智能体指南](guide.md)，了解生命周期、结构化输入、审批、任务转移、安全防护措施和底层控制。
- 浏览 [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime) 中的代码示例。