---
search:
  exclude: true
---
# 실시간 에이전트 가이드

이 가이드는 OpenAI Agents SDK의 실시간 계층이 OpenAI Realtime API와 어떻게 연결되는지, 그리고 Python SDK가 그 위에 어떤 기능을 추가하는지 설명합니다.

!!! note "시작하기"

    기본 Python 사용 방법은 [빠른 시작](quickstart.md)을 먼저 읽어 보세요. 앱에서 서버 측 WebSocket과 SIP 중 어떤 전송 방식을 사용할지 결정하려면 [실시간 전송](transport.md)을 읽어 보세요. 브라우저 WebRTC 전송은 Python SDK에 포함되지 않습니다.

## 개요 {#overview}

실시간 에이전트는 Realtime API에 장시간 연결을 유지합니다. 따라서 모델은 매 턴마다 새 요청을 시작하지 않고도 텍스트와 오디오를 점진적으로 처리하고, 오디오 출력을 스트리밍하고, 도구를 호출하고, 인터럽션(중단 처리)을 처리할 수 있습니다.

SDK의 주요 구성 요소는 다음과 같습니다.

- **RealtimeAgent**: 특정 역할을 맡는 실시간 에이전트 하나의 지침, 도구, 출력 가드레일, 핸드오프
- **RealtimeRunner**: 시작 에이전트를 실시간 전송 계층에 연결하는 세션 팩터리
- **RealtimeSession**: 입력 전송, 이벤트 수신, 대화 기록 추적, 도구 실행을 담당하는 라이브 세션
- **RealtimeModel**: 전송 계층의 추상화. 기본 구현은 OpenAI의 서버 측 WebSocket입니다.

## 세션 수명 주기 {#session-lifecycle}

일반적인 실시간 세션은 다음과 같이 진행됩니다.

1. `RealtimeAgent`을 하나 이상 생성합니다.
2. 시작 에이전트를 지정해 `RealtimeRunner`을 생성합니다.
3. `await runner.run()`를 호출해 `RealtimeSession`을 가져옵니다.
4. `async with session:` 또는 `await session.enter()`로 세션에 진입합니다.
5. `send_message()` 또는 `send_audio()`로 사용자 입력을 보냅니다.
6. 대화가 끝날 때까지 세션 이벤트를 순회합니다.

텍스트 전용 실행과 달리 `runner.run()`은 최종 결과를 즉시 반환하지 않습니다. 대신 로컬 대화 기록, 백그라운드 도구 실행, 가드레일 상태, 활성 에이전트 구성을 전송 계층과 동기화하는 라이브 세션 객체를 반환합니다.

기본적으로 `RealtimeRunner`는 `OpenAIRealtimeWebSocketModel`을 사용하므로, Python의 기본 연결 방식은 Realtime API에 대한 서버 측 WebSocket 연결입니다. 다른 `RealtimeModel`을 전달해도 세션 수명 주기와 에이전트 기능은 그대로 유지되지만 연결 방식은 달라질 수 있습니다.

Realtime API 서버가 기본 WebSocket 연결을 정상적으로 닫으면 모델 전송 계층은 `disconnected` 상태의 [`RealtimeModelConnectionStatusEvent`][agents.realtime.model_events.RealtimeModelConnectionStatusEvent]를 내보낸 뒤 [`RealtimeModelEndOfStreamEvent`][agents.realtime.model_events.RealtimeModelEndOfStreamEvent]를 내보냅니다. `RealtimeSession`는 두 이벤트를 모두 `raw_model_event`에 담아 전달하고, 이미 큐에 들어 있는 이벤트를 모두 처리한 뒤 예외를 발생시키지 않고 비동기 순회를 종료합니다. 호출자가 `session.close()`을 호출한 경우에는 이러한 서버 연결 종료 이벤트를 생성하지 않습니다. 예기치 않은 WebSocket 오류는 정상적인 서버 연결 종료로 처리되지 않으며, 세션의 예외 처리 경로로 전달됩니다.

## 에이전트 및 세션 구성 {#agent-and-session-configuration}

`RealtimeAgent`은 일반 `Agent` 타입보다 지원 범위가 의도적으로 좁습니다.

- 모델은 에이전트별이 아니라 세션 수준에서 선택합니다.
- structured outputs는 지원하지 않습니다.
- 음성은 설정할 수 있지만, 세션에서 음성 오디오를 한 번이라도 생성한 뒤에는 변경할 수 없습니다.
- 실시간 에이전트는 지침, 함수 도구, 핸드오프, 출력 가드레일을 지원합니다.
- `RealtimeSession`은 `RealtimeAgent`에 전달한 수명 주기 훅을 호출하지 않습니다. `RealtimeRunner`는 실행 훅을 받지 않습니다.

모델 응답, 도구 호출, 핸드오프를 관찰하려면 [세션 이벤트](#events-history-and-interruptions)를 순회하세요. 함수 도구의 실행 여부를 결정하려면 [도구 승인](#tool-approvals)을 사용하세요. `tool_start` 이벤트는 실행을 일시 중지하지 않습니다.

`RealtimeSessionModelSettings`는 새로운 중첩 `audio` 구성과 기존의 평면 구조 별칭을 모두 지원합니다. 새 코드에는 중첩 구조를 권장하며, 새 실시간 에이전트에는 `gpt-realtime-2.1`을 시작점으로 사용하세요.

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

유용한 세션 수준 설정은 다음과 같습니다.

- `audio.input.format`, `audio.output.format`
- `audio.input.transcription`
- `audio.input.noise_reduction`
- `audio.input.turn_detection`
- `audio.output.voice`, `audio.output.speed`
- `output_modalities`
- `tool_choice`
- `tracing`

`RealtimeRunner(config=...)`의 유용한 실행 수준 설정은 다음과 같습니다.

- `async_tool_calls`
- `output_guardrails`
- `guardrails_settings.debounce_text_length`
- 도구 승인 거부에 사용하는 `tool_error_formatter`
- `tracing_disabled`

타입이 지정된 전체 설정 항목은 [`RealtimeRunConfig`][agents.realtime.config.RealtimeRunConfig]과 [`RealtimeSessionModelSettings`][agents.realtime.config.RealtimeSessionModelSettings]를 참조하세요.

실시간 세션에서 함수 도구 호출이 명시적인 거부 메시지 없이 거부되면 `tool_error_formatter`는 `kind="approval_rejected"`을 받습니다. 명시적인 `rejection_message`이 있으면 그 값이 우선합니다. 포매터가 `None`을 반환하거나 예외를 발생시키면 SDK의 기본 거부 메시지가 유지됩니다.

`RealtimeRunConfig.tool_error_formatter`는 함수 도구에서 발생한 예외나 알 수 없는 도구에 대한 오류를 포맷하지 않습니다. 일반 `Runner`은 `RunConfig.tool_error_formatter`을 통해 더 다양한 오류의 포맷을 지원합니다. 실시간 세션에서 함수 도구의 오류 메시지를 맞춤설정하려면 [함수 도구의 오류 처리](../tools.md#handling-errors-in-function-tools)에 나온 대로 `@tool`에 `failure_error_function`를 설정하세요. 애플리케이션이 모델에 공개해도 된다고 판단한 세부 정보만 반환하세요. 주문이 존재하지 않는 경우처럼 예상 가능한 비즈니스 결과라면 도구에서 결과를 직접 반환할 수 있습니다.

### 입력 트랜스크립션 설정 {#input-transcription-settings}

Agents SDK `0.28.0`부터 OpenAI 실시간 세션은 지연 시간이 짧은 점진적 트랜스크립션을 위해 기본적으로 `gpt-live-transcribe`를 사용합니다. 입력 트랜스크립션은 `audio.input.transcription`에서 구성합니다. 오디오 턴이 커밋된 뒤 트랜스크립션을 시작해야 하거나 애플리케이션에 감지된 언어가 필요한 경우에는 WebSocket을 통해 `gpt-transcribe`을 사용하세요. Agents SDK는 모델별 GA 트랜스크립션 설정을 중첩된 세션 구성으로 전달합니다.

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

`gpt-live-transcribe`에서 `prompt`는 녹음의 맥락을 자유 형식으로 제공하고, `keywords`은 오디오에 실제로 등장할 수 있는 용어를 나열하며, `languages`은 예상 입력 언어를 나열합니다. 이 모델은 단수형 `language` 대신 복수형 `languages`를 사용합니다. 두 필드를 함께 보내지 마세요.

이 SDK에 고정된 버전의 OpenAI 클라이언트는 `delay`를 `gpt-realtime-whisper`와 함께 사용할 때만 지원합니다. 이 모델의 지연 시간과 정확도 간 균형은 다음과 같이 설정합니다.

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

`delay` 설정에 허용되는 값은 `minimal`, `low`, `medium`, `high`, `xhigh`입니다. 값이 낮으면 부분 텍스트를 더 일찍 받을 수 있고, 값이 높으면 트랜스크립션 모델이 더 많은 오디오 맥락을 활용해 인식 정확도를 높일 수 있습니다. 각 수준의 처리 시간이 일정하다고 가정하지 말고, 실제 사용 환경을 대표하는 오디오로 벤치마크하세요.

커밋된 오디오 턴 이후에 트랜스크립션을 시작해야 하거나 애플리케이션에 감지된 언어가 필요한 경우에만 WebSocket을 사용하는 실시간 세션에서 `gpt-transcribe`를 사용하세요. 이 모델은 앞선 턴의 트랜스크립션을 자동으로 맥락에 활용합니다. `gpt-transcribe` 완료 이벤트는 `languages` 출력 필드에 감지된 언어를 보고합니다. 이 출력 필드는 위에 나온 예상 언어 입력 필드 `gpt-live-transcribe`와 다릅니다.

`audio.input.turn_detection`을 `None`로 설정하면 자동 턴 감지가 비활성화됩니다. 이 경우 애플리케이션이 [수동 응답 제어](#manual-response-control)에 설명된 대로 오디오 턴을 커밋하고 응답 생성을 제어해야 합니다. 모델 동작, 검증 규칙, 지연 시간에 관한 지침은 OpenAI API의 [실시간 트랜스크립션 가이드](https://developers.openai.com/api/docs/guides/realtime-transcription)를 참조하세요.

## 입력 및 출력 {#inputs-and-outputs}

### 텍스트 및 구조화된 사용자 메시지 {#text-and-structured-user-messages}

일반 텍스트 또는 구조화된 실시간 메시지를 전송하려면 [`session.send_message()`][agents.realtime.session.RealtimeSession.send_message]을 사용하세요.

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

구조화된 메시지는 실시간 대화에 이미지 입력을 포함하는 주된 방법입니다. [`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py)의 웹 데모 예제는 이 방식으로 `input_image` 메시지를 전달합니다.

### 오디오 입력 {#audio-input}

가공하지 않은 오디오 바이트를 스트리밍하려면 [`session.send_audio()`][agents.realtime.session.RealtimeSession.send_audio]을 사용하세요.

```python
await session.send_audio(audio_bytes)
```

서버 측 턴 감지를 비활성화했다면 애플리케이션이 턴 경계를 직접 표시해야 합니다. 이를 위한 고수준 편의 기능은 다음과 같습니다.

```python
await session.send_audio(audio_bytes, commit=True)
```

더 세밀한 제어가 필요하면 `input_audio_buffer.commit` 같은 Realtime API 클라이언트 이벤트를 기반 모델 전송 계층을 통해 직접 보낼 수도 있습니다.

### 수동 응답 제어 {#manual-response-control}

`session.send_message()`은 고수준 경로로 사용자 입력을 보내고 응답 생성을 시작합니다. 일부 구성에서는 가공되지 않은 오디오를 버퍼에 쌓는 것만으로는 응답이 자동으로 시작되지 않습니다.

Realtime API 수준에서 턴을 수동으로 제어하려면 `turn_detection`를 `null`로 설정하는 `session.update` 이벤트를 보낸 뒤, `input_audio_buffer.commit`과 `response.create`을 직접 보냅니다.

턴을 수동으로 관리하는 경우 모델 전송 계층을 통해 저수준 클라이언트 이벤트를 직접 보낼 수 있습니다.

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

이 패턴은 다음과 같은 경우에 유용합니다.

- `turn_detection`가 비활성화되어 있고 모델의 응답 시점을 직접 결정하려는 경우
- 응답을 시작하기 전에 사용자 입력을 검사하거나 허용 여부를 판단하려는 경우
- 대화 흐름과 별개인 응답에 맞춤 프롬프트가 필요한 경우

[`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py)의 SIP 코드 예제는 저수준 `response.create` 이벤트를 직접 보내 첫 인사말을 생성하도록 합니다.

## 이벤트, 대화 기록 및 인터럽션 {#events-history-and-interruptions}

`RealtimeSession`는 고수준 SDK 이벤트를 내보내면서, 필요한 경우 사용할 수 있도록 저수준 모델 이벤트도 전달합니다.

주요 세션 이벤트는 다음과 같습니다.

- `audio`, `audio_end`, `audio_interrupted`
- `agent_start`, `agent_end`
- `tool_start`, `tool_end`, `tool_approval_required`
- `handoff`
- `history_added`, `history_updated`
- `guardrail_tripped`
- `input_audio_timeout_triggered`
- `error`
- `raw_model_event`

v0.27.0 이상에서 [`tool_start`][agents.realtime.events.RealtimeToolStart]과 [`tool_end`][agents.realtime.events.RealtimeToolEnd]는 선택적 `event.call_id`을 제공합니다. 같은 세션에 두 이벤트가 모두 있을 때 이 ID로 짝을 맞추세요. 도구 이름과 인수가 같은 호출도 서로 다른 순서로 완료될 수 있으므로, ID가 없는 이벤트는 추측으로 연결하지 마세요. 거부된 호출은 `tool_start` 없이 `tool_end`을 내보낼 수 있으므로, 종료 이벤트만으로는 실행 여부나 성공 여부를 확인할 수 없습니다. 이벤트를 직렬화할 때는 `call_id`을 명시적으로 복사하세요. `dataclasses.asdict()`와 `dataclasses.astuple()`는 이 필드를 생략합니다.

UI 상태를 관리하는 데 가장 유용한 이벤트는 일반적으로 `history_added`과 `history_updated`입니다. 이 이벤트는 사용자 메시지, 어시스턴트 메시지, 도구 호출을 포함한 세션의 로컬 대화 기록을 `RealtimeItem` 객체로 제공합니다.

### 사용량 집계 {#usage-accounting}

완료된 모델 응답에 사용량이 포함되어 있으면 SDK의 OpenAI `RealtimeModel` 전송 계층은 [`RealtimeModelUsageEvent`][agents.realtime.model_events.RealtimeModelUsageEvent]를 `raw_model_event`에 담아 내보냅니다. `usage` 필드에는 해당 응답의 토큰 수가 담기며, `input_tokens_details`과 `output_tokens_details`는 선택적으로 모달리티별 세부 내역을 제공합니다.

세션은 각 응답의 사용량을 공유 [`RunContextWrapper.usage`][agents.run_context.RunContextWrapper.usage]에도 합산합니다. 라이브 세션의 누적 사용량을 확인하려면 이후에 발생하는 `agent_end` 같은 고수준 이벤트에서 `event.info.context.usage`을 읽으세요.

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

사용량은 모델 제공자가 완료된 응답에 이를 포함한 경우에만 보고됩니다. 누적 값에는 해당 `RealtimeSession`이 수신한 응답만 포함되며, 여러 세션에 걸친 합계는 아닙니다.

### 인터럽션 및 재생 추적 {#interruptions-and-playback-tracking}

기본 제공 OpenAI 실시간 전송 계층에서 `await session.interrupt()`는 현재 활성 모델 응답의 취소를 요청합니다. 텍스트 전용 응답도 취소 대상에 포함됩니다. 앱에서 오디오를 버퍼링하는 경우 세션이 `audio_interrupted`을 내보내면 로컬 재생을 중지하세요.

지연 시간이 짧은 로컬 재생 환경에서는 기본 재생 추적기로 충분한 경우가 많습니다. 원격 재생 환경이나 재생이 지연되는 환경, 특히 전화 통신에서는 [`RealtimePlaybackTracker`][agents.realtime.model.RealtimePlaybackTracker]을 사용하세요. 그러면 생성된 오디오를 사용자가 모두 들었다고 가정하지 않고 실제 재생 위치에서 중단된 응답을 잘라냅니다.

[`examples/realtime/twilio/twilio_handler.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio/twilio_handler.py)의 Twilio 코드 예제에서 이 패턴을 확인할 수 있습니다.

응답을 중단해도 실행 중인 함수 도구가 취소되거나 그 도구가 일으킨 변경이 되돌려지지는 않습니다. 기본값인 `async_tool_calls=True`을 사용하면 세션이 도구를 백그라운드에서 실행합니다. SDK가 도구 결과를 보내기 전에 모델이 후속 메시지에 응답할 수 있습니다. 도구가 실행되는 동안 SDK는 임시 결과를 보내지 않습니다. `async_tool_calls=False`를 사용하면 세션이 함수 호출 처리 중 도구가 완료될 때까지 기다리므로 응답이 지연될 수 있습니다.

예를 들어 각 환불에 결제 서비스에서 앱이 조회할 수 있는 ID를 부여하세요. 사용자가 환불을 중단해 달라고 요청하면 즉시 요청을 접수했다고 알리세요. 결과를 알리거나 재시도하기 전에 ID로 환불 상태를 확인하세요. 결제 서비스에 아직 기록이 없어도 도구가 환불을 제출할 수 있습니다. 결과를 알 수 없는 동안에는 확인 중이라고 사용자에게 알리고 재시도하지 마세요.

## 도구, 승인, 핸드오프 및 가드레일 {#tools-approvals-handoffs-and-guardrails}

### 함수 도구 {#function-tools}

실시간 에이전트는 라이브 대화 중에 함수 도구를 사용할 수 있습니다.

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

### 도구 승인 {#tool-approvals}

함수 도구를 실행하기 전에 사람의 승인을 받도록 설정할 수 있습니다. 이 경우 세션은 `tool_approval_required`를 내보내고, `approve_tool_call()` 또는 `reject_tool_call()`을 호출할 때까지 도구 실행을 보류합니다.

도구에 입력 가드레일도 설정되어 있으면 승인 후 실행 직전에 가드레일을 검사합니다. 승인 이벤트를 내보내기 전에 가드레일을 검사하려면 러너를 생성할 때 `RealtimeRunner(..., config={"tool_execution": {"pre_approval_tool_input_guardrails": True}})`을 지정하세요. 이 사전 승인 검사를 통과한 호출도 승인 후 실행 전에 다시 검사합니다.

```python
async for event in session:
    if event.type == "tool_approval_required":
        await session.approve_tool_call(event.call_id)
```

서버 측 승인 루프의 구체적인 구현은 [`examples/realtime/app/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app/server.py)를 참조하세요. [휴먼인더루프 (HITL)](../human_in_the_loop.md) 문서에서도 이 흐름을 안내합니다.

### 핸드오프 {#handoffs}

실시간 핸드오프를 사용하면 한 에이전트가 진행 중인 대화를 다른 전문 에이전트에 넘길 수 있습니다.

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

핸드오프로 직접 사용한 `RealtimeAgent` 객체는 자동으로 래핑됩니다. `realtime_handoff(...)`을 사용하면 이름, 설명, 검증, 콜백, 사용 가능 여부를 맞춤설정할 수 있습니다. 실시간 핸드오프는 일반 핸드오프의 `input_filter`를 지원하지 **않습니다**.

### 가드레일 {#guardrails}

실시간 에이전트는 에이전트 응답에 대한 출력 가드레일과 함수 도구 호출에 대한 입력 가드레일을 지원합니다. 출력 가드레일 검사는 디바운싱됩니다. 즉, 부분 델타가 들어올 때마다 검사하지 않고 누적된 출력 텍스트와 오디오 트랜스크립션의 델타를 검사하며, 가드레일이 발동하면 예외를 발생시키는 대신 `guardrail_tripped`을 내보냅니다. 델타 하나당 최대 한 번의 검사가 예약됩니다. 델타 하나가 여러 `debounce_text_length` 경계를 넘으면, SDK는 이후에 들어오는 작은 델타에 대해 밀린 검사를 예약하는 대신 다음 검사 경계를 이미 넘어선 모든 경계 이후로 옮깁니다.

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

오디오 트랜스크립션에서 실시간 출력 가드레일이 발동하면 세션은 활성 응답을 중단하고 `response.cancel`를 강제한 뒤 `guardrail_tripped`을 내보냅니다. 이어서 발동한 가드레일의 이름을 담은 후속 사용자 메시지를 보내 모델이 대체 응답을 생성할 수 있도록 합니다. 가드레일이 발동할 때 이미 버퍼에 들어간 오디오가 있을 수 있으므로, 오디오 플레이어는 계속해서 `audio_interrupted`을 수신하고 즉시 로컬 재생을 중지해야 합니다. 기본 제공 OpenAI 실시간 전송 계층에서는 검사 대상 응답이 끝난 뒤에 가드레일 검사가 완료되면 해당 응답의 버퍼링된 재생만 중단하며, 나중에 시작한 응답은 취소하지 않습니다. 텍스트 전용 출력의 경우 세션은 대신 해당 응답에만 적용되는 `response.cancel`을 보냅니다. 중단할 오디오 재생이 없으므로 `audio_interrupted`는 내보내지 않습니다. 기본 제공 OpenAI 실시간 모델을 사용하면 텍스트 전용 경로에서도 동일한 `guardrail_tripped` 이벤트와 후속 사용자 메시지가 전송됩니다.

맞춤 `RealtimeModel` 전송 계층에서 동일하게 검사 대상 응답의 오디오만 중단하려면 `RealtimeModelSendInterrupt.response_id`와 `playback_only`을 준수해야 합니다. 텍스트 전용 출력 경로의 복구 메시지를 지원하려면 `RealtimeModel.send_event_if()`도 재정의해야 합니다. 구현에서는 전송 계층이 실제로 이벤트를 커밋하는 시점에 전달받은 조건을 다시 확인하거나, 조건 확인과 이벤트 커밋을 하나의 순서 단위로 실행해야 합니다. 기본 구현은 안전을 위해 복구 메시지를 보내지 않습니다. 조건을 한 번 확인한 뒤 별도로 이벤트를 보내면 확인 시점과 이벤트 커밋 사이에 다른 응답이 시작될 수 있기 때문입니다. 응답 취소와 `guardrail_tripped` 이벤트 처리는 그대로 이루어집니다.

## SIP 및 전화 통신 {#sip-and-telephony}

Python SDK는 [`OpenAIRealtimeSIPModel`][agents.realtime.openai_realtime.OpenAIRealtimeSIPModel]을 통해 SIP 연결(attach) 흐름을 기본으로 지원합니다.

Realtime Calls API를 통해 수신한 통화의 `call_id`에 에이전트 세션을 연결하려면 이 흐름을 사용하세요.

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

통화를 먼저 수락해야 하고 수락 페이로드를 에이전트에서 파생된 세션 구성과 일치시키려면 `OpenAIRealtimeSIPModel.build_initial_session_payload(...)`을 사용하세요. 전체 흐름은 [`examples/realtime/twilio_sip/server.py`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip/server.py)에 나와 있습니다.

## 저수준 액세스 및 맞춤 엔드포인트 {#low-level-access-and-custom-endpoints}

`session.model`을 통해 기반 전송 객체에 액세스할 수 있습니다.

다음과 같은 경우에 이 객체를 사용하세요.

- `session.model.add_listener(...)`을 통한 맞춤 리스너
- `response.create` 또는 `session.update` 같은 저수준 클라이언트 이벤트
- `model_config`을 통한 `url`, `headers` 또는 `api_key`의 맞춤 처리
- `call_id`을 사용한 기존 실시간 통화 연결

`RealtimeModelConfig`는 다음을 지원합니다.

- `api_key`
- `url`
- `headers`
- `initial_model_settings`
- `playback_tracker`
- `call_id`

이 저장소에서 제공하는 `call_id` 코드 예제는 SIP를 사용합니다. Realtime API는 일부 서버 측 제어 흐름에도 `call_id`을 사용하지만, 이 저장소에는 해당 흐름의 Python 코드 예제가 포함되어 있지 않습니다.

Azure OpenAI에 연결할 때는 GA Realtime 엔드포인트 URL과 헤더를 명시적으로 전달하세요. 예를 들면 다음과 같습니다.

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"api-key": "<your-azure-api-key>"},
    }
)
```

토큰 기반 인증의 경우 `headers`에 Bearer 토큰을 사용하세요.

```python
session = await runner.run(
    model_config={
        "url": "wss://<your-resource>.openai.azure.com/openai/v1/realtime?model=<deployment-name>",
        "headers": {"authorization": f"Bearer {token}"},
    }
)
```

`headers`를 전달하면 SDK가 `Authorization`을 자동으로 추가하지 않습니다. 실시간 에이전트에는 기존 베타 경로(`/openai/realtime?api-version=...`)를 사용하지 마세요.

## 참고 자료 {#further-reading}

- [실시간 전송](transport.md)
- [빠른 시작](quickstart.md)
- [OpenAI 실시간 대화](https://developers.openai.com/api/docs/guides/realtime-conversations/)
- [OpenAI 실시간 서버 측 제어](https://developers.openai.com/api/docs/guides/realtime-server-controls/)
- [`examples/realtime`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime)