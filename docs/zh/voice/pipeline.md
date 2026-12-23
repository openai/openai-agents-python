---
search:
  exclude: true
---
# 流水线与工作流

[`VoicePipeline`][agents.voice.pipeline.VoicePipeline] 是一个类，可让你轻松将智能体工作流转变为语音应用。你只需传入要运行的工作流，流水线就会负责转录输入音频、检测音频何时结束、在适当的时机调用工作流，并将工作流的输出转换回音频。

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

## 流水线配置 {#configuring-a-pipeline}

创建流水线时，可以配置以下几项：

1. [`workflow`][agents.voice.workflow.VoiceWorkflowBase]，即每次转录完新音频后运行的代码。
2. 要使用的 [`speech-to-text`][agents.voice.model.STTModel] 和 [`text-to-speech`][agents.voice.model.TTSModel] 模型。
3. [`config`][agents.voice.pipeline_config.VoicePipelineConfig]，可用于配置以下内容：
    - 模型提供方，可将模型名称映射到模型。
    - 追踪，包括是否禁用追踪、是否上传音频文件、工作流名称、追踪 ID 等。
    - TTS 和 STT 模型的设置，例如提示词、语言和所用的数据类型。

### 向单智能体工作流传递应用上下文 {#pass-application-context-to-a-single-agent-workflow}

当语音智能体、其工具或其生命周期钩子需要应用状态或依赖项时，请将 `context` 传给 [`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow]：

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

工作流会将同一个上下文对象传给它启动的每次智能体运行，包括后续转录轮次中的运行。工具和生命周期钩子通过 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] 获取该对象。上下文仅保留在应用本地，不会发送给模型。有关类型标注和生命周期的指导，请参阅[上下文管理](../context.md)。

### 直接朗读工具答案 {#speak-a-direct-tool-answer}

[`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow] 将模型以流式方式输出的文本发送给语音模型。如果 `tool_use_behavior="stop_on_first_tool"` 结束运行时只返回工具结果，工作流就不会发声。保留默认的 `"run_llm_again"`，让模型撰写回复。

要跳过第二次模型调用，请实现 [`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase]，并用 yield 产出你希望用户听到的文本。工具结果可能包含内部细节，因此请谨慎选择要朗读的内容。

此工作流回答有关服务台办公时间的问题。它会等待运行结束，保存对话历史记录，然后只朗读办公时间。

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

从 `openai-agents` 的 `0.28.0` 版本起，`VoicePipeline` 的默认OpenAI提供方使用 `gpt-realtime-2.1-mini` 进行文本转语音。省略 `tts_model` 或将其设为 `"gpt-realtime-2.1-mini"`，即可使用Realtime API。提供方会为每个文本片段建立一个 Realtime 连接。实际朗读的内容可能与输入文本不同。如果应用要求措辞完全一致，请传入满足该要求的自定义 [`TTSModel`][agents.voice.model.TTSModel]。

如果你使用的是更早的版本，或显式设置了 `tts_model="gpt-4o-mini-tts"`，请在[2027 年 1 月 6 日停用](https://developers.openai.com/api/docs/deprecations)前升级到 `0.28.0` 或更高版本，并移除旧的模型覆盖设置。除 `gpt-realtime-2.1-mini` 外，内置提供方对所有模型名称都使用 Speech API。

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

对于完整音频输入，`STTModelSettings.language` 和 `prompt` 会随转录请求一并发送。对于 [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput]，在配置 WebSocket 会话时，OpenAI转录会话还会接收 `language`、`prompt`，以及仅适用于流式传输的 `languages` 和 `keywords` 设置。`gpt-transcribe` 和 `gpt-live-transcribe` 使用 `languages`（预期输入语言列表）和 `keywords`（音频中可能出现的原样词语列表）。如果设置了 `languages`，它的优先级高于 `language`。否则，这两个模型会收到一个仅包含 SDK 中 `language` 值的 `languages` 列表。其他转录模型仍会接收单值字段 `language`。请使用 API 支持的语言代码，并用 `prompt` 描述录音或录音场景，而不是复述转录任务。关键词只是转录提示，并非必须出现在输出中。请参阅OpenAI的[转录上下文指南](https://developers.openai.com/api/docs/guides/transcription#improve-transcription-quality)。

如果希望流式转录能在多种预期语言之间切换，请显式配置仅适用于流式传输的字段：

```python
config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        languages=["en", "es"],
        keywords=["AC-42", "Agents SDK"],
        prompt="A customer support call about product AC-42.",
    ),
)
```

`TTSModelSettings.dtype` 接受可解析为本机字节序 `int16` 或 `float32` 的 NumPy dtype 写法，包括 `np.int16`、`np.float32`、`"int16"`、`"float32"`，以及 `"f4"` 等别名。如果使用其他 dtype 或非本机字节序，流水线转换流式 TTS 音频时会抛出 [`UserError`][agents.exceptions.UserError]。

对于默认的 Realtime 模型，可以使用 `ash`（默认）、`marin` 或 `cedar` 等音色。如果设置 `TTSModelSettings.speed`，请选择 `0.25` 到 `1.5` 范围内的值。使用此模型时，提供方不接受 `fable`、`onyx` 和 `nova`。有关各模型支持的音色，请参阅[音色选项](https://developers.openai.com/api/docs/guides/text-to-speech#voice-options)。有权使用OpenAI自定义音色的组织也可以传入自定义音色 ID：

```python
config = VoicePipelineConfig(
    tts_settings=TTSModelSettings(
        voice={"id": "voice_123abc"},
    ),
)
```

自定义音色仅对符合条件的客户开放，且必须通过OpenAI API 创建后才能使用。有关访问权限、授权同意和创建要求，请参阅OpenAI的[自定义音色指南](https://developers.openai.com/api/docs/guides/text-to-speech#custom-voices)。

[`OpenAIVoiceModelProvider`][agents.voice.models.openai_model_provider.OpenAIVoiceModelProvider] 使用为其配置的 `AsyncOpenAI` 客户端发起非流式转录请求、TTS 请求以及流式 STT 连接。流式 STT 的 WebSocket 连接会从该客户端获取端点、身份验证信息、默认请求头和默认查询参数。有关提供方的所有权和优先级规则，请参阅 [API 密钥和客户端](../config.md#api-keys-and-clients)。

## 流水线运行 {#running-a-pipeline}

可以通过 [`run()`][agents.voice.pipeline.VoicePipeline.run] 方法运行流水线。该方法接受两种形式的音频输入：

1. [`AudioInput`][agents.voice.input.AudioInput] 适用于已有完整音频、只需生成结果的情况。如果不需要检测说话者何时说完，就可以使用这种方式，例如处理预录音频，或在用户何时说完很明确的按键通话应用中使用。
2. [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] 适用于可能需要检测用户何时说完的情况。你可以在检测到音频时逐块推送，语音流水线会通过称为“活动检测”的过程，在适当的时机自动运行智能体工作流。

## 结果 {#results}

语音流水线的运行结果是一个 [`StreamedAudioResult`][agents.voice.result.StreamedAudioResult] 对象，可让你以流式方式接收实时发生的事件。[`VoiceStreamEvent`][agents.voice.events.VoiceStreamEvent] 有以下几种类型：

1. [`VoiceStreamEventAudio`][agents.voice.events.VoiceStreamEventAudio]，包含一个音频块。
2. [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle]，用于通知轮次开始或结束等生命周期事件。
3. [`VoiceStreamEventError`][agents.voice.events.VoiceStreamEventError]，表示错误事件。

终止流水线的错误会在应用消费 [`StreamedAudioResult.stream()`][agents.voice.result.StreamedAudioResult.stream] 时抛出。如果运行过程没有其他错误，但语音转文本的转录会话未能关闭，流会抛出该关闭错误，而不是无限期等待。如果轮次已失败，且关闭转录会话时也发生错误，流会保留原始的轮次错误作为主要错误。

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

Agents SDK目前未为 [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput] 提供内置的中断处理机制。每个检测到的轮次都会触发一次独立的工作流运行。如果想在应用内处理中断，可以监听 [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] 事件。`turn_started` 表示新一轮输入已转录完毕，处理即将开始。`turn_ended` 会在对应轮次的全部音频发送后触发。你可以利用这些事件，在模型开始处理一个轮次时将说话者的麦克风静音，并在应用播放完该轮次的所有音频后取消静音。