---
search:
  exclude: true
---
# 实时传输

本页帮助你确定如何在 Python 应用中集成实时智能体。

!!! note "Python SDK 的适用范围"

    Python SDK **不包含**浏览器 WebRTC 传输支持。本页仅介绍 Python SDK 的传输选项：服务端 WebSocket 和 SIP 接入流程。浏览器 WebRTC 属于独立的平台主题，请参阅官方[通过 WebRTC 使用Realtime API](https://developers.openai.com/api/docs/guides/realtime-webrtc/)指南。

## 选型指南 {#decision-guide}

| 目标 | 从这里开始 | 原因 |
| --- | --- | --- |
| 构建由服务器管理的实时应用 | [快速入门](quickstart.md) | Python 的默认方案是使用由 `RealtimeRunner` 管理的服务端 WebSocket 会话。 |
| 了解如何选择传输方式和部署架构 | 本页 | 在确定传输方式或部署架构之前，请先阅读本页。 |
| 将智能体接入电话或 SIP 通话 | [实时指南](guide.md)和[`examples/realtime/twilio_sip`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip) | 此仓库提供了一个由 `call_id` 驱动的 SIP 接入流程。 |

## 默认的 Python 传输方式：服务端 WebSocket {#server-side-websocket-is-the-default-python-path}

除非你传入自定义的 `RealtimeModel`，否则 `RealtimeRunner` 会使用 `OpenAIRealtimeWebSocketModel`。

因此，标准的 Python 架构如下：

1. 你的 Python 服务创建一个 `RealtimeRunner`。
2. `await runner.run()` 返回一个 `RealtimeSession`。
3. 将 `RealtimeSession` 用作异步上下文管理器，进入上下文后发送文本、结构化消息或音频。
4. 处理 `RealtimeSessionEvent` 条目，并将音频或转录文本转发给你的应用。

主演示应用、CLI 代码示例和 Twilio Media Streams 代码示例均采用此架构：

-   [`examples/realtime/app`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app)
-   [`examples/realtime/cli`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/cli)
-   [`examples/realtime/twilio`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio)

如果你的服务器负责管理音频处理流程、工具执行、审批流程和历史记录，请采用此方案。

### 自定义模型中的工具调用完成机制 {#complete-tool-calls-in-a-custom-model}

如果你的自定义模型使用 `OpenAIRealtimeWebSocketModel` 发送工具输出，请在发出[`RealtimeModelToolCallEvent`][agents.realtime.model_events.RealtimeModelToolCallEvent]时设置两个 ID。

-   将 `id` 设为 `item_id` 的值；该值来自你之前在 `RealtimeModelItemUpdatedEvent` 中发出的 `in_progress` 工具调用。`RealtimeSession` 使用此条目 ID，将待完成的条目替换为包含输出的已完成条目。你可以在 `history_updated` 事件中看到结果。
-   将 `call_id` 设为函数调用 ID。WebSocket 模型会在 `function_call_output` 条目中将此值作为 `call_id` 发送。

如果你的网关对这两种用途使用同一个 ID，请将两个字段设为同一个值。如果省略 `id`，即使模型已发送输出，原条目也可能仍处于 `in_progress` 状态。这既适用于自动执行的调用，也适用于手动批准的调用。

如果自定义的 `RealtimeModel` 自行管理历史记录更新，并单独跟踪待完成的条目，则可以省略 `id`。要更新会话历史记录，请发出具有相同 `item_id` 的已完成条目。

### WebSocket 底层连接调优 {#low-level-websocket-tuning}

如果需要调整底层服务端 WebSocket 连接，请将 `transport_config` 传给 `OpenAIRealtimeWebSocketModel`：

```python
from agents.realtime import (
    OpenAIRealtimeWebSocketModel,
    RealtimeAgent,
    RealtimeRunner,
)

agent = RealtimeAgent(name="Assistant")
model = OpenAIRealtimeWebSocketModel(
    transport_config={
        "ping_interval": 20.0,
        "ping_timeout": 60.0,
        "handshake_timeout": 30.0,
        "max_size": 8 * 1024 * 1024,
    }
)
runner = RealtimeRunner(starting_agent=agent, model=model)
```

支持以下选项：

-   `ping_interval`：客户端发送保活 ping 的间隔（秒）。设为 `None` 可禁用 ping。
-   `ping_timeout`：断开连接前等待 pong 的时长（秒）。设为 `None` 可允许 pong 延迟返回，而不触发心跳超时。
-   `handshake_timeout`：等待初始连接握手完成的时长（秒）。
-   `max_size` 用于设置每条传入 WebSocket 消息的大小上限（字节）。默认值为 8 MiB。如果消息超出上限，客户端会关闭连接。将 `max_size` 设为 `None` 可取消此限制。

这些设置用于配置客户端连接，而非Realtime API会话。端点、身份验证、通话接入和播放设置仍应通过 `RealtimeModelConfig` 配置。

## 电话接入方式：SIP {#sip-attach-is-the-telephony-path}

在此仓库所记录的电话接入流程中，Python SDK 通过 `call_id` 接入已有的实时通话。

此架构的流程如下：

1. OpenAI向你的服务发送 Webhook，例如 `realtime.call.incoming`。
2. 你的服务通过 Realtime Calls API 接听通话。
3. 你的 Python 服务启动一个 `RealtimeRunner(..., model=OpenAIRealtimeSIPModel())`。
4. 会话使用 `model_config={"call_id": ...}` 建立连接，随后像其他实时会话一样处理事件。

[`examples/realtime/twilio_sip`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip)展示了此架构。

Realtime API还在某些服务端控制模式中使用 `call_id`，但此仓库随附的接入代码示例采用 SIP。

## 浏览器 WebRTC：不在此 SDK 的支持范围内 {#browser-webrtc-is-outside-this-sdk}

如果你的应用以使用实时 WebRTC 的浏览器为主要客户端：

-   此用法不在本仓库的 Python SDK 文档范围内。
-   有关客户端流程和事件模型，请参阅官方的[通过 WebRTC 使用Realtime API](https://developers.openai.com/api/docs/guides/realtime-webrtc/)和[实时对话](https://developers.openai.com/api/docs/guides/realtime-conversations/)文档。
-   如果除了浏览器 WebRTC 客户端之外，还需要建立服务端旁路连接，请参阅官方的[实时服务端控制](https://developers.openai.com/api/docs/guides/realtime-server-controls/)指南。
-   此仓库不提供浏览器端的 `RTCPeerConnection` 抽象，也不提供可直接使用的浏览器 WebRTC 代码示例。

此仓库目前也没有提供将浏览器 WebRTC 与 Python 旁路连接结合使用的代码示例。

## 自定义端点和接入点 {#custom-endpoints-and-attach-points}

[`RealtimeModelConfig`][agents.realtime.model.RealtimeModelConfig] 中的传输配置选项可用于自定义默认传输行为：

-   `url`：覆盖 WebSocket 端点
-   `headers`：显式提供请求头，例如 Azure 身份验证请求头
-   `api_key`：直接或通过回调传入 API 密钥
-   `call_id`：接入已有的实时通话。此仓库文档中的代码示例采用 SIP。
-   `playback_tracker`：报告实际播放进度，以便处理打断

选定架构后，请参阅[实时智能体指南](guide.md)，详细了解会话生命周期和支持的功能。