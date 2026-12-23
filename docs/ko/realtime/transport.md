---
search:
  exclude: true
---
# 실시간 전송

이 페이지를 참고하여 Python 애플리케이션에 실시간 에이전트를 어떻게 통합할지 결정하세요.

!!! note "Python SDK의 지원 범위"

    Python SDK는 브라우저 WebRTC 전송을 **지원하지 않습니다**. 이 페이지에서는 Python SDK의 전송 방식인 서버 측 WebSocket과 SIP 연결 흐름만 다룹니다. 브라우저 WebRTC는 별도의 플랫폼 주제이며, 공식 [WebRTC를 사용하는 Realtime API](https://developers.openai.com/api/docs/guides/realtime-webrtc/) 가이드에서 설명합니다.

## 선택 가이드 {#decision-guide}

| 목표 | 시작점 | 이유 |
| --- | --- | --- |
| 서버에서 관리하는 실시간 앱 구축 | [빠른 시작](quickstart.md) | Python의 기본 방식은 `RealtimeRunner`에서 관리하는 서버 측 WebSocket 세션입니다. |
| 적합한 전송 방식과 배포 형태 파악 | 이 페이지 | 전송 방식이나 배포 형태를 결정하기 전에 이 페이지를 참고하세요. |
| 전화 또는 SIP 통화에 에이전트 연결 | [실시간 가이드](guide.md) 및 [`examples/realtime/twilio_sip`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip) | 이 저장소는 `call_id`를 기반으로 하는 SIP 연결 흐름을 제공합니다. |

## Python의 기본 전송 방식: 서버 측 WebSocket {#server-side-websocket-is-the-default-python-path}

사용자 지정 `RealtimeModel`를 전달하지 않으면 `RealtimeRunner`은 `OpenAIRealtimeWebSocketModel`를 사용합니다.

따라서 표준 Python 구성은 다음과 같습니다.

1. Python 서비스에서 `RealtimeRunner`을 생성합니다.
2. `await runner.run()`이 `RealtimeSession`을 반환합니다.
3. `RealtimeSession`를 비동기 컨텍스트 관리자로 사용하여 컨텍스트에 진입한 다음, 텍스트, 구조화된 메시지 또는 오디오를 전송합니다.
4. `RealtimeSessionEvent` 항목을 처리하고 오디오나 전사문을 애플리케이션에 전달합니다.

기본 데모 앱, CLI 코드 예제, Twilio Media Streams 코드 예제는 이 구성을 사용합니다.

- [`examples/realtime/app`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/app)
- [`examples/realtime/cli`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/cli)
- [`examples/realtime/twilio`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio)

서버에서 오디오 파이프라인, 도구 실행, 승인 흐름, 기록 처리를 관리하는 경우 이 방식을 사용하세요.

### 사용자 지정 모델에서의 도구 호출 완료 처리 {#complete-tool-calls-in-a-custom-model}

사용자 지정 모델에서 `OpenAIRealtimeWebSocketModel`를 사용해 도구 출력을 전송하는 경우, [`RealtimeModelToolCallEvent`][agents.realtime.model_events.RealtimeModelToolCallEvent]를 내보낼 때 두 ID를 모두 설정하세요.

- `id`에는 앞서 `RealtimeModelItemUpdatedEvent`에서 내보낸 `in_progress` 도구 호출의 `item_id`을 설정하세요. `RealtimeSession`은 이 항목 ID를 사용하여 대기 중인 항목을 출력이 포함된 완료 항목으로 교체합니다. 결과는 `history_updated` 이벤트에서 확인할 수 있습니다.
- `call_id`에는 함수 호출 ID를 설정하세요. WebSocket 모델은 이 값을 `function_call_output` 항목의 `call_id`으로 전송합니다.

게이트웨이에서 두 용도에 같은 ID를 사용한다면 두 필드에 동일한 값을 설정하세요. `id`를 생략하면 모델이 출력을 전송한 후에도 원래 항목이 `in_progress` 상태로 남을 수 있습니다. 이는 자동 호출과 수동으로 승인된 호출 모두에 해당합니다.

자체적으로 기록을 업데이트하는 사용자 지정 `RealtimeModel`은 대기 중인 항목을 별도로 추적한다면 `id`을 생략할 수 있습니다. 세션 기록을 업데이트하려면 동일한 `item_id`로 완료된 항목을 내보내세요.

### 저수준 WebSocket 설정 조정 {#low-level-websocket-tuning}

기반이 되는 서버 측 WebSocket 연결을 조정해야 하는 경우 `OpenAIRealtimeWebSocketModel`에 `transport_config`을 전달하세요.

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

지원되는 옵션은 다음과 같습니다.

- `ping_interval`: 클라이언트가 연결 유지를 위해 ping을 보내는 간격(초)입니다. ping을 비활성화하려면 `None`으로 설정하세요.
- `ping_timeout`: 연결을 끊기 전에 pong을 기다리는 시간(초)입니다. pong이 지연되어도 하트비트 타임아웃이 발생하지 않도록 하려면 `None`로 설정하세요.
- `handshake_timeout`: 초기 연결 핸드셰이크를 기다리는 시간(초)
- `max_size`은 수신 WebSocket 메시지별 크기 제한을 바이트 단위로 설정합니다. 기본값은 8 MiB입니다. 메시지가 제한을 초과하면 클라이언트가 연결을 닫습니다. 제한을 해제하려면 `max_size`을 `None`로 설정하세요.

이 설정은 Realtime API 세션이 아니라 클라이언트 연결에 적용됩니다. 엔드포인트, 인증, 통화 연결, 재생 설정에는 계속 `RealtimeModelConfig`을 사용하세요.

## 전화 통화 연동 방식: SIP 연결 {#sip-attach-is-the-telephony-path}

이 저장소에서 설명하는 전화 통화 흐름에서 Python SDK는 `call_id`을 통해 기존 실시간 통화에 연결합니다.

구성은 다음과 같습니다.

1. OpenAI가 서비스에 `realtime.call.incoming`와 같은 웹훅을 전송합니다.
2. 서비스에서 Realtime Calls API를 통해 통화를 수락합니다.
3. Python 서비스에서 `RealtimeRunner(..., model=OpenAIRealtimeSIPModel())`을 시작합니다.
4. 세션은 `model_config={"call_id": ...}`로 연결한 다음, 다른 실시간 세션과 동일하게 이벤트를 처리합니다.

이 구성은 [`examples/realtime/twilio_sip`](https://github.com/openai/openai-agents-python/tree/main/examples/realtime/twilio_sip)에서 확인할 수 있습니다.

Realtime API에서는 일부 서버 측 제어 패턴에도 `call_id`을 사용하지만, 이 저장소에서 제공하는 연결 코드 예제는 SIP를 사용합니다.

## SDK 지원 범위에 포함되지 않는 브라우저 WebRTC {#browser-webrtc-is-outside-this-sdk}

앱의 기본 클라이언트가 Realtime WebRTC를 사용하는 브라우저라면 다음 사항을 참고하세요.

- 이 구성은 이 저장소의 Python SDK 문서 범위에 포함되지 않습니다.
- 클라이언트 측 흐름과 이벤트 모델은 공식 [WebRTC를 사용하는 Realtime API](https://developers.openai.com/api/docs/guides/realtime-webrtc/) 및 [실시간 대화](https://developers.openai.com/api/docs/guides/realtime-conversations/) 문서를 참고하세요.
- 브라우저 WebRTC 클라이언트 외에 별도의 서버 연결(사이드밴드)이 필요하다면 공식 [Realtime 서버 측 제어](https://developers.openai.com/api/docs/guides/realtime-server-controls/) 가이드를 참고하세요.
- 이 저장소는 브라우저 측 `RTCPeerConnection` 추상화나 바로 사용할 수 있는 브라우저 WebRTC 샘플 코드를 제공하지 않습니다.

현재 이 저장소는 브라우저 WebRTC와 Python 사이드밴드 연결을 함께 사용하는 코드 예제도 제공하지 않습니다.

## 사용자 지정 엔드포인트와 연결 지점 {#custom-endpoints-and-attach-points}

[`RealtimeModelConfig`][agents.realtime.model.RealtimeModelConfig]의 전송 설정 옵션으로 기본 전송 동작을 사용자 지정할 수 있습니다.

- `url`: WebSocket 엔드포인트 재정의
- `headers`: Azure 인증 헤더 등의 헤더를 명시적으로 지정
- `api_key`: API 키를 직접 또는 콜백을 통해 전달
- `call_id`: 기존 실시간 통화에 연결합니다. 이 저장소의 코드 예제에서는 SIP를 사용합니다.
- `playback_tracker`: 인터럽션(중단 처리)에 사용할 실제 재생 진행 상황 보고

구성을 선택한 후에는 [실시간 에이전트 가이드](guide.md)에서 세션 수명 주기와 지원 기능에 대한 자세한 내용을 확인하세요.