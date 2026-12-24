---
search:
  exclude: true
---
# 管线与工作流

[`VoicePipeline`][agents.voice.pipeline.VoicePipeline] 是一个类，可帮助你轻松将智能体工作流转化为语音应用。你只需传入要运行的工作流，管线便会负责转录输入音频、检测音频何时结束、在适当的时机调用工作流，并将工作流的输出转换回音频。

```mermaid
graph LR
    %% Input
    A["🎤 Audio Input"]

    %% Voice Pipeline
    subgraph Voice_Pipeline [Voice Pipeline]
        direction TB
        B["Transcribe (speech-to-text)"]
        C["Your Code"]:::highlight
        D["Text-to-speech"]
        B --> C --> D
    end

    %% Output
    E["🎧 Audio Output"]

    %% Flow
    A --> Voice_Pipeline
    Voice_Pipeline --> E

    %% Custom styling
    classDef highlight fill:#ffcc66,stroke:#333,stroke-width:1px,font-weight:700;

```

## 管线配置 {#configuring-a-pipeline}

创建管线时，可以配置以下内容：

1. [`workflow`][agents.voice.workflow.VoiceWorkflowBase]，即每次新音频转录完成后运行的代码。
2. 使用的 [`speech-to-text`][agents.voice.model.STTModel] 和 [`text-to-speech`][agents.voice.model.TTSModel] 模型。
3. [`config`][agents.voice.pipeline_config.VoicePipelineConfig]，可用于配置以下内容：
    - 模型提供程序，可将模型名称映射到相应的模型
    - 追踪，包括是否禁用追踪、是否上传音频文件、工作流名称、追踪 ID 等
    - TTS 和 STT 模型的设置，如提示词、语言和所用的数据类型

### 单智能体工作流的应用上下文传递 {#pass-application-context-to-a-single-agent-workflow}

当语音智能体、其工具或生命周期钩子需要应用状态或依赖项时，可将 `context` 传给 [`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow]：

```python
from dataclasses import dataclass

from agents import Agent
from agents.voice import SingleAgentVoiceWorkflow, VoicePipeline


@dataclass
class VoiceContext:
    user_id: str


agent = Agent[VoiceContext](name="Voice assistant")
workflow = SingleAgentVoiceWorkflow(
    agent,
    context=VoiceContext(user_id="user-123"),
)
pipeline = VoicePipeline(workflow=workflow)
```

工作流会将同一个上下文对象传递给它启动的每次智能体运行，包括后续转录轮次中的运行。工具和生命周期钩子通过 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] 接收该对象。上下文仅保留在应用本地，不会发送给模型。有关类型和生命周期的指导，请参阅[上下文管理](../context.md)。

### 工具结果的直接播报 {#speak-a-direct-tool-answer}

[`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow] 会将模型以流式传输方式输出的文本发送给语音模型。如果 `tool_use_behavior="stop_on_first_tool"` 在运行结束时只返回工具结果，工作流就不会输出语音。保留默认的 `"run_llm_again"`，让模型生成回复。

要跳过第二次模型调用，请实现 [`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase]，并用 yield 返回你希望用户听到的文本。工具结果可能包含内部细节，因此请有选择地播报。

此工作流回答有关服务台开放时间的问题。它会等待运行结束，保存对话历史记录，然后只播报开放时间。

```python
from collections.abc import AsyncIterator

from agents import Agent, ModelSettings, Runner
from agents.decorators import tool
from agents.voice import VoicePipeline, VoiceWorkflowBase

HOURS_ANSWER = "The desk closes at six."


@tool
def lookup_hours() -> str:
    """Return the help desk hours."""
    return HOURS_ANSWER


class HoursWorkflow(VoiceWorkflowBase):
    def __init__(self):
        self.agent = Agent(
            name="Help desk",
            tools=[lookup_hours],
            model_settings=ModelSettings(tool_choice="required"),
            tool_use_behavior="stop_on_first_tool",
        )
        self.history = []

    async def run(self, transcription: str) -> AsyncIterator[str]:
        self.history.append({"role": "user", "content": transcription})
        result = await Runner.run(self.agent, self.history)
        self.history = result.to_input_list()
        if result.final_output == HOURS_ANSWER:
            yield result.final_output


pipeline = VoicePipeline(workflow=HoursWorkflow())
```

### OpenAI语音模型配置 {#configure-openai-speech-models}

从 `openai-agents` 的 `0.28.0` 版本开始，`VoicePipeline` 的默认OpenAI提供程序使用 `gpt-realtime-2.1-mini` 进行文本转语音。省略 `tts_model` 或将其设为 `"gpt-realtime-2.1-mini"`，即可使用Realtime API。提供程序会为每个文本片段建立一个 Realtime 连接。实际播报的内容可能与输入文本不同。如果应用要求逐字播报，请传入满足此要求的自定义 [`TTSModel`][agents.voice.model.TTSModel]。

如果你使用的是较早版本，或显式设置了 `tts_model="gpt-4o-mini-tts"`，请在[2027 年 1 月 6 日停止服务](https://developers.openai.com/api/docs/deprecations)之前升级到 `0.28.0` 或更高版本，并移除旧的模型覆盖设置。除 `gpt-realtime-2.1-mini` 外，内置提供程序对所有模型名称都使用 Speech API。

通过 `VoicePipelineConfig` 传入 [`STTModelSettings`][agents.voice.model.STTModelSettings] 和 [`TTSModelSettings`][agents.voice.model.TTSModelSettings]，即可配置默认的OpenAI语音模型：

```python
from agents.voice import STTModelSettings, TTSModelSettings, VoicePipeline, VoicePipelineConfig

config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        language="en",
        prompt="A customer support call about product AC-42.",
    ),
    tts_settings=TTSModelSettings(
        voice="marin",
    ),
)
pipeline = VoicePipeline(workflow=workflow, config=config)
```

对于完整音频输入，`STTModelSettings.language` 和 `prompt` 会传入转录请求。对于 [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput]，配置 WebSocket 会话时，OpenAI转录会话还会接收 `language`、`prompt`，以及仅用于流式传输的 `languages` 和 `keywords` 设置。`gpt-transcribe` 和 `gpt-live-transcribe` 使用 `languages`（预期输入语言列表）和 `keywords`（音频中可能出现的原样词语列表）。如果设置了 `languages`，则它优先于 `language`。否则，这两个模型会收到 SDK 中单个 `language` 值，该值作为仅含一个元素的 `languages` 列表传入。其他转录模型仍会接收单值字段 `language`。请使用 API 支持的语言代码，并用 `prompt` 描述录音内容或录制场景，而不是复述转录任务。关键词仅用于提示转录，并不要求出现在输出中。请参阅OpenAI的[转录上下文指南](https://developers.openai.com/api/docs/guides/transcription#improve-transcription-quality)。

如果流式转录需要在预期语言之间切换，请显式配置仅用于流式传输的字段：

```python
config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        languages=["en", "es"],
        keywords=["AC-42", "Agents SDK"],
        prompt="A customer support call about product AC-42.",
    ),
)
```

`TTSModelSettings.dtype` 接受可解析为本机字节序的 `int16` 或 `float32` 的 NumPy dtype 写法，包括 `np.int16`、`np.float32`、`"int16"`、`"float32"`，以及 `"f4"` 等别名。如果指定了其他 dtype 或非本机字节序，管线在转换流式传输的 TTS 音频时会引发 [`UserError`][agents.exceptions.UserError]。

对于默认的 Realtime 模型，可使用 `ash`（默认值）、`marin` 或 `cedar` 等音色。如果设置 `TTSModelSettings.speed`，请选择 `0.25` 到 `1.5` 范围内的值。使用此模型时，提供程序不接受 `fable`、`onyx` 和 `nova`。有关各模型支持的选项，请参阅[音色选项](https://developers.openai.com/api/docs/guides/text-to-speech#voice-options)。有权使用OpenAI自定义音色的组织也可以传入自定义音色 ID：

```python
config = VoicePipelineConfig(
    tts_settings=TTSModelSettings(
        voice={"id": "voice_123abc"},
    ),
)
```

自定义音色仅向符合条件的客户开放，且必须先通过OpenAI API 创建才能使用。有关访问权限、同意和创建方面的要求，请参阅OpenAI的[自定义音色指南](https://developers.openai.com/api/docs/guides/text-to-speech#custom-voices)。

[`OpenAIVoiceModelProvider`][agents.voice.models.openai_model_provider.OpenAIVoiceModelProvider] 使用为其配置的 `AsyncOpenAI` 客户端处理非流式转录请求、TTS 请求和流式 STT 连接。流式 STT 的 WebSocket 连接从该客户端获取端点、身份验证信息、默认请求头和默认查询参数。有关提供程序归属和优先级规则，请参阅 [API 密钥与客户端](../config.md#api-keys-and-clients)。

## 管线运行 {#running-a-pipeline}

你可以通过 [`run()`][agents.voice.pipeline.VoicePipeline.run] 方法运行管线，并以两种形式之一传入音频：

1. [`AudioInput`][agents.voice.input.AudioInput] 适用于已有完整音频输入、只需生成结果的情况。如果无需检测说话者何时说完，这种方式就很适用，例如处理预录音频，或在能明确判断用户何时说完的按键通话应用中使用。
2. [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] 适用于可能需要检测用户何时说完的情况。你可以在检测到音频片段时立即推送，语音管线会通过称为"活动检测"的机制，在适当的时机自动运行智能体工作流。

## 结果 {#results}

语音管线运行后会返回 [`StreamedAudioResult`][agents.voice.result.StreamedAudioResult] 对象。你可以通过该对象实时接收事件流。[`VoiceStreamEvent`][agents.voice.events.VoiceStreamEvent] 有以下几种类型：

1. [`VoiceStreamEventAudio`][agents.voice.events.VoiceStreamEventAudio]，包含一个音频片段。
2. [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle]，通知你轮次开始或结束等生命周期事件。
3. [`VoiceStreamEventError`][agents.voice.events.VoiceStreamEventError]，表示错误事件。

如果模型在检查点暂停，`SingleAgentVoiceWorkflow` 会引发 `UserError`。此时，用户可能已经听到了部分回复。要[保存并恢复运行](../running_agents.md#resume-in-another-process)，请实现自定义 [`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase]。

应用读取 [`StreamedAudioResult.stream()`][agents.voice.result.StreamedAudioResult.stream] 时，管线的终止性错误会以异常形式抛出。如果运行原本正常完成，但语音转文本会话关闭失败，结果流会抛出关闭错误，而不是无限期等待。如果当前轮次已经失败，且随后关闭转录会话也失败，结果流会保留原始的轮次错误作为主要错误。

```python
result = await pipeline.run(input)

async for event in result.stream():
    if event.type == "voice_stream_event_audio":
        # play audio
        pass
    elif event.type == "voice_stream_event_lifecycle":
        # lifecycle
        pass
    elif event.type == "voice_stream_event_error":
        # error
        pass
```

## 最佳实践 {#best-practices}

### 中断处理 {#interruptions}

目前，Agents SDK不为 [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] 提供内置中断处理。每检测到一个轮次，都会单独运行一次工作流。如果你想在应用中处理中断，可以监听 [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] 事件。`turn_started` 表示新轮次已完成转录，即将开始处理。`turn_ended` 会在相应轮次的所有音频都发送完毕后触发。你可以利用这些事件，在模型开始处理一个轮次时将说话者的麦克风静音，并在应用播放完该轮次的所有音频后解除静音。