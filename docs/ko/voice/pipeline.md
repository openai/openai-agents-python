---
search:
  exclude: true
---
# 파이프라인과 워크플로

[`VoicePipeline`][agents.voice.pipeline.VoicePipeline]은 에이전트 워크플로를 손쉽게 음성 앱으로 만들 수 있게 해 주는 클래스입니다. 실행할 워크플로를 전달하면 파이프라인이 입력 오디오를 전사하고, 오디오가 끝나는 시점을 감지하고, 적절한 시점에 워크플로를 호출한 다음, 워크플로의 출력을 다시 오디오로 변환합니다.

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

## 파이프라인 구성 {#configuring-a-pipeline}

파이프라인을 만들 때는 다음 항목을 설정할 수 있습니다.

1. 새 오디오가 전사될 때마다 실행되는 코드인 [`workflow`][agents.voice.workflow.VoiceWorkflowBase]
2. 사용할 [`speech-to-text`][agents.voice.model.STTModel] 및 [`text-to-speech`][agents.voice.model.TTSModel] 모델
3. 다음과 같은 항목을 구성할 수 있는 [`config`][agents.voice.pipeline_config.VoicePipelineConfig]
    - 모델 이름을 모델에 매핑할 수 있는 모델 공급자
    - 트레이싱 비활성화 여부, 오디오 파일 업로드 여부, 워크플로 이름, 트레이스 ID 등의 트레이싱 설정
    - 프롬프트, 언어, 사용할 데이터 타입 등의 TTS 및 STT 모델 설정

### 단일 에이전트 워크플로에 애플리케이션 컨텍스트 전달 {#pass-application-context-to-a-single-agent-workflow}

음성 에이전트나 해당 에이전트의 도구 또는 수명 주기 훅에 애플리케이션 상태나 종속성이 필요한 경우, [`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow]에 `context`를 전달합니다.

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

워크플로는 이후의 전사 턴을 포함해 자신이 시작하는 모든 에이전트 실행에 동일한 컨텍스트 객체를 전달합니다. 도구와 수명 주기 훅은 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]를 통해 이 객체를 받습니다. 컨텍스트는 애플리케이션 내부에만 유지되며 모델로 전송되지 않습니다. 타입 지정과 수명 주기에 관한 지침은 [컨텍스트 관리](../context.md)를 참조하세요.

### 도구 응답의 직접 음성 출력 {#speak-a-direct-tool-answer}

[`SingleAgentVoiceWorkflow`][agents.voice.workflow.SingleAgentVoiceWorkflow]는 모델이 스트리밍하는 텍스트를 음성 모델로 보냅니다. `tool_use_behavior="stop_on_first_tool"`에 의해 도구 결과만 남기고 실행이 종료되면 워크플로는 음성을 출력하지 않습니다. 모델이 답변을 작성하게 하려면 기본값인 `"run_llm_again"`을 유지하세요.

두 번째 모델 호출을 건너뛰려면 [`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase]를 구현하고 사용자에게 들려줄 텍스트를 생성하도록 합니다. 도구 결과에는 내부 정보가 포함될 수 있으므로 어떤 결과를 읽어 줄지 선별하세요.

이 워크플로는 헬프 데스크 운영 시간에 관한 질문에 답합니다. 실행이 끝날 때까지 기다린 뒤 대화 기록을 저장하고 운영 시간만 읽어 줍니다.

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

### OpenAI 음성 모델 구성 {#configure-openai-speech-models}

`openai-agents`의 `0.28.0` 버전부터 `VoicePipeline`의 기본 OpenAI 공급자는 텍스트 음성 변환에 `gpt-realtime-2.1-mini`를 사용합니다. Realtime API를 사용하려면 `tts_model`을 생략하거나 `"gpt-realtime-2.1-mini"`로 설정하세요. 공급자는 텍스트 세그먼트마다 Realtime 연결을 엽니다. 실제로 발화되는 내용은 입력 텍스트와 다를 수 있습니다. 애플리케이션에서 문구가 정확히 일치해야 한다면 해당 요구 사항을 충족하는 커스텀 [`TTSModel`][agents.voice.model.TTSModel]을 전달하세요.

이전 버전을 사용하거나 `tts_model="gpt-4o-mini-tts"`를 명시적으로 설정한 경우, [2027년 1월 6일 서비스 종료](https://developers.openai.com/api/docs/deprecations) 전에 `0.28.0` 이상으로 업그레이드하고 기존 모델 재정의 설정을 제거하세요. 기본 제공 공급자는 `gpt-realtime-2.1-mini`을 제외한 모든 모델 이름에 Speech API를 사용합니다.

기본 OpenAI 음성 모델을 구성하려면 `VoicePipelineConfig`를 통해 [`STTModelSettings`][agents.voice.model.STTModelSettings] 및 [`TTSModelSettings`][agents.voice.model.TTSModelSettings]를 전달하세요.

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

전체 오디오를 한 번에 입력하는 경우 `STTModelSettings.language` 및 `prompt`이 전사 요청에 전달됩니다. [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput]의 경우 WebSocket 세션을 구성할 때 OpenAI 전사 세션에 `language`, `prompt`와 스트리밍 전용 설정인 `languages` 및 `keywords`도 전달됩니다. `gpt-transcribe` 및 `gpt-live-transcribe`은 입력에 나올 것으로 예상되는 언어 목록인 `languages`와 오디오에 나올 수 있는 용어를 그대로 나열한 목록인 `keywords`를 사용합니다. `languages`이 설정되어 있으면 `language`보다 우선합니다. 그렇지 않으면 이 두 모델에는 SDK의 단일 `language` 값이 원소 하나짜리 `languages` 목록으로 전달됩니다. 다른 전사 모델에는 계속해서 단일 값을 받는 `language` 필드가 전달됩니다. API가 지원하는 언어 코드를 사용하고, `prompt`에는 전사 작업을 다시 설명하는 대신 녹음 내용이나 녹음 환경을 설명하세요. 키워드는 전사를 위한 힌트이며 출력에 반드시 포함되지는 않습니다. OpenAI [전사 컨텍스트 가이드](https://developers.openai.com/api/docs/guides/transcription#improve-transcription-quality)를 참조하세요.

예상 입력 언어가 전사 도중 바뀔 수 있는 스트리밍 전사에서는 스트리밍 전용 필드를 명시적으로 구성하세요.

```python
config = VoicePipelineConfig(
    stt_settings=STTModelSettings(
        languages=["en", "es"],
        keywords=["AC-42", "Agents SDK"],
        prompt="A customer support call about product AC-42.",
    ),
)
```

`TTSModelSettings.dtype`는 네이티브 바이트 순서의 `int16` 또는 `float32`로 해석되는 NumPy dtype 표기를 허용합니다. 여기에는 `np.int16`, `np.float32`, `"int16"`, `"float32"`과 `"f4"` 같은 별칭이 포함됩니다. 다른 dtype이나 네이티브가 아닌 바이트 순서를 사용하면 파이프라인이 스트리밍 TTS 오디오를 변환할 때 [`UserError`][agents.exceptions.UserError]가 발생합니다.

기본 Realtime 모델에는 `ash`(기본값), `marin`, `cedar`과 같은 음성을 사용하세요. `TTSModelSettings.speed`를 설정하는 경우 `0.25`부터 `1.5`까지의 범위에서 값을 선택하세요. 이 모델을 사용할 때 공급자는 `fable`, `onyx`, `nova`를 허용하지 않습니다. 모델별로 사용할 수 있는 음성은 [음성 옵션](https://developers.openai.com/api/docs/guides/text-to-speech#voice-options)을 참조하세요. OpenAI 커스텀 음성에 액세스할 수 있는 조직은 대신 커스텀 음성 ID를 전달할 수 있습니다.

```python
config = VoicePipelineConfig(
    tts_settings=TTSModelSettings(
        voice={"id": "voice_123abc"},
    ),
)
```

커스텀 음성은 자격을 갖춘 고객만 사용할 수 있으며, 사용하기 전에 OpenAI API를 통해 생성해야 합니다. 액세스, 동의 및 생성 요건은 OpenAI [커스텀 음성 가이드](https://developers.openai.com/api/docs/guides/text-to-speech#custom-voices)를 참조하세요.

[`OpenAIVoiceModelProvider`][agents.voice.models.openai_model_provider.OpenAIVoiceModelProvider]는 스트리밍하지 않는 전사 요청, TTS 요청, 스트리밍 STT 연결에 구성된 `AsyncOpenAI` 클라이언트를 사용합니다. 스트리밍 STT의 WebSocket 연결은 해당 클라이언트에서 엔드포인트, 인증 정보, 기본 헤더, 기본 쿼리 매개변수를 가져옵니다. 공급자의 소유권 및 우선순위 규칙은 [API 키와 클라이언트](../config.md#api-keys-and-clients)를 참조하세요.

## 파이프라인 실행 {#running-a-pipeline}

[`run()`][agents.voice.pipeline.VoicePipeline.run] 메서드로 파이프라인을 실행할 수 있으며, 오디오 입력은 다음 두 가지 형태로 전달할 수 있습니다.

1. [`AudioInput`][agents.voice.input.AudioInput]은 전체 오디오 입력이 준비되어 있고 그에 대한 결과만 생성하면 될 때 사용합니다. 사전 녹음된 오디오나 발화가 끝나는 시점이 명확한 푸시 투 토크 앱처럼 화자가 말을 마쳤는지 감지할 필요가 없는 경우에 유용합니다.
2. [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput]은 사용자가 말을 마친 시점을 감지해야 할 수 있는 경우에 사용합니다. 오디오 청크가 감지될 때마다 전달할 수 있으며, 음성 파이프라인은 '활동 감지'라는 과정을 통해 적절한 시점에 에이전트 워크플로를 자동으로 실행합니다.

## 결과 {#results}

음성 파이프라인을 실행하면 [`StreamedAudioResult`][agents.voice.result.StreamedAudioResult]가 반환됩니다. 이 객체를 사용하면 이벤트가 발생하는 즉시 스트리밍으로 받을 수 있습니다. [`VoiceStreamEvent`][agents.voice.events.VoiceStreamEvent]에는 다음과 같은 유형이 있습니다.

1. [`VoiceStreamEventAudio`][agents.voice.events.VoiceStreamEventAudio]: 오디오 청크를 포함합니다.
2. [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle]: 턴의 시작이나 종료와 같은 수명 주기 이벤트를 알립니다.
3. [`VoiceStreamEventError`][agents.voice.events.VoiceStreamEventError]: 오류 이벤트입니다.

모델이 체크포인트에서 일시 중지되면 `SingleAgentVoiceWorkflow`에서 `UserError`이 발생합니다. 사용자가 이미 응답의 일부를 들었을 수도 있습니다. [실행을 저장하고 재개](../running_agents.md#resume-in-another-process)하려면 커스텀 [`VoiceWorkflowBase`][agents.voice.workflow.VoiceWorkflowBase]를 구현하세요.

파이프라인 실행을 종료시키는 오류는 애플리케이션이 [`StreamedAudioResult.stream()`][agents.voice.result.StreamedAudioResult.stream]을 소비하는 동안 발생합니다. 그 외에는 실행이 정상적으로 끝났지만 음성 텍스트 변환 세션을 닫는 데 실패하면, 스트림은 무기한 대기하지 않고 세션을 닫을 때 발생한 오류를 발생시킵니다. 턴이 이미 실패한 상태에서 전사 세션을 닫는 작업도 실패하면, 스트림은 턴에서 발생한 원래 오류를 기본 오류로 유지합니다.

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

## 모범 사례 {#best-practices}

### 인터럽션(중단 처리) {#interruptions}

현재 Agents SDK는 [`StreamedAudioInput`][agents.voice.input.StreamedAudioInput]에 대한 내장 인터럽션 처리 기능을 제공하지 않습니다. 대신 턴이 감지될 때마다 워크플로가 별도로 실행됩니다. 애플리케이션에서 인터럽션을 처리하려면 [`VoiceStreamEventLifecycle`][agents.voice.events.VoiceStreamEventLifecycle] 이벤트를 수신하면 됩니다. `turn_started`은 새 턴의 전사가 완료되어 처리가 시작됨을 나타냅니다. `turn_ended`은 해당 턴의 오디오가 모두 전달된 후에 발생합니다. 이러한 이벤트를 활용해 모델이 턴을 시작할 때 화자의 마이크를 음소거하고, 애플리케이션이 해당 턴의 오디오를 모두 재생한 뒤 음소거를 해제할 수 있습니다.