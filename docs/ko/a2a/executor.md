---
search:
  exclude: true
---
# A2A를 통한 에이전트 서빙

[`A2AExecutor`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AExecutor)를 사용하면 공식 A2A Python SDK를 통해 기존 `Agent`를 서비스로 제공할 수 있습니다. 호출자는 에이전트의 도구나 비공개 실행 상태에 접근하지 않고도 작업을 제출하고, 상태를 확인하고, 결과를 읽을 수 있습니다.

## 빠른 시작 {#quickstart}

[확장 기능을 설치](index.md#install-the-extension)한 뒤 [Agents SDK 리포지토리](https://github.com/openai/openai-agents-python) 루트에서 [uv](https://docs.astral.sh/uv/)로 [창고 서비스](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)를 실행합니다. 이 서비스는 고정된 재고 데이터를 사용하는 [스크립트 기반 모델](../testing.md)을 사용하므로 OpenAI API 키가 필요하지 않습니다. 인증을 사용하지 않는 이 데모는 루프백 인터페이스에서만 실행하세요.

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

서버를 하나만 실행한 상태에서 두 번째 터미널에서 [클라이언트 조회](client.md#quickstart)를 실행합니다. 클라이언트는 `blue mugs`를 전송합니다. 실행기는 `{"product": "blue mugs", "available": 7}`이 담긴 JSON 아티팩트와 함께 완료된 작업을 반환합니다.

포트를 열지 않고 실행기를 사용해 보려면 `uv run --extra a2a python -m examples.a2a.basic`를 실행합니다. [프로세스 내 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/basic.py)는 텍스트 결과를 사용하며 `Seven blue mugs available.`를 출력합니다.

## 실행기의 작동 방식 {#how-the-executor-works}

| 구성 요소 | 역할 |
| --- | --- |
| 애플리케이션 | 에이전트를 선택하고 카드를 게시하며, 요청을 인가하고 스토리지와 공유 리소스를 관리합니다. |
| A2A 요청 핸들러 | 프로토콜 작업을 디스패치하고 공개 작업을 저장하며 구독자에게 이벤트를 전달합니다. |
| `A2AExecutor` | 새 메시지를 에이전트 입력으로 변환하고 실행을 준비하며 상태와 아티팩트를 게시합니다. |
| [`Runner.run()`](../running_agents.md) | 도구, 가드레일, 인터럽션(중단 처리)을 포함해 에이전트 실행을 처리합니다. |

각 실행기는 하나의 고정된 에이전트를 사용합니다. 새 작업은 사용자 메시지로 시작합니다. 일시 중지된 작업에 유효한 후속 요청이 들어오면 비공개 승인 결정이 있는지 확인합니다. 호출자가 확인할 수 있는 정보는 [작업 수명 주기](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/)에 설명되어 있습니다.

## 에이전트 카드 게시 및 요청 처리 {#publish-an-agent-card-and-serve-requests}

[에이전트 검색](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)은 에이전트 카드에서 시작됩니다. 서비스가 실제로 지원하는 스킬, 입력 및 출력 형식, 기능을 명시합니다. 창고 서비스는 `inventory` 스킬, 텍스트 입력, JSON 출력, 스트리밍을 지원한다고 알립니다. 카드의 `supported_interfaces` 항목은 `http://127.0.0.1:8765/rpc`을 가리키며, 바인딩은 `JSONRPC`, 프로토콜 버전은 `1.0`입니다.

다음 앱은 [코드 예제의 카드, 출력 타입, 모델 제공자](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/server.py)를 재사용합니다. 자체 서비스에 맞게 수정하려면 해당 정의를 교체하고 카드에 명시한 URL이 배포된 경로와 일치하는지 확인하세요.

```python
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from starlette.applications import Starlette

from agents import Agent, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.server import CARD, Stock, WarehouseModels

set_trace_provider(DefaultTraceProvider())
agent = Agent(name="Warehouse", output_type=Stock)
config = RunConfig(model_provider=WarehouseModels(), tracing_disabled=True)
executor = A2AExecutor(agent, run_config=config)
handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=InMemoryTaskStore(),
    agent_card=CARD,
)


@asynccontextmanager
async def lifespan(app):
    try:
        yield
    finally:
        await handler.aclose()


app = Starlette(
    routes=[*create_agent_card_routes(CARD), *create_jsonrpc_routes(handler, "/rpc")],
    lifespan=lifespan,
)
```

앱을 리포지토리 루트에 `warehouse.py`로 저장합니다. 기존 서버를 중지한 다음 `uv run --extra a2a --with uvicorn python -m uvicorn warehouse:app --host 127.0.0.1 --port 8765`를 실행합니다. `curl http://127.0.0.1:8765/.well-known/agent-card.json`로 카드를 확인합니다. 클라이언트 조회를 다시 실행해 카드에 명시한 인터페이스가 작동하는지 확인합니다.

## 메시지를 에이전트 입력에 매핑 {#map-messages-to-agent-input}

기본적으로 실행기는 텍스트 파트와 JSON으로 인코딩된 데이터 파트를 줄바꿈으로 연결합니다. 예를 들어 텍스트 파트 `blue mugs`는 러너에 전달되는 입력 문자열이 됩니다. 사용자 지정 형식을 검증하거나, 첨부 파일을 받거나, 모델 입력 항목 목록을 생성하려면 `input_mapper`를 사용합니다.

이 코드 예제에서는 새 작업의 입력을 텍스트 파트 하나로 제한합니다. 핸들러를 만들기 전에 위의 실행기 생성 코드를 다음 코드로 교체합니다.

```python
from a2a.types import Message


def product_name(message: Message) -> str:
    if len(message.parts) != 1 or not message.parts[0].HasField("text"):
        raise ValueError("Expected one product name")
    return message.parts[0].text.strip()


executor = A2AExecutor(agent, run_config=config, input_mapper=product_name)
```

매퍼가 빈 결과를 반환하거나 `ValueError`를 발생시키면 실행을 시작하기 전에 입력이 거부됩니다. 승인 후 실행을 재개할 때는 실행기가 이 매퍼를 건너뜁니다. [첨부 파일 매핑 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_input.py)를 참고하세요.

## 아티팩트로 결과 반환 {#return-results-as-artifacts}

기본 매퍼는 최종 출력을 아티팩트 하나로 변환합니다. 호출자가 두 형식을 모두 허용하면 문자열은 `text/plain` 파트로, 구조화된 결과는 `application/json` 데이터 파트로 변환됩니다. 호출자가 텍스트만 허용하면 실행기는 구조화된 결과를 JSON 텍스트로 인코딩할 수 있습니다.

공개할 필드를 선택하거나 여러 아티팩트를 반환하려면 `output_mapper(result, request)`를 사용합니다. 사용자 지정 매퍼는 요청된 출력 모드를 준수해야 합니다. 각 아티팩트에는 작업 내에서 고유한 ID와 하나 이상의 파트를 지정합니다. [사용자 지정 출력 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/custom_output.py)는 선반 위치는 공개하지 않고 요약과 재고 수량을 반환합니다.

실행기는 실행이 성공적으로 완료된 후에만 이 매퍼를 호출합니다. 작업에 이미 아티팩트가 있는 경우에만 빈 목록을 반환하세요. [출력 모드 선택 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/output_modes.py)를 참고하세요.

## 컨텍스트, 세션, 훅 준비 {#prepare-context-sessions-and-hooks}

유효한 시도마다 필요한 애플리케이션 데이터를 가져오려면 `prepare(request)` 콜백을 전달합니다. 이 콜백은 A2A `RequestContext`를 받아 [`A2ARunOptions`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARunOptions) 딕셔너리를 반환합니다. 입력 매퍼, 준비 콜백, 출력 매퍼는 각각 동기 또는 비동기로 구현할 수 있습니다.

| 옵션 | 용도 |
| --- | --- |
| `context` | 도구에서 사용할 [로컬 데이터](../context.md)(예: 접근이 허가된 매장 위치나 연결 팩터리) |
| `session` | 대화 기록을 제공하는 SDK의 `Session` 객체 |
| `hooks` | 도구 실행 시작 알림 등에 사용하는 실행 수준의 훅 |

승인 결정이 아직 내려지지 않은 경우에도 매번 승인 여부를 확인하기 전에 준비 콜백이 실행됩니다. 여러 번 실행해도 안전하게 구현하세요. 애플리케이션이 제공하는 리소스의 관리 책임은 애플리케이션에 있습니다. 예를 들어 [도구가 공유 팩터리로 자체 연결을 열고 닫을 수 있습니다](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/tool_resources.py).

### 대화 기록 유지 {#maintain-conversation-history}

클라이언트가 [컨텍스트 ID를 재사용](client.md#continue-a-conversation)하면 서비스는 새 작업을 이전 대화와 연결할 수 있습니다. 에이전트에 대화 기록을 제공하려면 `prepare`에서 인증된 소유자와 컨텍스트에 해당하는 [세션](../sessions/index.md)을 가져옵니다. 호출자가 제공한 ID로 저장된 데이터에 접근하기 전에 소유권을 확인하세요.

`uv run --extra a2a python -m examples.a2a.conversation`을 실행합니다. [대화 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/conversation.py)는 ID가 서로 다른 작업 두 개를 생성합니다. 두 작업이 같은 SQLite 세션을 사용하므로 두 번째 실행에서도 첫 번째 실행에서 조회한 상품을 기억할 수 있습니다.

## 진행 상황 및 아티팩트 게시 {#publish-progress-and-artifacts}

실행기가 `Runner.run()`을 사용하는 동안 A2A 핸들러는 [작업 이벤트를 스트리밍](https://a2a-protocol.org/v1.0.0/topics/streaming-and-async/)할 수 있습니다. 스트림에는 공개 작업 업데이트와 완성된 아티팩트가 포함됩니다. 실행기는 모델 토큰이나 `Runner.run_streamed()` 이벤트를 전달하지 않습니다.

`prepare`에서 [`with_publisher()`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.with_publisher)을 사용하면 훅이나 도구 컨텍스트에 이번 실행에서 사용할 [`A2APublisher`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.A2APublisher)를 제공할 수 있습니다. 에이전트가 재고 조회 도구를 호출한다면 핸들러를 생성하기 전에 이 훅을 연결합니다.

```python
from agents import RunHooks
from agents.extensions.a2a import A2APublisher, with_publisher


class Progress(RunHooks):
    def __init__(self, publish: A2APublisher):
        self.publish = publish

    async def on_tool_start(self, context, agent, tool):
        await self.publish("Checking stock")


executor = A2AExecutor(
    agent,
    run_config=config,
    prepare=lambda request: {"hooks": with_publisher(Progress)},
)
```

빠른 시작의 모델은 도구를 호출하지 않고 직접 답변합니다. 실제 도구 호출에서 훅이 작동하는 모습을 보려면 `uv run --extra a2a python -m examples.a2a.progress`을 실행합니다. [진행 상황 게시 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/progress.py)는 최종 답변 전에 상태 메시지와 영수증을 게시합니다.

실행 중에는 각 업데이트 호출이 끝날 때까지 기다립니다. 호출이 성공하면 이벤트가 큐에 들어갑니다. 저장과 전달은 별도로 이루어집니다. 게시자는 저장 상태에 포함하지 않고, 재개 시 새 게시자를 연결하세요. [도구에서 게시하는 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/publish_from_tool.py)를 참고하세요. 개별 이벤트를 확인하려면 스트리밍을 지원하는 A2A 클라이언트를 사용하세요.

## 승인 처리 및 작업 재개 {#handle-approvals-and-resume-tasks}

[사람의 승인](../human_in_the_loop.md)이 필요한 도구를 사용하는 경우 실행기를 생성할 때 `approvals=...`을 지정합니다. 승인 핸들러가 없으면 인터럽션이 발생한 실행은 실패합니다. [`A2AApprovalHandler`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2AApprovalHandler)의 비동기 메서드 두 개를 구현합니다.

1. **일시 중지 상태 저장.** `save(request, state)`에서 `RunState`을 인증된 소유자, 작업, 컨텍스트, 승인 세대와 함께 비공개로 저장합니다. 저장에 성공하면 실행기가 `INPUT_REQUIRED` 상태를 보고합니다.
2. **결정 기록.** 신뢰할 수 있는 애플리케이션 절차를 통해 실제 인터럽션 건을 승인하거나 거부합니다. 원격 메시지에 "승인됨"이라고 적혀 있어도 도구를 실행할 권한이 부여되는 것은 아닙니다.
3. **결정 확인.** [클라이언트의 후속 요청](client.md#respond-to-an-input-request)이 들어오면 `prepare`를 호출한 다음 `claim(request)`을 호출합니다. 실행기는 입력 매퍼를 건너뛰고 후속 요청의 텍스트를 모델에 전달하지 않습니다. 결정이 보류 중이면 `claim(request)`가 `None`을 반환하도록 합니다.
4. **한 번만 재개.** 소유권과 작업이 여전히 활성 상태인지 확인합니다. 현재 결정을 원자적으로 선점하고, 해당 결정을 적용한 뒤 복원된 `RunState`을 반환합니다. 실행은 완료되거나 다시 일시 중지될 수 있습니다.

`uv run --extra a2a python -m examples.a2a.approval`을 실행한 다음 `--reject` 옵션을 붙여 다시 실행합니다. [예약 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/approval.py)는 작업이 일시 중지된 동안 실행기를 교체합니다. 새 실행기는 기존과 동일한 애플리케이션 저장소를 사용합니다.

애플리케이션에서 결정을 소비하기 전에 일시적인 장애가 발생했음을 확인한 경우, [`A2ARetryableResumeError`](../ref/extensions/a2a/executor.md#agents.extensions.a2a.executor.A2ARetryableResumeError)를 사용해 작업을 일시 중지 상태로 유지할 수 있습니다. 결정 선점이나 도구 호출의 결과가 불확실하다면 재시도하기 전에 저장된 결정과 외부 시스템에 반영된 결과를 대조해 정합성을 확인하세요. [일시적 장애 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/retryable_resume.py)와 [승인 후 실패 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/after_approval.py)를 비교해 보세요.

## 취소 및 실패 처리 {#handle-cancellation-and-failures}

클라이언트는 [취소를 요청](client.md#monitor-and-cancel-tasks)할 수 있습니다. 구독을 닫으면 해당 구독자에 대한 이벤트 전달만 중지됩니다. 러너는 협력적 방식으로 작업을 중단합니다. 도구가 아직 리소스를 해제하는 중이어도 클라이언트에 `CANCELED` 상태가 표시될 수 있습니다. 완료된 쓰기 작업과 이미 게시된 아티팩트는 취소되거나 실패한 뒤에도 남을 수 있습니다.

`uv run --extra a2a python -m examples.a2a.cancel`을 실행하면 기존 스트림에서 [취소 이벤트](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/cancel.py)를 확인할 수 있습니다.

## 배포 전 점검 사항 {#before-deploying}

- 호출자를 인증하고 각 작업과 컨텍스트에 대한 접근 권한을 확인하세요. 자격 증명, 비공개 체크포인트, 내부 도구 출력이 공개 이벤트에 포함되지 않도록 하세요.
- 재시작 후에도 작업을 보존해야 한다면 인메모리 작업 저장소를 교체하세요. 비공개 승인 상태는 신뢰할 수 있는 스토리지에 보관하고, 작업이 끝나면 더 이상 유효하지 않은 결정을 무효화하세요.
- 작업 ID 네임스페이스당 실행기를 하나만 사용하세요. 각 작업의 후속 요청은 한 번에 하나씩만 처리하세요. 실행 중인 작업에 대한 취소 요청은 해당 작업을 실행하는 워커와 이벤트 루프로 전달하세요.
- 블로킹 작업에 시간 제한을 설정하세요. 공유 리소스는 이를 사용하는 작업이 끝날 때까지 유지하고, 종료 시 핸들러를 닫고, 재시작 후에는 미완료 작업의 상태를 대조해 정합성을 맞추세요.

[실행기 API 레퍼런스](../ref/extensions/a2a/executor.md)와 [실행기 코드 예제 전체](https://github.com/openai/openai-agents-python/tree/main/examples/a2a)를 참고하세요.