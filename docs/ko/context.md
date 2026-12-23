---
search:
  exclude: true
---
# 컨텍스트 관리

컨텍스트는 여러 의미로 쓰이는 용어입니다. 여기서 다루는 컨텍스트는 크게 두 가지입니다.

1. 코드에서 로컬로 사용할 수 있는 컨텍스트: 도구 함수가 실행될 때, `on_handoff` 같은 콜백이나 생명주기 훅에서 필요할 수 있는 데이터와 의존성입니다.
2. LLM이 사용할 수 있는 컨텍스트: LLM이 응답을 생성할 때 볼 수 있는 데이터입니다.

## 로컬 컨텍스트 {#local-context}

로컬 컨텍스트는 [`RunContextWrapper`][agents.run_context.RunContextWrapper] 클래스와 그 안의 [`context`][agents.run_context.RunContextWrapper.context] 속성으로 표현됩니다. 사용 방식은 다음과 같습니다.

1. 원하는 Python 객체를 만듭니다. 일반적으로 데이터 클래스나 Pydantic 객체를 사용합니다.
2. 이 객체를 실행 메서드(예: `Runner.run(..., context=whatever)`)에 전달합니다.
3. 모든 도구 호출과 생명주기 훅 등에는 래퍼 객체인 `RunContextWrapper[T]`가 전달됩니다. 여기서 `T`는 컨텍스트 객체의 타입이며, 객체 자체는 `wrapper.context`을 통해 사용할 수 있습니다.

일부 런타임 전용 콜백에서는 SDK가 `RunContextWrapper[T]`의 특수화된 하위 클래스 인스턴스를 전달할 수 있습니다. 예를 들어 `FunctionTool` 인스턴스의 생명주기 훅은 일반적으로 `ToolContext`를 전달받습니다. 이 래퍼는 `tool_call_id`, `tool_name`, `tool_arguments`와 같은 도구 호출 메타데이터도 노출합니다.

**가장 중요한** 점은 한 에이전트 실행에 참여하는 모든 에이전트, 도구 함수, 생명주기 훅 등이 같은 _타입_의 컨텍스트를 사용해야 한다는 것입니다.

컨텍스트는 다음과 같은 용도로 사용할 수 있습니다.

-   실행에 필요한 컨텍스트 데이터(예: 사용자 이름, UID 또는 기타 사용자 정보)
-   의존성(예: 로거 객체, 데이터 가져오기 객체 등)
-   헬퍼 함수

!!! danger "참고"

    컨텍스트 객체는 LLM에 **전송되지 않습니다**. 이 객체는 로컬에서만 사용하며, 데이터를 읽거나 쓰고 메서드를 호출할 수 있습니다.

한 실행 내에서 파생된 래퍼는 동일한 애플리케이션 컨텍스트, 승인 상태, 사용량 추적 정보를 공유합니다. 중첩된 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 실행에는 다른 `tool_input`가 연결될 수 있지만, 기본적으로 애플리케이션 상태의 격리된 복사본이 제공되지는 않습니다.

### 로컬 컨텍스트를 통한 기능 노출 제어 {#use-local-context-for-capability-visibility}

함수 도구, MCP 도구, 핸드오프에 동일한 요청 정책이 적용되는 경우, 정책에 필요한 입력값이나 헬퍼를 애플리케이션 컨텍스트에 보관하세요. 각 SDK 인터페이스는 자체 콜백을 통해 현재 실행 컨텍스트를 노출합니다.

-   [`FunctionTool.is_enabled`][agents.tool.FunctionTool.is_enabled]는 `RunContextWrapper`을 전달받습니다.
-   [`Handoff.is_enabled`][agents.handoffs.Handoff.is_enabled]는 `RunContextWrapper`을 전달받습니다.
-   MCP [`tool_filter`](mcp.md#dynamic-tool-filtering)는 [`ToolFilterContext`][agents.mcp.ToolFilterContext]를 전달받으며, 이 객체의 `run_context` 속성에는 현재 `RunContextWrapper`가 들어 있습니다.

기능 목록을 따로 관리하는 대신, 공통 애플리케이션 정책을 각 콜백에 맞게 적용하세요. 이러한 콜백은 SDK가 현재 실행에 어떤 기능을 노출할지 제어하지만, 모델이 생성한 인수나 모델이 선택한 리소스에 대한 권한을 부여할 수는 없습니다. 함수 도구에서는 도구 구현 내에서 직접 권한을 확인하거나, 적절한 경우 [도구 입력 가드레일](guardrails.md#tool-guardrails)과 [승인](human_in_the_loop.md)을 사용해 권한을 확인하세요. MCP 서버는 자신이 보호하는 작업에 대한 권한을 직접 확인해야 합니다. `input_type`이 있는 핸드오프의 경우, 애플리케이션에서 부수 효과가 발생하기 전에 `on_handoff`의 시작 부분에서 파싱된 입력을 검사하세요. 권한 검사가 실패하면 반환하지 말고 예외를 발생시키세요. 도구 입력 가드레일은 핸드오프에 적용되지 않습니다. 콜백 생명주기에 대한 자세한 내용은 [핸드오프 입력](handoffs.md#handoff-inputs)을 참조하세요.

### `RunContextWrapper`의 주요 속성과 메서드 {#what-runcontextwrapper-exposes}

[`RunContextWrapper`][agents.run_context.RunContextWrapper]는 애플리케이션에서 정의한 컨텍스트 객체를 감싸는 래퍼입니다. 실제로 가장 자주 사용하는 항목은 다음과 같습니다.

-   변경 가능한 애플리케이션 상태와 의존성에 접근하는 데 쓰는 [`wrapper.context`][agents.run_context.RunContextWrapper.context]
-   현재 실행 전체의 요청 및 토큰 사용량을 집계한 [`wrapper.usage`][agents.run_context.RunContextWrapper.usage]
-   현재 실행이 [`Agent.as_tool()`][agents.agent.Agent.as_tool] 내부에서 진행될 때 구조화된 입력을 제공하는 [`wrapper.tool_input`][agents.run_context.RunContextWrapper.tool_input]
-   코드에서 승인 상태를 업데이트할 때 사용하는 [`wrapper.approve_tool(...)`][agents.run_context.RunContextWrapper.approve_tool] / [`wrapper.reject_tool(...)`][agents.run_context.RunContextWrapper.reject_tool]

`wrapper.context`만 애플리케이션에서 정의한 객체입니다. 나머지 필드는 SDK가 관리하는 런타임 메타데이터입니다.

나중에 휴먼인더루프 (HITL) 또는 내구성 있는 작업 워크플로를 위해 [`RunState`][agents.run_state.RunState]를 직렬화하면, 이 런타임 메타데이터도 상태와 함께 저장됩니다. 직렬화된 상태를 저장하거나 전송할 예정이라면 [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context]에 비밀 정보를 넣지 마세요.

대화 상태는 별개입니다. 대화 턴을 이어가는 방식에 따라 `result.to_input_list()`, `session`, `conversation_id`, `previous_response_id` 중 하나를 사용하세요. 선택 기준은 [결과](results.md), [에이전트 실행](running_agents.md), [세션](sessions/index.md)을 참조하세요.

```python
import asyncio
from dataclasses import dataclass

from agents import Agent, RunContextWrapper, Runner
from agents.decorators import tool


@dataclass
class UserInfo:  # (1)!
    name: str
    uid: int


@tool
async def fetch_user_age(wrapper: RunContextWrapper[UserInfo]) -> str:  # (2)!
    """Fetch the age of the user. Call this function to get user's age information."""
    return f"The user {wrapper.context.name} is 47 years old"


async def main():
    user_info = UserInfo(name="John", uid=123)

    agent = Agent[UserInfo](  # (3)!
        name="Assistant",
        tools=[fetch_user_age],
    )

    result = await Runner.run(  # (4)!
        starting_agent=agent,
        input="What is the age of the user?",
        context=user_info,
    )

    print(result.final_output)  # (5)!
    # The user John is 47 years old.


if __name__ == "__main__":
    asyncio.run(main())
```

1. 이 객체가 컨텍스트입니다. 여기서는 데이터 클래스를 사용했지만, 어떤 타입이든 사용할 수 있습니다.
2. 이 함수는 도구입니다. `RunContextWrapper[UserInfo]`을 인수로 받으며, 도구 구현에서는 컨텍스트에서 데이터를 읽습니다.
3. 에이전트에 제네릭 타입 `UserInfo`을 지정해 타입 검사기가 오류를 감지할 수 있도록 합니다. 예를 들어, 다른 컨텍스트 타입을 받는 도구를 전달하면 오류를 감지할 수 있습니다.
4. 컨텍스트를 `run` 함수에 전달합니다.
5. 에이전트가 도구를 올바르게 호출해 나이를 알아냅니다.

---

### 고급: `ToolContext` {#advanced-toolcontext}

실행 중인 도구의 이름, 호출 ID, 가공되지 않은 인수 문자열 등 추가 메타데이터에 접근해야 하는 경우가 있습니다.  
이때 `RunContextWrapper`를 확장한 [`ToolContext`][agents.tool_context.ToolContext] 클래스를 사용할 수 있습니다.

```python
from typing import Annotated
from pydantic import BaseModel, Field
from agents import Agent
from agents.decorators import tool
from agents.tool_context import ToolContext


class WeatherContext(BaseModel):
    user_id: str


class Weather(BaseModel):
    city: str = Field(description="The city name")
    temperature_range: str = Field(description="The temperature range in Celsius")
    conditions: str = Field(description="The weather conditions")


@tool
def get_weather(
    ctx: ToolContext[WeatherContext], city: Annotated[str, "The city to get the weather for"]
) -> Weather:
    print(
        f"[debug] Tool context: (name: {ctx.tool_name}, call_id: {ctx.tool_call_id}, args: {ctx.tool_arguments})"
    )
    return Weather(city=city, temperature_range="14-20C", conditions="Sunny with wind.")


agent = Agent(
    name="Weather Agent",
    instructions="You are a helpful agent that can tell the weather of a given city.",
    tools=[get_weather],
)
```

`ToolContext`은 `RunContextWrapper`과 동일한 `.context` 속성을 제공하며,  
현재 도구 호출에만 해당하는 다음 필드도 제공합니다.

- `tool_name` – 호출되는 도구의 이름  
- `tool_call_id` – 이 도구 호출의 고유 식별자  
- `tool_arguments` – 도구에 전달된 가공되지 않은 인수 문자열  
- `tool_namespace` – 도구를 `tool_namespace()` 또는 네임스페이스를 사용하는 다른 인터페이스를 통해 로드한 경우 해당 호출의 Responses 네임스페이스  
- `qualified_tool_name` – 네임스페이스가 있는 경우 해당 네임스페이스가 포함된 도구 이름  

실행 중 도구 수준의 메타데이터가 필요하면 `ToolContext`를 사용하세요.  
에이전트와 도구 간에 일반적인 컨텍스트를 공유하는 데는 `RunContextWrapper`으로 충분합니다. `ToolContext`은 `RunContextWrapper`을 확장하므로, 중첩된 `Agent.as_tool()` 실행에서 구조화된 입력이 제공된 경우 `.tool_input`도 노출할 수 있습니다.

---

## 에이전트/LLM 컨텍스트 {#agentllm-context}

LLM이 호출될 때 볼 수 있는 데이터는 **대화 기록에 있는 것뿐입니다**. 따라서 새 데이터를 LLM에 제공하려면 해당 데이터가 대화 기록에 포함되도록 해야 합니다. 다음과 같은 방법이 있습니다.

1. 에이전트의 `instructions`에 데이터를 추가할 수 있습니다. 이를 "시스템 프롬프트" 또는 "개발자 메시지"라고도 합니다. 시스템 프롬프트는 고정된 문자열일 수도 있고, 컨텍스트를 받아 문자열을 반환하는 동적 함수일 수도 있습니다. 사용자 이름이나 현재 날짜처럼 항상 유용한 정보를 제공할 때 흔히 사용하는 방법입니다.
2. `Runner.run` 함수를 호출할 때 `input`에 데이터를 추가합니다. `instructions`를 사용하는 방법과 비슷하지만, [명령 우선순위](https://cdn.openai.com/spec/model-spec-2024-05-08.html#follow-the-chain-of-command)가 더 낮은 메시지를 사용할 수 있습니다.
3. 모델이 `FunctionTool`를 호출해 _필요할 때_ 데이터를 가져오도록 합니다. 로컬 이미지를 공개적으로 호스팅하지 않고 [반환하려면](tools.md#returning-images-or-files-from-function-tools) `ToolOutputImage.image_url`을 Base64 데이터 URL로 설정하세요. SDK는 도구 결과와 함께 이미지를 Responses API로 전송합니다.
4. 검색(retrieval) 또는 웹 검색을 사용합니다. 파일이나 데이터베이스(검색), 또는 웹(웹 검색)에서 관련 데이터를 가져올 수 있는 특수 도구입니다. 관련 맥락 데이터를 근거로 응답을 생성하는 데 유용합니다.