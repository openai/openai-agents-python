---
search:
  exclude: true
---
# A2A를 통한 원격 에이전트 호출

[`A2AClient`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient)를 사용하면 Python에서 원격 에이전트를 호출할 수 있습니다. 직접 요청을 보내거나 [함수 도구](#call-a-remote-agent-from-a-tool)를 통해 로컬 에이전트에 특정 작업을 제공할 수 있습니다.

## 빠른 시작 {#quickstart}

[A2A 확장을 설치합니다](index.md#install-the-extension). 이 로컬 데모에서는 [Agents SDK 저장소](https://github.com/openai/openai-agents-python)의 루트에서 [uv](https://docs.astral.sh/uv/)를 사용합니다. 한 터미널에서 [예제 창고 서비스](executor.md#quickstart)를 시작합니다. 데모는 인증 없이 루프백에서 실행됩니다. 로컬 테스트 데이터만 사용합니다.

```bash
uv run --extra a2a --with uvicorn python -m uvicorn examples.a2a.server:create_app --factory --host 127.0.0.1 --port 8765
```

이 코드를 저장소 루트에 `lookup.py`로 저장합니다. 창고 서비스는 상품명을 받아 JSON 재고 보고서 하나가 포함된 태스크를 반환합니다. 보고서를 읽기 전에 태스크 상태를 확인합니다.

```python
import asyncio

from a2a.helpers import get_data_parts, get_message_text
from a2a.types import Message, TaskState
from pydantic import BaseModel, Field

from agents.extensions.a2a import A2AClient


class Stock(BaseModel):
    product: str
    available: int = Field(ge=0)


client = A2AClient(
    rpc_url="http://127.0.0.1:8765/rpc",
    card_url="http://127.0.0.1:8765/.well-known/agent-card.json",
)


async def main():
    reply = await client.send_message("blue mugs", accepted_output_modes=["application/json"])
    if isinstance(reply, Message):
        print(get_message_text(reply))
    elif reply.status.state == TaskState.TASK_STATE_COMPLETED:
        report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
        print(f"{report.product}: {report.available} available")
    else:
        print(reply.id, TaskState.Name(reply.status.state))


if __name__ == "__main__":
    asyncio.run(main())
```

두 번째 터미널에서 저장소 루트로 이동해 `uv run --extra a2a python lookup.py`를 실행합니다. `blue mugs: 7 available`이 출력됩니다. 다음 예제에서도 사용할 수 있도록 서비스를 계속 실행해 둡니다. 모든 예제를 마치면 Ctrl+C를 눌러 서비스를 중지합니다.

## 에이전트 검색 {#discover-an-agent}

[에이전트 카드](https://a2a-protocol.org/v1.0.0/topics/agent-discovery/)는 서비스의 스킬, 인터페이스, 기능을 알려 줍니다. 엔드포인트 URL은 신뢰할 수 있는 출처에서 가져옵니다. `card_url`를 지정하면 클라이언트는 각 RPC를 호출하기 전에 카드를 가져와, 구성된 A2A 1.0 JSON-RPC 엔드포인트가 카드에 명시되어 있는지 확인합니다. 카드를 직접 확인할 수도 있습니다.

다음 코드에서는 `lookup.py`의 정의를 사용합니다. `await`를 사용하는 문은 `main()` 안에서 실행합니다.

```python
card = await client.discover()
print(card.name, [skill.id for skill in card.skills])
```

창고 서비스는 `inventory` 스킬을 제공합니다. 카드의 텍스트는 원격 데이터로 취급합니다. 사용할 엔드포인트와 자격 증명은 애플리케이션 코드에서 결정합니다. 신뢰할 수 있는 스냅샷을 재사용하려면 새 클라이언트를 생성할 때 `card_url` 대신 `card=card`를 전달합니다. 스냅샷을 갱신할 때는 해당 클라이언트도 교체합니다.

## 메시지 전송 및 결과 확인 {#send-a-message-and-read-the-result}

[`send_message()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.send_message)는 프로토콜의 [메시지 전송](https://a2a-protocol.org/v1.0.0/specification/#311-send-message) 작업을 구현합니다. 텍스트 또는 `Part` 객체의 시퀀스를 전달합니다. JSON 값은 데이터 파트로 전달합니다. JSON 문자열을 보내면 텍스트 파트가 생성됩니다.

`accepted_output_modes`은 읽을 수 있는 형식을 지정합니다. 반환된 파트를 사용하기 전에 서비스가 정한 규약에 맞는지 확인합니다. 빠른 시작 예제에서는 이 창고 서비스가 데이터 파트 하나를 반환한다고 가정합니다. 다른 서비스는 아티팩트를 여러 개 반환하거나 메시지로 바로 응답할 수 있습니다.

| 응답 | 다음 단계 |
| --- | --- |
| `Message` | 메시지 파트를 읽습니다. 상태를 조회할 태스크가 없을 수도 있습니다. |
| 상태가 `SUBMITTED` 또는 `WORKING`인 `Task` | 태스크 ID를 보관하고 [상태 변경을 확인합니다](#monitor-and-cancel-tasks). |
| 상태가 `INPUT_REQUIRED`인 `Task` | 서비스에 필요한 정보를 확인하고 [태스크를 계속 진행합니다](#respond-to-an-input-request). |
| 상태가 `AUTH_REQUIRED`인 `Task` | 서비스의 인증 절차를 따릅니다. 메시지에 자격 증명을 넣지 않습니다. |
| 상태가 `COMPLETED`인 `Task` | 아티팩트를 읽습니다. |
| 상태가 `FAILED`, `REJECTED` 또는 `CANCELED`인 `Task` | 태스크의 최종 결과를 처리합니다. RPC가 성공해도 태스크는 성공하지 못했을 수 있습니다. |

## 대화 이어가기 {#continue-a-conversation}

다른 상품을 문의하려면 이전 `context_id`를 포함해 새 메시지를 보냅니다. 창고 서비스는 새 태스크를 생성합니다. 해당 컨텍스트의 기록을 어디까지 보존할지는 서비스가 결정합니다.

```python
first = await client.send_message("blue mugs")
if first.context_id:
    second = await client.send_message("green mugs", context_id=first.context_id)
    print(second.context_id == first.context_id)
```

컨텍스트 ID가 없을 수도 있습니다. ID를 보관할 때는 해당 ID가 속한 서비스 및 인증된 사용자와 함께 저장합니다. [멀티턴 상호작용](https://a2a-protocol.org/v1.0.0/specification/#34-multi-turn-interactions)과 [서버 측 대화 기록](executor.md#maintain-conversation-history)을 참고하세요.

## 입력 요청에 대한 응답 {#respond-to-an-input-request}

서비스가 기존 태스크에 대해 추가 정보를 요청하면 [`continue_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.continue_task)를 사용합니다. 이 메서드는 `GetTask`을 호출해 상태가 `INPUT_REQUIRED`인지 확인한 뒤, 태스크 ID를 포함한 새 메시지를 보냅니다. 두 작업 사이에 다른 호출자가 태스크를 변경할 수 있습니다. 여러 응답이 동시에 전송되지 않도록 애플리케이션에서 조정합니다.

예를 들어 서비스가 어느 창고를 검색할지 물을 수 있습니다. 이 함수는 태스크가 창고 선택을 기다리고 있음을 애플리케이션에서 확인한 경우, 구조화된 파트로 응답합니다.

```python
from a2a.types import Part, Task
from google.protobuf.struct_pb2 import Value


async def select_site(peer: A2AClient, task: Task):
    site = Value()
    site.struct_value.update({"site": "east"})
    return await peer.continue_task(
        [Part(data=site)],
        task_id=task.id,
        context_id=task.context_id or None,
        accepted_output_modes=["application/json"],
    )
```

[구조화된 입력 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/structured.py)를 [포트 8754에서 실행되는 별도 데모 서비스](https://github.com/openai/openai-agents-python/tree/main/examples/a2a/client)와 함께 실행해 보세요. 포트 8765에서 실행되는 빠른 시작 서비스는 창고 선택을 요청하지 않습니다. [실행기 승인](executor.md#handle-approvals-and-resume-tasks)을 사용하는 서비스도 `INPUT_REQUIRED` 상태를 반환할 수 있습니다. 이 경우 후속 요청은 서비스의 애플리케이션에서 승인 여부를 결정했는지 확인합니다.

## 태스크 모니터링 및 취소 {#monitor-and-cancel-tasks}

오래 걸리는 작업에는 `return_immediately=True`로 빠른 응답을 요청합니다. 서비스가 이미 작업을 완료했을 수도 있습니다. 같은 원격 서비스에서 받은 태스크를 조회하려면 `refresh_task()`를 사용하고, 저장된 ID로 조회하려면 `get_task()`를 사용합니다. 두 메서드 모두 [태스크 조회](https://a2a-protocol.org/v1.0.0/specification/#313-get-task) 작업을 한 번 수행합니다.

빠른 시작 서비스는 시간이 오래 걸리는 재고 재집계를 시뮬레이션합니다. 이 예제는 최대 세 번의 폴링 간격에 걸쳐 상태를 확인한 뒤, 재집계가 여전히 진행 중이면 취소를 요청합니다.

```python
from a2a.types import Task

reply = await client.send_message("recount blue mugs", return_immediately=True)
active = {TaskState.TASK_STATE_SUBMITTED, TaskState.TASK_STATE_WORKING}
if isinstance(reply, Task):
    for _ in range(3):
        if reply.status.state not in active:
            break
        await asyncio.sleep(0.5)
        reply = await client.refresh_task(reply)
    if reply.status.state in active:
        reply = await client.cancel_task(reply.id, context_id=reply.context_id or None)
    print(TaskState.Name(reply.status.state))
```

[`cancel_task()`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AClient.cancel_task)만 [태스크 취소](https://a2a-protocol.org/v1.0.0/specification/#315-cancel-task) 요청을 보냅니다. 반환된 상태를 확인합니다. 요청이 도착하기 전에 작업이 끝날 수도 있습니다. 로컬에서 타임아웃이 발생하거나 작업이 취소되어도 서비스에 중지 요청을 보내지는 않습니다.

## 도구를 통한 원격 에이전트 호출 {#call-a-remote-agent-from-a-tool}

모델에는 범위가 좁은 작업만 제공합니다. 서비스 URL과 권한 부여는 애플리케이션에서 관리합니다. 이 도구는 빠른 시작의 `client`과 `Stock` 정의를 사용하며, 요청한 상품의 검증된 재고 수량만 반환합니다.

```python
from typing import Literal

from agents import Agent
from agents.decorators import tool


@tool
async def check_stock(color: Literal["blue", "green"]) -> int:
    """Return the available mug count for the selected color."""
    product = f"{color} mugs"
    reply = await client.send_message(product, accepted_output_modes=["application/json"])
    if isinstance(reply, Message) or reply.status.state != TaskState.TASK_STATE_COMPLETED:
        raise ValueError("No completed stock report")
    report = Stock.model_validate(get_data_parts(reply.artifacts[0].parts)[0])
    if report.product != product:
        raise ValueError("Unexpected product")
    return report.available


buyer = Agent(name="Buyer", tools=[check_stock])
```

별도 데모 서비스를 대상으로 실행하는 전체 과정은 [도구 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/as_tool.py)를 참고하세요. 구매 에이전트를 실제 모델로 실행하려면 OpenAI API 키가 필요하며 사용 요금이 발생합니다.

## 인증 및 HTTP 클라이언트 구성 {#configure-authentication-and-http-clients}

프로덕션 환경에서는 HTTPS를 사용합니다. 비공개 서비스의 경우 RPC 자격 증명을 전달할 `httpx2.AsyncClient` 인스턴스를 `http_client` 매개변수에 지정합니다. 기본적으로 카드는 인증 없이 가져옵니다. 카드를 가져오는 데 인증이 필요하면 별도의 `card_http_client`을 사용합니다. 자격 증명의 사용 범위를 의도한 엔드포인트로 제한하고, 재시도와 요청을 재전송하는 인증 흐름을 비활성화한 뒤, 사용이 끝나면 두 클라이언트를 모두 닫습니다. [인증이 필요한 에이전트 검색](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/authenticated.py)을 참고하세요.

## 오류 및 결과가 불확실한 요청 처리 {#handle-errors-and-uncertain-outcomes}

통신에 실패하면 [`A2AError`](../ref/extensions/a2a/client.md#agents.extensions.a2a.client.A2AError) 예외를 처리합니다. `reason`으로 실패 유형을 분류하고, `outcome_unknown`로 요청이 실제로 반영되었는지 확인할 필요가 있는지 판단합니다. 예를 들어 창고 서비스가 예약을 접수한 뒤 타임아웃이 발생할 수 있습니다.

- 태스크 ID를 알고 있다면 같은 클라이언트에서 `get_task(task_id, context_id=context_id)`를 호출하고, 결과를 애플리케이션의 상태와 대조해 조정합니다. 태스크가 여전히 입력을 기다린다고 해서 이전 요청이 유실되었다는 뜻은 아닙니다.
- 첫 응답을 받지 못했다면 서비스에서 자체 요청 조회 기능을 제공하는지 확인하고, 가능하면 이를 사용합니다. 그렇지 않으면 처리를 중단하고 상태를 수동으로 확인해 조정합니다. `message_id`만 재사용해서는 중복 예약을 방지할 수 없습니다.
- 호출 측 작업이 취소되었다면 별도의 작업으로 태스크를 확인합니다. 클라이언트는 취소를 전파하며 요청을 자동으로 재시도하지 않습니다.

데드라인, 한도, 오류 원인은 [응답 유실 후 복구](https://github.com/openai/openai-agents-python/blob/main/examples/a2a/client/reconcile.py)와 [클라이언트 API 레퍼런스](../ref/extensions/a2a/client.md)를 참고하세요.