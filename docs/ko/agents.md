---
search:
  exclude: true
---
# 에이전트

에이전트는 앱을 구성하는 핵심 요소입니다. 에이전트는 지침과 도구를 갖춘 대규모 언어 모델(LLM)로, 핸드오프, 가드레일, structured outputs와 같은 런타임 동작을 선택적으로 설정할 수 있습니다.

`SandboxAgent`이 아니라 단일 기본 `Agent`을 정의하거나 사용자 지정하려면 이 페이지를 참고하세요. 여러 에이전트의 협업 방식을 결정하려면 [에이전트 오케스트레이션](multi_agent.md)을 읽어보세요. 매니페스트에 정의된 파일과 샌드박스 자체 기능을 갖춘 격리된 작업 공간에서 에이전트를 실행하려면 [샌드박스 에이전트 개념](sandbox/guide.md)을 읽어보세요.

SDK는 OpenAI 모델에 기본적으로 Responses API를 사용하지만, 여기서 차이는 오케스트레이션에 있습니다. `Agent`와 `Runner`을 함께 사용하면 SDK가 턴, 도구, 가드레일, 핸드오프, 세션을 관리합니다. 이 실행 루프를 직접 제어하려면 Responses API를 직접 사용하세요.

## 다음 가이드 선택 {#choose-the-next-guide}

이 페이지를 에이전트 정의의 출발점으로 삼고, 다음에 결정할 사항에 맞는 가이드로 이동하세요.

| 원하는 작업 | 다음 가이드 |
| --- | --- |
| 모델 또는 제공자 설정 선택 | [모델](models/index.md) |
| 에이전트에 기능 추가 | [도구](tools.md) |
| 실제 저장소, 문서 묶음 또는 격리된 작업 공간에서 에이전트 실행 | [샌드박스 에이전트 빠른 시작](sandbox_agents.md) |
| 관리자 방식 오케스트레이션과 핸드오프 중 선택 | [에이전트 오케스트레이션](multi_agent.md) |
| 핸드오프 동작 구성 | [핸드오프](handoffs.md) |
| 턴 실행, 이벤트 스트리밍 또는 대화 상태 관리 | [에이전트 실행](running_agents.md) |
| 최종 출력, 실행 항목 또는 재개 가능한 상태 확인 | [결과](results.md) |
| 로컬 종속성과 런타임 상태 공유 | [컨텍스트 관리](context.md) |

## 기본 구성 {#basic-configuration}

가장 자주 사용하는 에이전트 속성은 다음과 같습니다.

| 속성 | 필수 여부 | 설명 |
| --- | --- | --- |
| `name` | 예 | 사람이 읽을 수 있는 에이전트 이름 |
| `instructions` | 아니요 | 시스템 프롬프트 또는 동적 지침 콜백입니다. 설정을 적극 권장합니다. [동적 지침](#dynamic-instructions)을 참고하세요. |
| `handoff_description` | 아니요 | 이 에이전트가 핸드오프 대상으로 제시될 때 표시되는 짧은 설명 |
| `handoffs` | 아니요 | 전문 에이전트에 대화를 위임합니다. [핸드오프](handoffs.md)를 참고하세요. |
| `model` | 아니요 | 사용할 LLM입니다. [모델](models/index.md)을 참고하세요. |
| `model_settings` | 아니요 | `temperature`, `top_p`, `tool_choice` 등의 모델 조정 매개변수 |
| `tools` | 아니요 | 에이전트가 호출할 수 있는 도구입니다. [도구](tools.md)를 참고하세요. |
| `mcp_servers` | 아니요 | 에이전트에 MCP 기반 도구를 제공하는 MCP 서버입니다. [MCP 가이드](mcp.md)를 참고하세요. |
| `mcp_config` | 아니요 | MCP 도구의 스키마를 엄격 모드로 변환하거나 MCP 오류의 형식을 지정하는 등 도구를 준비하는 방식을 세부 조정합니다. [에이전트 수준의 MCP 구성](mcp.md#agent-level-mcp-configuration)을 참고하세요. |
| `input_guardrails` | 아니요 | 이 에이전트가 실행을 시작할 때 입력을 검사합니다. 다른 에이전트에서 이 에이전트로 핸드오프할 때도 입력을 검사하려면 [핸드오프 후 입력 가드레일](guardrails.md#input-guardrails-after-a-handoff)을 활성화하세요. |
| `output_guardrails` | 아니요 | 이 에이전트의 최종 출력에 적용되는 가드레일입니다. [가드레일](guardrails.md)을 참고하세요. |
| `output_type` | 아니요 | 일반 텍스트 대신 사용할 구조화된 출력 타입입니다. [출력 타입](#output-types)을 참고하세요. |
| `hooks` | 아니요 | 에이전트 범위의 수명 주기 콜백입니다. [수명 주기 이벤트(훅)](#lifecycle-events-hooks)을 참고하세요. |
| `tool_use_behavior` | 아니요 | 도구 결과를 모델에 다시 전달할지, 실행을 종료할지 제어합니다. [도구 사용 동작](#tool-use-behavior)을 참고하세요. |
| `reset_tool_choice` | 아니요 | 도구 호출이 반복되지 않도록 호출 후 `tool_choice`를 재설정합니다(기본값: `True`). [도구 사용 강제](#forcing-tool-use)를 참고하세요. |

```python
from agents import Agent
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Haiku agent",
    instructions="Always respond in haiku form",
    model="gpt-6.2-sol",
    tools=[get_weather],
)
```

이 섹션의 모든 내용은 `Agent`에 적용됩니다. `SandboxAgent`는 같은 개념을 바탕으로 작업 공간 범위의 실행을 위한 `default_manifest`, `base_instructions`, `capabilities`, `run_as`를 추가합니다. [샌드박스 에이전트 개념](sandbox/guide.md)을 참고하세요.

## 저장된 프롬프트에서의 마이그레이션 {#prompt-templates}

OpenAI는 2026년 11월 30일에 저장된 프롬프트 객체 지원을 종료했습니다. 에이전트 구성에서 `prompt`을 제거하고 애플리케이션 코드에서 지침과 입력을 구성하세요.

- 신뢰할 수 있는 지침에는 `Agent.instructions`을 사용하세요. 문자열이나 [지침을 반환하는 함수](#dynamic-instructions)를 전달하세요.
- `Runner.run()`에 입력을 전달하세요. 사용자가 제공한 값은 사용자 메시지에 유지하세요. 저장된 프롬프트에 메시지가 여러 개 있었다면 입력 목록에서 각 메시지의 역할과 순서를 유지하세요.
- 저장된 프롬프트에 모델, 모델 설정 또는 도구가 지정되어 있었다면 에이전트에서 `Agent.model`, `Agent.model_settings`, `Agent.tools`를 사용해 구성하세요.

각 프롬프트 버전을 다시 만들고 테스트하는 절차는 [OpenAI 마이그레이션 가이드](https://developers.openai.com/api/docs/guides/prompting/migrate-from-prompt-object)를 참고하세요.

## 컨텍스트 {#context}

에이전트는 `context` 타입을 매개변수로 받는 제네릭입니다. 컨텍스트는 의존성 주입 수단입니다. 직접 객체를 만들어 `Runner.run()`에 전달하면 모든 에이전트, 도구, 핸드오프 등에 전달되며, 에이전트 실행에 필요한 의존성과 상태를 한곳에 담을 수 있습니다. 모든 Python 객체를 컨텍스트로 사용할 수 있습니다.

`RunContextWrapper`의 전체 API, 공유 사용량 추적, 중첩된 `tool_input`, 직렬화 시 주의 사항은 [컨텍스트 가이드](context.md)를 참고하세요.

```python
from dataclasses import dataclass


@dataclass
class Purchase:
    id: str


@dataclass
class UserContext:
    name: str
    uid: str
    is_pro_user: bool

    async def fetch_purchases(self) -> list[Purchase]:
        # implement your logic here
        return []


agent = Agent[UserContext](
    ...,
)
```

## 출력 타입 {#output-types}

기본적으로 에이전트는 일반 텍스트(즉, `str`)를 출력합니다. 에이전트가 특정 타입의 출력을 생성하게 하려면 `output_type` 매개변수를 사용하세요. 일반적으로 [Pydantic](https://docs.pydantic.dev/) 객체를 사용하지만, 데이터 클래스, 리스트, TypedDict 등 Pydantic [TypeAdapter](https://docs.pydantic.dev/latest/api/type_adapter/)로 감쌀 수 있는 모든 타입을 지원합니다.

```python
from pydantic import BaseModel
from agents import Agent


class CalendarEvent(BaseModel):
    name: str
    date: str
    participants: list[str]


agent = Agent(
    name="Calendar extractor",
    instructions="Extract calendar events from text",
    output_type=CalendarEvent,
)
```

!!! note

    `output_type`를 전달하면 모델은 일반 텍스트 응답 대신 [structured outputs](https://platform.openai.com/docs/guides/structured-outputs)를 사용합니다.

## 멀티 에이전트 시스템 설계 패턴 {#multi-agent-system-design-patterns}

멀티 에이전트 시스템을 설계하는 방법은 다양하지만, 폭넓게 적용할 수 있는 다음 두 가지 패턴이 흔히 사용됩니다.

1. 관리자(agents as tools): 중앙 관리자 또는 오케스트레이터가 전문 하위 에이전트를 도구로 호출하면서 대화 제어권을 유지합니다.
2. 핸드오프: 동등한 에이전트 간에 제어권을 넘겨, 전문 에이전트가 대화를 이어받습니다. 이 방식은 탈중앙화되어 있습니다.

자세한 내용은 [에이전트 구축 실전 가이드](https://cdn.openai.com/business-guides-and-resources/a-practical-guide-to-building-agents.pdf)를 참고하세요.

### 관리자(agents as tools) {#manager-agents-as-tools}

`customer_facing_agent`은 사용자와의 모든 상호작용을 처리하고, 도구로 노출된 전문 하위 에이전트를 호출합니다. 자세한 내용은 [도구](tools.md#agents-as-tools) 문서를 참고하세요.

```python
from agents import Agent

booking_agent = Agent(...)
refund_agent = Agent(...)

customer_facing_agent = Agent(
    name="Customer-facing agent",
    instructions=(
        "Handle all direct user communication. "
        "Call the relevant tools when specialized expertise is needed."
    ),
    tools=[
        booking_agent.as_tool(
            tool_name="booking_expert",
            tool_description="Handles booking questions and requests.",
        ),
        refund_agent.as_tool(
            tool_name="refund_expert",
            tool_description="Handles refund questions and requests.",
        ),
    ],
)
```

### 핸드오프 {#handoffs}

핸드오프 대상으로 설정된 하위 에이전트에는 현재 에이전트가 대화를 위임할 수 있습니다. 핸드오프가 발생하면 위임을 받은 에이전트가 대화 기록을 전달받아 대화를 이어갑니다. 이 패턴을 사용하면 단일 작업에 특화된 에이전트를 모듈처럼 구성할 수 있습니다. 자세한 내용은 [핸드오프](handoffs.md) 문서를 참고하세요.

```python
from agents import Agent

booking_agent = Agent(...)
refund_agent = Agent(...)

triage_agent = Agent(
    name="Triage agent",
    instructions=(
        "Help the user with their questions. "
        "If they ask about booking, hand off to the booking agent. "
        "If they ask about refunds, hand off to the refund agent."
    ),
    handoffs=[booking_agent, refund_agent],
)
```

## 동적 지침 {#dynamic-instructions}

실행마다 지침을 다르게 적용하려면 `Agent.instructions`를 일반 함수 또는 `async` 함수로 설정하세요. SDK는 실행 컨텍스트 래퍼와 에이전트를 이 순서대로 함수에 전달합니다. 함수는 지침 텍스트를 반환합니다.

[동적 지침 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/basic/dynamic_system_prompt.py)에서는 실행 컨텍스트를 사용해 응답 스타일을 선택하고 사용자 메시지는 `Runner.run()`에 별도로 전달합니다.

```python
from agents import Agent, RunContextWrapper


def dynamic_instructions(context: RunContextWrapper[UserContext], agent: Agent[UserContext]) -> str:
    return f"The user's name is {context.context.name}. Help them with their questions."


agent = Agent[UserContext](
    name="Triage agent",
    instructions=dynamic_instructions,
)
```

## 수명 주기 이벤트(훅) {#lifecycle-events-hooks}

에이전트의 수명 주기를 관찰해야 할 때가 있습니다. 예를 들어 특정 이벤트가 발생할 때 이벤트를 로깅하거나, 데이터를 미리 가져오거나, 사용량을 기록할 수 있습니다.

훅의 적용 범위는 두 가지입니다.

- [`RunHooks`][agents.lifecycle.RunHooks]는 다른 에이전트로의 핸드오프를 포함해 `Runner.run(...)` 호출 전체를 관찰합니다.
- [`AgentHooks`][agents.lifecycle.AgentHooks]는 `agent.hooks`을 통해 특정 에이전트 인스턴스에 연결됩니다.

이벤트에 따라 콜백에 전달되는 컨텍스트도 달라집니다.

- 에이전트 시작 및 종료 훅은 원래 컨텍스트를 감싸고 공유 실행 사용량 상태를 담는 [`AgentHookContext`][agents.run_context.AgentHookContext]를 받습니다.
- LLM, 도구, 핸드오프 훅은 [`RunContextWrapper`][agents.run_context.RunContextWrapper]를 받습니다.

일반적인 훅 실행 시점:

- `on_agent_start`: 특정 에이전트가 실행을 시작할 때. `on_agent_end`: 해당 에이전트가 최종 출력 생성을 마쳤을 때
- `on_llm_start` / `on_llm_end`: 각 모델 호출 직전과 직후
- `on_tool_start` / `on_tool_end`: 각 로컬 도구 호출 전후. 함수 도구에서 훅의 `context`는 일반적으로 `ToolContext`이므로 `tool_call_id`과 같은 도구 호출 메타데이터를 확인할 수 있습니다.
- `on_handoff`: 제어권이 한 에이전트에서 다른 에이전트로 넘어갈 때

`AgentHooks.on_handoff`은 제어권을 넘기는 에이전트에서 실행됩니다. `agent` 매개변수는 제어권을 받는 에이전트이고, `source`는 훅이 연결되어 있으며 제어권을 넘기는 에이전트입니다. 예를 들어 Triage가 Billing으로 핸드오프하면 SDK는 `agent=Billing`과 `source=Triage`을 전달해 Triage의 훅을 호출합니다.

전체 워크플로를 하나의 관찰자로 모니터링하려면 `RunHooks`을 사용하고, 특정 에이전트의 수명 주기 콜백만 실행하려면 `AgentHooks`를 사용하세요.

```python
from agents import Agent, RunHooks, Runner


class LoggingHooks(RunHooks):
    async def on_agent_start(self, context, agent):
        print(f"Starting {agent.name}")

    async def on_llm_end(self, context, agent, response):
        print(f"{agent.name} produced {len(response.output)} output items")

    async def on_agent_end(self, context, agent, output):
        print(f"{agent.name} finished with usage: {context.usage}")


agent = Agent(name="Assistant", instructions="Be concise.")
result = await Runner.run(agent, "Explain quines", hooks=LoggingHooks())
print(result.final_output)
```

전체 콜백 API는 [수명 주기 API 레퍼런스](ref/lifecycle.md)를 참고하세요.

## 가드레일 {#guardrails}

가드레일을 사용하면 에이전트가 실행되는 동안 사용자 입력의 검사 및 검증을 병렬로 수행하고, 에이전트 출력이 생성된 후에는 그 출력을 검사 및 검증할 수 있습니다. 예를 들어 사용자 입력과 에이전트 출력이 주제에 부합하는지 확인할 수 있습니다. 자세한 내용은 [가드레일](guardrails.md) 문서를 참고하세요.

## 에이전트 복제 및 복사 {#cloningcopying-agents}

에이전트의 `clone()` 메서드를 사용하면 에이전트를 복제하고 원하는 속성을 변경할 수 있습니다.

```python
pirate_agent = Agent(
    name="Pirate",
    instructions="Write like a pirate",
    model="gpt-6.2-sol",
)

robot_agent = pirate_agent.clone(
    name="Robot",
    instructions="Write like a robot",
)
```

`clone()`은 `dataclasses.replace`를 사용하므로 얕은 복사를 수행합니다. `tools`, `handoffs`, `mcp_servers`, `input_guardrails`, `output_guardrails`처럼 재정의하지 않은 리스트 속성은 원래 에이전트가 가진 리스트와 동일한 객체를 참조합니다. 따라서 어느 쪽 에이전트에서든 리스트를 변경하면 두 에이전트 모두에 영향을 줍니다. 복제본에 독립적인 리스트를 부여하려면 `pirate_agent.clone(tools=[*pirate_agent.tools, extra_tool])`과 같이 새 리스트를 전달하세요. 새 리스트로 복사한 항목은 별도로 교체하지 않는 한 기존과 동일한 도구 또는 핸드오프 객체를 참조합니다.

## 도구 사용 강제 {#forcing-tool-use}

도구 목록을 제공해도 LLM이 항상 도구를 사용하는 것은 아닙니다. [`ModelSettings.tool_choice`][agents.model_settings.ModelSettings.tool_choice]를 설정하면 도구 사용을 강제할 수 있습니다. 유효한 값은 다음과 같습니다.

1. `auto`: LLM이 도구 사용 여부를 결정합니다.
2. `required`: LLM이 사용 가능한 도구 중에서 하나를 선택해 사용해야 합니다.
3. `none`: LLM이 도구를 _사용하지 않아야_ 합니다.
4. `my_tool`과 같은 특정 문자열: LLM이 지정된 도구를 사용해야 합니다.

읽기 전용 요청에는 읽기 전용 도구만 노출하세요. 예를 들어 사용자가 티켓 상태를 물었는데 사용 가능한 도구가 댓글을 추가하거나 티켓을 닫는 것뿐이라면, `required`로 인해 첫 도구 호출에서 티켓이 변경될 수 있습니다. `Agent.reset_tool_choice`는 에이전트가 도구를 사용한 후에만 적용됩니다. 모델이 도구를 호출하지 않고도 답변할 수 있어야 한다면 `auto`을 사용하세요.

OpenAI Responses의 도구 검색을 사용할 때는 이름으로 도구를 지정하는 데 더 많은 제약이 있습니다. `tool_choice`로는 네임스페이스 이름만 지정하거나 지연 로딩으로만 제공되는 도구를 지정할 수 없으며, `tool_choice="tool_search"`로는 [`ToolSearchTool`][agents.tool.ToolSearchTool]을 지정할 수 없습니다. 이 경우 `auto` 또는 `required`을 사용하는 것이 좋습니다. Responses에만 적용되는 제약은 [호스티드 도구 검색](tools.md#hosted-tool-search)을 참고하세요.

```python
from agents import Agent, ModelSettings
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    model_settings=ModelSettings(tool_choice="get_weather"),
)
```

## 도구 사용 동작 {#tool-use-behavior}

`Agent` 구성의 `tool_use_behavior` 매개변수는 도구 출력을 처리하는 방식을 제어합니다.

- `"run_llm_again"`: 기본값입니다. 도구가 실행되면 LLM이 결과를 처리해 최종 응답을 생성합니다.
- `"stop_on_first_tool"`: LLM의 추가 처리 없이 첫 번째 도구 호출의 출력을 최종 응답으로 사용합니다.

```python
from agents import Agent
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    tool_use_behavior="stop_on_first_tool",
)
```

- `StopAtTools(stop_at_tool_names=[...])`: 지정된 도구 중 하나라도 호출되면 실행을 종료하고 해당 도구의 출력을 최종 응답으로 사용합니다.

```python
from agents import Agent
from agents.agent import StopAtTools
from agents.decorators import tool


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


@tool
def sum_numbers(a: int, b: int) -> int:
    """Adds two numbers."""
    return a + b


agent = Agent(
    name="Stop At Stock Agent",
    instructions="Get weather or sum numbers.",
    tools=[get_weather, sum_numbers],
    tool_use_behavior=StopAtTools(stop_at_tool_names=["get_weather"]),
)
```

- `ToolsToFinalOutputFunction`: 도구 결과를 처리해 최종 출력을 반환하고 실행을 종료할지, LLM으로 처리를 계속할지 결정하는 사용자 지정 함수입니다.

```python
from agents import Agent, FunctionToolResult, RunContextWrapper
from agents.agent import ToolsToFinalOutputResult
from agents.decorators import tool
from typing import List, Any


@tool
def get_weather(city: str) -> str:
    """Returns weather info for the specified city."""
    return f"The weather in {city} is sunny"


def custom_tool_handler(
    context: RunContextWrapper[Any], tool_results: List[FunctionToolResult]
) -> ToolsToFinalOutputResult:
    """Processes tool results to decide final output."""
    for result in tool_results:
        if result.output and "sunny" in result.output:
            return ToolsToFinalOutputResult(
                is_final_output=True, final_output=f"Final weather: {result.output}"
            )
    return ToolsToFinalOutputResult(is_final_output=False, final_output=None)


agent = Agent(
    name="Weather Agent",
    instructions="Retrieve weather details.",
    tools=[get_weather],
    tool_use_behavior=custom_tool_handler,
)
```

!!! note

    무한 루프를 방지하기 위해 프레임워크는 도구 호출 후 `tool_choice`를 "auto"로 자동 재설정합니다. 이 동작은 [`agent.reset_tool_choice`][agents.agent.Agent.reset_tool_choice]를 통해 설정할 수 있습니다. 도구 결과가 LLM에 전달되면 `tool_choice`으로 인해 LLM이 다시 도구 호출을 생성하고, 이 과정이 끝없이 반복되면서 무한 루프가 발생합니다.