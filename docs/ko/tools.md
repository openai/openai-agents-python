---
search:
  exclude: true
---
# 도구

도구를 사용하면 에이전트가 데이터를 가져오거나, 코드를 실행하거나, 외부 API를 호출하거나, 컴퓨터를 사용하는 등의 작업을 수행할 수 있습니다. SDK는 다섯 가지 카테고리를 지원합니다.

-   호스티드 OpenAI 도구: OpenAI 서버에서 모델을 대신해 실행됩니다.
-   로컬/런타임 실행 도구: `ComputerTool` 및 `ApplyPatchTool`은 항상 사용자 환경에서 실행되며, `ShellTool`는 로컬 또는 호스티드 컨테이너에서 실행할 수 있습니다.
-   `FunctionTool` 인스턴스: 모든 Python 함수를 도구로 래핑합니다.
-   Agents as tools: 제어권을 완전히 넘기지 않고도 에이전트를 호출 가능한 도구로 노출합니다.
-   실험적 기능: Codex 도구: 도구 호출에서 작업 공간 범위로 제한된 Codex 작업을 실행합니다.

## 도구 유형 선택 {#choosing-a-tool-type}

이 페이지에서 도구 유형을 살펴본 후, 직접 관리하는 런타임에 맞는 섹션으로 이동하세요.

| 원하는 작업 | 시작할 섹션 |
| --- | --- |
| OpenAI 관리형 도구 사용(웹 검색, 파일 검색, Code Interpreter, 호스티드 MCP, 이미지 생성) | [호스티드 도구](#hosted-tools) |
| 도구 검색을 사용해 많은 도구의 로딩을 런타임까지 지연 | [호스티드 도구 검색](#hosted-tool-search) |
| 생성된 JavaScript에서 여러 도구 호출 조율 | [프로그래밍 방식 도구 호출](#programmatic-tool-calling) |
| 자체 프로세스 또는 환경에서 도구 실행 | [로컬 런타임 도구](#local-runtime-tools) |
| Python 함수를 도구로 래핑 | [함수 도구](#function-tools) |
| 핸드오프 없이 한 에이전트가 다른 에이전트를 호출 | [Agents as tools](#agents-as-tools) |
| 에이전트에서 작업 공간 범위로 제한된 Codex 작업 실행 | [실험적 기능: Codex 도구](#experimental-codex-tool) |

## 호스티드 도구 {#hosted-tools}

[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]을 사용할 때 OpenAI는 다음과 같은 내장 도구를 제공합니다.

-   [`WebSearchTool`][agents.tool.WebSearchTool]을 사용하면 에이전트가 웹을 검색할 수 있습니다.
-   [`FileSearchTool`][agents.tool.FileSearchTool]을 사용하면 OpenAI 벡터 스토어에서 정보를 검색할 수 있습니다.
-   [`CodeInterpreterTool`][agents.tool.CodeInterpreterTool]을 사용하면 LLM이 샌드박스 환경에서 코드를 실행할 수 있습니다.
-   [`HostedMCPTool`][agents.tool.HostedMCPTool]은 원격 MCP 서버의 도구를 모델에 노출합니다.
-   [`ImageGenerationTool`][agents.tool.ImageGenerationTool]은 프롬프트를 바탕으로 이미지를 생성합니다.
-   [`ToolSearchTool`][agents.tool.ToolSearchTool]을 사용하면 모델이 로딩이 지연된 도구, 네임스페이스 또는 호스티드 MCP 서버를 필요할 때 로드할 수 있습니다.
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]을 사용하면 모델이 생성된 JavaScript에서 지원되는 도구의 호출을 조율할 수 있습니다.

고급 호스티드 검색 옵션:

-   `FileSearchTool`는 `vector_store_ids` 및 `max_num_results` 외에 `filters`, `ranking_options`, `include_search_results`도 지원합니다. `max_num_results`은 1부터 50까지의 정수로 설정하세요. `None` 또는 0을 지정하면 공급자의 기본값을 사용합니다.
-   `WebSearchTool`은 `filters`, `user_location`, `search_context_size`, `external_web_access`, `search_content_types`, `image_settings`을 지원합니다.

```python
from agents import Agent, FileSearchTool, Runner, WebSearchTool

agent = Agent(
    name="Assistant",
    tools=[
        WebSearchTool(
            search_content_types=["image", "text"],
            image_settings={"max_results": 3, "caption": True},
        ),
        FileSearchTool(
            max_num_results=3,
            vector_store_ids=["VECTOR_STORE_ID"],
        ),
    ],
)


async def main():
    result = await Runner.run(
        agent, "Find recent images and supporting text about the Golden Gate Bridge at sunset."
    )
    print(result.final_output)
```

웹 검색에서 이미지를 반환해야 하는 경우 `search_content_types`에 `"image"`을 포함하도록 설정하고, 모델에 참고용 텍스트 결과가 필요한 경우 `"text"`도 포함하세요. `image_settings.max_results`은 양수 개의 이미지 결과를 요청하고, `image_settings.caption`은 가능한 경우 짧은 설명을 요청합니다. `"image"`가 있으면 SDK는 자동으로 `web_search_call.results`을 요청합니다. 가공되지 않은 결과는 어시스턴트 메시지와 별도로 [`RunResult.raw_responses`](results.md#raw-responses)의 `web_search_call` 항목에 저장되며, `image_url`, `source_website_url`, `thumbnail_url`, `caption`가 포함될 수 있습니다. OpenAI의 [이미지 검색 결과 가이드](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)를 참조하세요.

### 호스티드 도구 검색 {#hosted-tool-search}

도구 검색을 사용하면 OpenAI Responses 모델이 많은 도구의 로딩을 런타임까지 미뤄 현재 턴에 필요한 도구만 로드할 수 있습니다. 함수 도구, 네임스페이스 그룹, 호스티드 MCP 서버가 많고 모든 도구를 처음부터 노출하지 않으면서 도구 스키마에 쓰이는 토큰을 줄이고 싶을 때 유용합니다.

에이전트를 빌드할 때 후보 도구를 이미 알고 있다면 호스티드 도구 검색부터 사용하세요. 애플리케이션이 로드할 항목을 동적으로 결정해야 하는 경우 Responses API는 클라이언트에서 실행하는 도구 검색도 지원하지만, 표준 `Runner`은 이 모드를 자동으로 실행하지 않습니다.

```python
from typing import Annotated

from agents import Agent, Runner, ToolSearchTool, tool_namespace
from agents.decorators import tool


@tool(defer_loading=True)
def get_customer_profile(
    customer_id: Annotated[str, "The customer ID to look up."],
) -> str:
    """Fetch a CRM customer profile."""
    return f"profile for {customer_id}"


@tool(defer_loading=True)
def list_open_orders(
    customer_id: Annotated[str, "The customer ID to look up."],
) -> str:
    """List open orders for a customer."""
    return f"open orders for {customer_id}"


crm_tools = tool_namespace(
    name="crm",
    description="CRM tools for customer lookups.",
    tools=[get_customer_profile, list_open_orders],
)


agent = Agent(
    name="Operations assistant",
    model="gpt-6.2-sol",
    instructions="Load the crm namespace before using CRM tools.",
    tools=[*crm_tools, ToolSearchTool()],
)

result = await Runner.run(agent, "Look up customer_42 and list their open orders.")
print(result.final_output)
```

알아둘 사항:

-   호스티드 도구 검색은 OpenAI Responses 모델에서만 사용할 수 있습니다.
-   에이전트에 지연 로딩 대상을 구성할 때는 `ToolSearchTool()`을 정확히 하나 추가하세요.
-   검색 가능한 대상에는 `@function_tool(defer_loading=True)`, `tool_namespace(name=..., description=..., tools=[...])`, `HostedMCPTool(tool_config={..., "defer_loading": True})`가 포함됩니다.
-   지연 로딩 함수 도구는 `ToolSearchTool()`와 함께 사용해야 합니다. 네임스페이스만 사용하는 구성에서는 `ToolSearchTool()`을 사용해 모델이 필요할 때 적절한 그룹을 로드하도록 할 수도 있습니다.
-   `tool_namespace()`은 `FunctionTool` 인스턴스를 하나의 네임스페이스 이름과 설명 아래에 그룹화합니다. 일반적으로 `crm`, `billing`, `shipping`처럼 관련 도구가 많을 때 가장 적합합니다.
-   OpenAI의 공식 권장 사항은 [가능한 경우 네임스페이스 사용](https://developers.openai.com/api/docs/guides/tools-tool-search#use-namespaces-where-possible)입니다.
-   가능하면 지연 로딩 함수를 여러 개 개별적으로 구성하는 대신 네임스페이스나 호스티드 MCP 서버를 사용하세요. 일반적으로 모델이 상위 수준에서 도구를 더 쉽게 검색할 수 있고 토큰도 더 많이 절약됩니다.
-   하나의 네임스페이스에 즉시 호출 가능한 도구와 지연 로딩 도구를 함께 둘 수 있습니다. `defer_loading=True`가 없는 도구는 즉시 호출할 수 있으며, 같은 네임스페이스의 지연 로딩 도구는 도구 검색을 통해 로드됩니다.
-   각 네임스페이스는 비교적 작게 유지하고, 가능하면 함수를 10개 미만으로 구성하세요.
-   이름을 지정하는 `tool_choice`은 네임스페이스 이름 자체나 지연 로딩 전용 도구를 대상으로 지정할 수 없습니다. `auto`, `required` 또는 실제로 호출 가능한 최상위 도구 이름을 사용하세요.
-   `ToolSearchTool(execution="client")`은 Responses를 직접 오케스트레이션할 때 사용합니다. 모델이 클라이언트에서 실행하는 `tool_search_call`을 출력하면 표준 `Runner`은 이를 대신 실행하지 않고 예외를 발생시킵니다.
-   도구 검색 활동은 [`RunResult.new_items`](results.md#new-items) 및 [`RunItemStreamEvent`](streaming.md#run-item-event-names)에 전용 항목 및 이벤트 유형으로 표시됩니다.
-   네임스페이스를 통한 로딩과 최상위 지연 로딩 도구를 모두 다루는 실행 가능한 전체 코드 예제는 `examples/tools/tool_search.py`을 참조하세요.
-   공식 플랫폼 가이드: [도구 검색](https://developers.openai.com/api/docs/guides/tools-tool-search)

### 프로그래밍 방식 도구 호출 {#programmatic-tool-calling}

프로그래밍 방식 도구 호출을 사용하면 이를 지원하는 OpenAI Responses 모델이 JavaScript를 생성해 지원되는 도구를 호출하고, 출력을 결합해 하나의 결과를 모델에 반환할 수 있습니다. 범위가 정해진 워크플로에서 도구를 호출할 때마다 모델을 다시 거치지 않고 반복, 분기, 병렬 호출 또는 중간 계산을 수행해야 할 때 유용합니다.

생성된 프로그램은 매번 새로 만들어지는 호스티드 V8 환경에서 실행됩니다. Node.js API, 파일 시스템, 네트워크에 액세스할 수 없으며, 프로세스도 유지되지 않습니다. 프로그램은 명시적으로 허용한 도구와만 상호작용할 수 있습니다.

```python
from pydantic import BaseModel

from agents import (
    Agent,
    ModelSettings,
    ProgrammaticToolCallingTool,
    Runner,
)
from agents.decorators import tool


class InventoryOutput(BaseModel):
    sku: str
    available_units: int


@tool(allowed_callers=["programmatic"])
def get_inventory(sku: str) -> InventoryOutput:
    return InventoryOutput(sku=sku, available_units=42)


agent = Agent(
    name="Inventory planner",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(tool_choice="programmatic_tool_calling"),
    tools=[get_inventory, ProgrammaticToolCallingTool()],
)

result = Runner.run_sync(agent, "Check inventory for desk-lamp and summarize it.")
print(result.final_output)
```

알아둘 사항:

-   프로그래밍 방식 도구 호출은 이를 지원하는 OpenAI Responses 모델에서만 사용할 수 있습니다. Chat Completions 모델과 Responses 이외의 백엔드는 `ProgrammaticToolCallingTool()` 및 `tool_choice="programmatic_tool_calling"`을 거부합니다.
-   에이전트에 `ProgrammaticToolCallingTool()`를 최대 하나만 추가하세요. 에이전트에는 프로그래밍 방식으로 호출할 수 있는 도구가 하나 이상 있거나, 네임스페이스, 지연 로딩 함수 또는 지연 로딩 호스티드 MCP 서버가 뒷받침하는 `ToolSearchTool()`가 있어야 합니다. 검색 가능한 대상 없이 `ToolSearchTool()`만 지정하면 거부됩니다.
-   `allowed_callers`은 도구를 호출할 수 있는 방식을 제어합니다. 생략하면 모델이 직접 호출하는 방식만 허용됩니다. 프로그램에서만 호출하도록 하려면 `["programmatic"]`을, 두 방식 모두 허용하려면 `["direct", "programmatic"]`를 사용하세요.
-   이 기능에 옵트인할 수 있는 SDK 도구 유형은 `FunctionTool`, `CustomTool`, `ShellTool`, `ApplyPatchTool`, `HostedMCPTool`, `CodeInterpreterTool`입니다. 함수, 커스텀, 셸, 패치 적용 도구는 `allowed_callers`을 직접 노출합니다. 호스티드 MCP 및 Code Interpreter의 경우 `tool_config` 안에 `allowed_callers`을 설정하세요.
-   `@function_tool(allowed_callers=[...])`의 경우 Pydantic 모델, TypedDict 또는 데이터 클래스와 같은 구조화된 반환 타입 어노테이션이 자동으로 엄격한 객체 출력 스키마가 됩니다. 반환값은 프로그램에 전달되기 전에 해당 스키마에 따라 검증됩니다. 함수에 사용할 수 있는 어노테이션이 없으면 `output_type=...`을 사용하세요. 엄격한 객체 스키마가 이미 있다면 더 낮은 수준에서 직접 지정할 수 있는 `output_json_schema={...}`을 사용하세요. `output_type`와 `output_json_schema`은 동시에 사용할 수 없습니다. 반환 타입 어노테이션이 `str`, `Any` 또는 `None`이면 출력 스키마를 생성하지 않습니다. 출력 스키마가 있는 프로그램 소유 호출에서는 기본 오류 포매터의 자유 형식 텍스트가 스키마를 충족하지 않으므로 이 포매터가 비활성화됩니다. 따라서 스키마에 맞는 JSON을 반환하는 커스텀 `failure_error_function`을 제공하지 않으면 핸들러 예외가 전파됩니다.
-   프로그램이 소유한 SDK 도구에도 일반적인 러너 수명 주기가 적용됩니다. 도구 입력 및 출력 가드레일, 훅, 타임아웃, 동시 실행 제한, 승인, 세션 및 `RunState`의 일시 중지 및 재개 동작은 그대로 적용되며, SDK는 각 하위 호출을 수행한 프로그램과의 관계를 보존합니다.
-   `ProgrammaticToolCallingTool()`가 있으면 프로그램이 실행되기 전이라도 모델 요청 재시도에 더 엄격한 재실행 안전 기준이 적용됩니다. SDK는 이러한 요청에 대해 공급자 관리형 재시도와 WebSocket의 첫 이벤트 수신 전 재시도를 비활성화합니다. 러너 재시도 정책은 공급자가 요청을 다시 실행해도 안전하다고 명시한 경우에만 재시도합니다. `retry_policies.network_error()`만으로는 이 기준을 재정의할 수 없습니다.
-   승인이 중요하거나 영향이 큰 도구는 일반적으로 직접 호출로 유지하는 편이 좋습니다. 그러면 개별 작업이 더 큰 프로그램의 일부가 되기 전에 사람이 검토할 수 있습니다. 프로그램이 소유한 호출이 승인을 기다리며 일시 중지되면 `RunState`을 통해 인터럽션(중단 처리)을 해결하고 평소와 같이 원래 실행을 재개하세요.
-   프로그래밍 방식 도구 호출은 [호스티드 도구 검색](#hosted-tool-search)과 함께 사용할 수 있습니다. 생성된 프로그램이 지연 로딩 도구를 호출하려면 먼저 모델이 해당 도구를 로드해야 합니다.
-   `program` 항목과 프로그램이 소유한 일반 하위 도구 호출은 [`ToolCallItem`][agents.items.ToolCallItem] 항목으로 표시됩니다. 이에 대응하는 `program_output`는 [`ToolCallOutputItem`][agents.items.ToolCallOutputItem]으로 표시됩니다. 호스티드 MCP의 승인 요청과 도구 카탈로그에는 대신 전용 MCP 항목과 스트림 이벤트가 사용됩니다. 확인 방법은 [결과](results.md#new-items) 및 [스트리밍](streaming.md#run-item-event-names)을 참조하세요.
-   동시 실행을 활용한 재고 계획 전체 코드 예제는 `examples/tools/programmatic_tool_calling.py`을 참조하세요.
-   공식 플랫폼 가이드: [프로그래밍 방식 도구 호출](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)

### 호스티드 컨테이너 셸과 스킬 {#hosted-container-shell-skills}

`ShellTool`은 OpenAI 호스티드 컨테이너에서의 실행도 지원합니다. 모델이 로컬 런타임 대신 관리형 컨테이너에서 셸 명령을 실행하도록 하려면 이 모드를 사용하세요.

```python
from agents import Agent, Runner, ShellTool, ShellToolSkillReference

csv_skill: ShellToolSkillReference = {
    "type": "skill_reference",
    "skill_id": "skill_698bbe879adc81918725cbc69dcae7960bc5613dadaed377",
    "version": "1",
}

agent = Agent(
    name="Container shell agent",
    model="gpt-6.2-sol",
    instructions="Use the mounted skill when helpful.",
    tools=[
        ShellTool(
            environment={
                "type": "container_auto",
                "network_policy": {"type": "disabled"},
                "skills": [csv_skill],
            }
        )
    ],
)

result = await Runner.run(
    agent,
    "Use the configured skill to analyze CSV files in /mnt/data and summarize totals by region.",
)
print(result.final_output)
```

이후 실행에서 기존 컨테이너를 재사용하려면 `environment={"type": "container_reference", "container_id": "cntr_..."}`을 설정하세요.

알아둘 사항:

-   호스티드 셸은 Responses API의 셸 도구를 통해 사용할 수 있습니다.
-   `container_auto`는 요청에 사용할 컨테이너를 프로비저닝하고, `container_reference`은 기존 컨테이너를 재사용합니다.
-   `container_auto`에는 `file_ids`와 `memory_limit`도 포함할 수 있습니다.
-   `environment.skills`는 스킬 참조와 인라인 스킬 번들을 허용합니다.
-   호스티드 환경에서는 `ShellTool`에 `executor`, `needs_approval`, `on_approval`을 설정하지 마세요.
-   `network_policy`는 `disabled` 및 `allowlist` 모드를 지원합니다.
-   허용 목록 모드에서는 `network_policy.domain_secrets`를 통해 특정 도메인으로 범위가 제한된 시크릿을 이름으로 주입할 수 있습니다.
-   전체 코드 예제는 `examples/tools/container_shell_skill_reference.py` 및 `examples/tools/container_shell_inline_skill.py`를 참조하세요.
-   OpenAI 플랫폼 가이드: [셸](https://platform.openai.com/docs/guides/tools-shell) 및 [스킬](https://platform.openai.com/docs/guides/tools-skills)

## 로컬 런타임 도구 {#local-runtime-tools}

로컬 런타임 도구는 모델 응답 자체의 외부에서 실행됩니다. 언제 호출할지는 여전히 모델이 결정하지만, 실제 작업은 애플리케이션이나 구성된 실행 환경에서 수행합니다.

`ComputerTool`와 `ApplyPatchTool`에는 항상 직접 제공하는 로컬 구현이 필요합니다. `ShellTool`은 두 모드를 모두 지원합니다. 관리형 실행을 원하면 위의 호스티드 컨테이너 구성을 사용하고, 자체 프로세스에서 명령을 실행하려면 아래의 로컬 런타임 구성을 사용하세요.

로컬 런타임 도구에는 직접 구현을 제공해야 합니다.

-   [`ComputerTool`][agents.tool.ComputerTool]: GUI 또는 브라우저 자동화를 활성화하려면 [`Computer`][agents.computer.Computer] 또는 [`AsyncComputer`][agents.computer.AsyncComputer] 인터페이스를 구현하세요.
-   [`ShellTool`][agents.tool.ShellTool]: 로컬 실행과 호스티드 컨테이너 실행을 모두 지원하는 최신 셸 도구
-   [`LocalShellTool`][agents.tool.LocalShellTool]: 레거시 로컬 셸 연동
-   [`ApplyPatchTool`][agents.tool.ApplyPatchTool]: 변경 사항(diff)을 로컬에서 적용하려면 [`ApplyPatchEditor`][agents.editor.ApplyPatchEditor]를 구현하세요. `ApplyPatchOperation.call_id`를 사용할 수 있다면 에디터 작업을 해당 작업을 포함하는 도구 호출과 연결하는 데 사용하세요.
-   로컬 셸 스킬은 `ShellTool(environment={"type": "local", "skills": [...]})`에서 사용할 수 있습니다.

셸 작업에 유한한 타임아웃을 설정하려면 밀리초 단위의 양의 정수를 사용합니다. 0은 실행기 구현마다 의미가 달라질 수 있으므로, SDK는 로컬 `ShellTool` 실행기를 호출하기 전에 `0`과 `None`을 모두 명시적인 타임아웃이 없는 것으로 처리합니다. 그 밖의 유효하지 않은 값은 실행기를 호출하기 전에 거부합니다. 이 규칙은 타임아웃 필드에만 적용됩니다. `max_output_length=0`은 캡처된 출력을 비워 달라는 요청으로 계속 지원됩니다.

### 로컬 셸 및 파일 편집 승인 {#approval-for-local-shell-and-file-edits}

로컬 `ShellTool`과 `ApplyPatchTool`의 기본값은 `needs_approval=False`입니다. 이 설정에서는 SDK가 승인을 요청하지 않고 실행기나 에디터를 호출할 수 있습니다. 명령이 실행되는 위치나 파일이 변경되는 위치는 직접 구현한 코드가 결정하며, 필요한 리소스 권한과 격리도 이 코드에서 적용해야 합니다. SDK 승인은 샌드박스를 제공하지 않습니다.

검토가 필요한 명령이나 파일 편집의 경우 도구에 `needs_approval=True`를 설정하거나, 승인이 필요한 호출에 `True`를 반환하는 호출 가능 정책을 제공하세요. `on_approval` 콜백이 없으면 실행기나 에디터를 호출하기 전에 실행이 일시 중지되고, 대기 중인 요청이 `result.interruptions`에 반환됩니다. `RunState`을 통해 해당 요청을 승인하거나 거부한 다음, [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)에 따라 실행을 재개하세요.

애플리케이션 코드에서 즉시 결정하려면 `needs_approval`와 `on_approval`을 모두 설정하세요. SDK는 호출에 승인이 필요하고 기존 승인 결정이 없을 때만 `on_approval`을 호출합니다. 콜백만 설정해도 승인이 활성화되는 것은 아닙니다. CLI 프롬프트는 `examples/tools/shell.py`를, 인터럽션을 직접 처리하는 방법은 `examples/tools/shell_human_in_the_loop.py`을 참조하세요. `examples/tools/apply_patch.py` 코드 예제는 대신 파일을 변경하기 전에 에디터 구현 내에서 확인을 요청합니다.

로컬 `ShellTool` 및 `ApplyPatchTool`에 대해 저장된 결정은 다른 에이전트의 유형과 이름이 같은 도구로 핸드오프할 때나, 동일한 `RunContextWrapper`을 재사용하는 별도의 실행에도 적용될 수 있습니다. 실행기나 에디터의 권한이 서로 다르면 호출마다 결정하고, 실행 권한이 다른 새 실행을 시작할 때는 새 래퍼를 사용하세요. 재개 시 호출별 승인 결정이나 컨텍스트 재정의로도 저장된 승인이 지워지지 않는 이유 등 자세한 내용은 [승인 범위 관련 경고](human_in_the_loop.md#how-the-approval-flow-works)를 참조하세요.

애플리케이션에서 의도적으로 자동 실행을 허용하는 경우에는 `needs_approval=False`을 유지하세요. 예를 들어 샌드박스 정책을 적용하는 실행기를 사용하는 경우가 이에 해당합니다. 호스티드 셸 환경에서는 SDK의 로컬 `needs_approval` 또는 `on_approval` 설정을 지원하지 않습니다.

### `apply_diff`을 사용한 파일 편집 미리보기 {#preview-file-edits-with-apply_diff}

`ApplyPatchEditor`가 [`apply_diff`][agents.apply_diff.apply_diff]를 사용한다면 변경 사항을 저장하기 전에 반환된 텍스트를 원본 파일과 비교하세요. `apply_diff`는 `@@` 헤더를 사용해 텍스트를 검색합니다. 동일한 헤더가 파일의 여러 줄과 일치하면 패치가 성공하더라도 다른 함수가 변경될 수 있습니다.

패치의 한 변경 블록에 연속된 줄을 충분히 포함해 원본 파일에서 한 곳과만 일치하도록 하세요. 예를 들어 `return 5`이 여러 함수에 포함되어 있다면, 변경하려는 함수의 선언과 그 사이에 있는 줄을 `@@` 아래에 변경하지 않는 텍스트로 포함하세요. 변경하지 않는 각 줄의 맨 앞에 공백 하나를 붙이고, 들여쓰기를 포함해 원본 텍스트를 그대로 복사하세요.

```diff
@@
 def read_timeout():
-    return 5
+    return 10
```

### ComputerTool과 Responses 컴퓨터 도구 {#computertool-and-the-responses-computer-tool}

`ComputerTool`은 여전히 로컬 하네스입니다. 사용자가 [`Computer`][agents.computer.Computer] 또는 [`AsyncComputer`][agents.computer.AsyncComputer] 구현을 제공하면 SDK가 해당 하네스를 OpenAI Responses API의 컴퓨터 도구 인터페이스에 매핑합니다.

[`Agent`][agents.agent.Agent]에 `model`를 설정하지 않으면 SDK의 일반적인 모델 선택 우선순위가 적용됩니다. 현재 SDK의 내장 기본 모델인 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna)은 컴퓨터 사용을 지원합니다. `OPENAI_DEFAULT_MODEL` 또는 `RunConfig.model`로 이 기본값을 재정의하는 경우 컴퓨터 사용을 지원하는 모델을 선택하세요. 컴퓨터 사용 작업에 다른 기능 및 비용 특성을 갖춘 모델을 선택하려면 에이전트에 `model`을 설정하세요. 아래 코드 예제에서는 [`gpt-6.2-sol`](https://developers.openai.com/api/docs/models/gpt-6.2-sol)을 사용합니다. 대신 [GPT-5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) 또는 [GPT-5.6 Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna)처럼 컴퓨터 사용을 지원하는 다른 모델을 선택할 수도 있습니다.

`gpt-6.2-sol`처럼 정식 출시된 내장 컴퓨터 도구를 지원하는 모델을 명시적으로 요청하면 SDK는 `{"type": "computer"}` 페이로드를 전송합니다. 이전 `computer-use-preview` 모델을 요청하는 경우 SDK는 계속해서 프리뷰 페이로드인 `{"type": "computer_use_preview", "environment": ..., "display_width": ..., "display_height": ...}`을 전송합니다. 이는 플랫폼의 [`computer-use-preview`에서의 마이그레이션](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#migration-from-computer-use-preview)을 따릅니다.

-   모델: `computer-use-preview` -> `gpt-6.2-sol`
-   도구 선택자: `computer_use_preview` -> `computer`
-   컴퓨터 호출 형식: `computer_call`당 단일 `action` -> `computer_call`의 일괄 `actions[]`
-   잘림 처리: 프리뷰 경로에서는 `ModelSettings(truncation="auto")`이 필요하지만 정식 출시 경로에서는 필요하지 않음

SDK는 Responses 요청에 지정된 모델에 따라 컴퓨터 도구 페이로드를 선택합니다.

[`ComputerTool`][agents.tool.ComputerTool]이 있으면 `tool_choice="computer"`, `"computer_use"`, `"computer_use_preview"`를 모두 허용하고, 실제 요청에 사용되는 모델에 맞는 내장 선택자로 정규화합니다. `ComputerTool`이 없으면 이러한 문자열은 일반 함수 이름으로 처리됩니다.

이 구분은 `ComputerTool`이 [`ComputerProvider`][agents.tool.ComputerProvider] 팩토리를 사용하는 경우 중요합니다. 정식 출시된 `computer` 페이로드는 직렬화 시 `environment`이나 화면 크기가 필요하지 않으므로, 팩토리가 `Computer` 또는 `AsyncComputer` 인스턴스를 생성하기 전에 직렬화할 수 있습니다. 프리뷰와 호환되는 직렬화에서는 SDK가 `environment`, `display_width`, `display_height`을 전송할 수 있도록 이미 생성된 `Computer` 또는 `AsyncComputer` 인스턴스가 여전히 필요합니다.

런타임에는 두 경로 모두 동일한 로컬 하네스를 사용합니다. 프리뷰 응답은 단일 `action`를 포함한 `computer_call` 항목을 출력합니다. 정식 출시 버전의 응답은 여러 `actions[]`을 일괄 출력할 수 있으며, SDK는 이를 순서대로 실행한 후 `computer_call_output` 스크린샷 항목을 생성합니다. 실행 가능한 Playwright 기반 하네스는 `examples/tools/computer_use.py`를 참조하세요.

```python
from agents import Agent, ApplyPatchTool, ComputerTool, ShellTool
from agents.computer import AsyncComputer
from agents.editor import ApplyPatchResult, ApplyPatchOperation, ApplyPatchEditor


class NoopComputer(AsyncComputer):
    environment = "browser"
    dimensions = (1024, 768)

    async def screenshot(self):
        return ""

    async def click(self, x, y, button): ...
    async def double_click(self, x, y): ...
    async def scroll(self, x, y, scroll_x, scroll_y): ...
    async def type(self, text): ...
    async def wait(self): ...
    async def move(self, x, y): ...
    async def keypress(self, keys): ...
    async def drag(self, path): ...


class NoopEditor(ApplyPatchEditor):
    async def create_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")

    async def update_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")

    async def delete_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")


async def run_shell(request):
    return "shell output"


agent = Agent(
    name="Local tools agent",
    tools=[
        ShellTool(executor=run_shell),
        ApplyPatchTool(editor=NoopEditor()),
        ComputerTool(computer=NoopComputer()),
    ],
    # Optional: omit this argument to use the configured or built-in default model.
    model="gpt-6.2-sol",
)
```

#### 검토 대기 중인 컴퓨터 안전 검사 {#pending-computer-safety-checks}

Responses API는 애플리케이션에서 검토해야 할 우려 사항을 표시하기 위해 `computer_call`에 `pending_safety_checks`을 포함할 수 있습니다. 각 검사에는 `id`가 있으며, 우려 사항의 유형과 세부 정보를 설명하는 선택적 필드인 `code` 및 `message`이 포함될 수 있습니다. 이러한 검사는 API에서 제공하며, Agents SDK는 이를 콜백에 전달합니다. `pending_safety_checks` 및 `acknowledged_safety_checks`에 대해서는 [Responses API 레퍼런스](https://developers.openai.com/api/reference/resources/responses/methods/create)를, 애플리케이션 수준에서 취할 예방 조치에 대해서는 [컴퓨터 사용 안전 가이드](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)를 참조하세요.

검사에서 표시된 컴퓨터 호출을 진행할지 결정하려면 [`ComputerTool.on_safety_check`][agents.tool.ComputerTool.on_safety_check]을 구성하세요. SDK는 호출에 검토 대기 중인 검사가 포함된 경우에만, 호출의 작업을 실행하기 전에 이 콜백을 호출합니다.

콜백은 한 번에 하나의 [`ComputerToolSafetyCheckData`][agents.tool.ComputerToolSafetyCheckData]을 받습니다. 해당 검사를 확인하고 진행을 허용하려면 `True`를 반환하세요. 호출의 작업이나 스크린샷 캡처가 실행되기 전에 [`UserError`][agents.exceptions.UserError]를 발생시키려면 `False`을 반환하세요. 콜백을 구성하면 SDK는 보고된 모든 검사를 확인하고 진행을 허용해야 호출을 실행합니다. 콜백은 동기 또는 비동기일 수 있습니다.

`on_safety_check`를 생략하면 SDK는 검사를 확인하지 않은 상태로 실행을 계속합니다. SDK는 사람에게 자동으로 확인을 요청하지 않습니다. 검사에서 표시된 호출을 애플리케이션에서 검토해야 한다면 콜백을 명시적으로 구성하세요. 예를 들어, 다음과 같은 보수적인 정책은 검사에서 표시된 모든 호출을 거부합니다.

```python
from agents import AsyncComputer, Computer, ComputerTool
from agents.tool import ComputerToolSafetyCheckData


def reject_flagged_call(data: ComputerToolSafetyCheckData) -> bool:
    return False


def computer_tool_with_safety_checks(computer: Computer | AsyncComputer) -> ComputerTool:
    return ComputerTool(computer=computer, on_safety_check=reject_flagged_call)
```

검토를 거친 호출을 허용하려면 `reject_flagged_call`을 콜백으로 대체하세요. 이 콜백은 애플리케이션의 검토 담당자에게 `data.safety_check`과 제안된 `data.tool_call`을 보여 주고, 결정을 기다린 후 그 결정을 반환해야 합니다. 알 수 없는 검사 코드 역시 검토가 필요한 것으로 처리하세요.

검토 대기 중인 검사가 없는 컴퓨터 호출은 이 콜백을 호출하지 않습니다. 모든 컴퓨터 작업에 적용해야 하는 정책은 컴퓨터 하네스에서 적용하세요. 사람의 결정을 받으려면 콜백에서 직접 그 상호작용을 마련하고 결정을 반환해야 합니다. SDK는 `RunResult.interruptions`를 채우거나 [휴먼인더루프 (HITL)](human_in_the_loop.md)에 설명된 일시 중지 및 재개 흐름을 사용하지 않습니다.

## 함수 도구 {#function-tools}

모든 Python 함수를 도구로 사용할 수 있습니다. Agents SDK는 도구를 자동으로 구성합니다.

-   도구 이름은 Python 함수 이름을 사용합니다. 이름을 직접 제공할 수도 있습니다.
-   도구 설명은 함수의 독스트링에서 가져옵니다. 설명을 직접 제공할 수도 있습니다.
-   함수 인수를 바탕으로 도구 입력 스키마를 자동으로 생성합니다.
-   비활성화하지 않는 한 각 입력의 설명은 독스트링에서 가져옵니다.

`@tool`으로 만든 도구는 읽기 전용 `__wrapped__` 속성을 통해 원래의 Python 호출 가능 객체를 노출합니다. 검사와 테스트에 유용하지만, 이를 직접 호출하면 스키마 검증, 컨텍스트 주입, 가드레일, 타임아웃, 오류 처리, 트레이싱을 포함한 도구 런타임 파이프라인을 건너뜁니다. 수동으로 구성한 `FunctionTool` 인스턴스는 `__wrapped__`을 노출하지 않습니다.

SDK는 Python의 `inspect` 모듈로 함수 시그니처를 추출하고, [`griffe`](https://mkdocstrings.github.io/griffe/)로 독스트링을 파싱하며, `pydantic`으로 스키마를 생성합니다.

OpenAI Responses 모델을 사용할 때 `@function_tool(defer_loading=True)`은 `ToolSearchTool()`이 함수 도구를 로드할 때까지 해당 도구를 숨깁니다. [`tool_namespace()`][agents.tool.tool_namespace]를 사용해 관련 함수 도구를 그룹화할 수도 있습니다. 전체 설정 방법과 제약 사항은 [호스티드 도구 검색](#hosted-tool-search)을 참조하세요.

```python
import json

from typing_extensions import TypedDict, Any

from agents import Agent, FunctionTool, RunContextWrapper
from agents.decorators import tool


class Location(TypedDict):
    lat: float
    long: float


@tool  # (1)!
async def fetch_weather(location: Location) -> str:
    # (2)!
    """Fetch the weather for a given location.

    Args:
        location: The location to fetch the weather for.
    """
    # In real life, we'd fetch the weather from a weather API
    return "sunny"


@tool(name_override="fetch_data")  # (3)!
def read_file(ctx: RunContextWrapper[Any], path: str, directory: str | None = None) -> str:
    """Read the contents of a file.

    Args:
        path: The path to the file to read.
        directory: The directory to read the file from.
    """
    # In real life, we'd read the file from the file system
    return "<file contents>"


agent = Agent(
    name="Assistant",
    tools=[fetch_weather, read_file],  # (4)!
)

for tool in agent.tools:
    if isinstance(tool, FunctionTool):
        print(tool.name)
        print(tool.description)
        print(json.dumps(tool.params_json_schema, indent=2))
        print()
```

1.  함수 인수에는 모든 Python 타입을 사용할 수 있으며, 함수는 동기 또는 비동기일 수 있습니다.
2.  독스트링이 있으면 도구와 각 인수의 설명을 가져오는 데 사용합니다.
3.  함수는 선택적으로 실행 컨텍스트를 첫 번째 인수로 받을 수 있습니다. 도구 이름, 설명, 사용할 독스트링 스타일 등의 설정을 직접 재정의할 수도 있습니다.
4.  데코레이터가 적용된 함수를 도구 목록에 전달할 수 있습니다.

??? note "출력을 보려면 펼치기"

    ```
    fetch_weather
    Fetch the weather for a given location.
    {
    "$defs": {
      "Location": {
        "properties": {
          "lat": {
            "title": "Lat",
            "type": "number"
          },
          "long": {
            "title": "Long",
            "type": "number"
          }
        },
        "required": [
          "lat",
          "long"
        ],
        "title": "Location",
        "type": "object"
      }
    },
    "properties": {
      "location": {
        "$ref": "#/$defs/Location",
        "description": "The location to fetch the weather for."
      }
    },
    "required": [
      "location"
    ],
    "title": "fetch_weather_args",
    "type": "object"
    }

    fetch_data
    Read the contents of a file.
    {
    "properties": {
      "path": {
        "description": "The path to the file to read.",
        "title": "Path",
        "type": "string"
      },
      "directory": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "default": null,
        "description": "The directory to read the file from.",
        "title": "Directory"
      }
    },
    "required": [
      "path"
    ],
    "title": "fetch_data_args",
    "type": "object"
    }
    ```

### 비동기 함수 도구에 데코레이터 적용 {#decorating-an-async-function-tool}

모델이 도구 결과로 `<coroutine object ...>`과 같은 텍스트를 받으면 데코레이터를 확인하세요. `functools.wraps`은 SDK가 입력 스키마에 사용하는 시그니처를 보존합니다. 일반 동기 래퍼가 코루틴을 반환하면 SDK는 이를 대기하지 않습니다. 이 경우 도구 본문은 실행되지 않고 모델은 코루틴의 문자열 표현을 받을 수 있습니다.

`@tool`(또는 `@function_tool`)를 가장 바깥쪽에 두세요. `async def`로 래퍼를 정의하고 도구 함수가 완료될 때까지 대기하세요. 이 데코레이터는 호출자가 비어 있거나 공백만 있는 도시 이름을 전달하지 않았는지 확인합니다.

```python
import functools

from agents.decorators import tool


def require_city(func):
    @functools.wraps(func)
    async def wrapper(city: str):
        if not city.strip():
            raise ValueError("A city is required.")
        return await func(city)

    return wrapper


@tool
@require_city
async def weather_for_city(city: str) -> str:
    return f"sunny in {city}"
```

`city="Tokyo"`의 경우 모델은 `sunny in Tokyo`을 받습니다. 래퍼가 트랜잭션을 시작한다면 도구가 실행되는 동안 트랜잭션을 열어 둘 수 있도록 트랜잭션 안에서 함수가 완료될 때까지 대기하세요.

비동기 래퍼는 이벤트 루프에서 실행됩니다. 블로킹 작업을 워커 스레드에서 안전하게 실행할 수 있다면 `asyncio.to_thread`을 사용해 이벤트 루프 밖에서 실행하세요.

### 백그라운드 예약 저장 {#save-a-booking-in-the-background}

[에이전트 루프](running_agents.md#the-agent-loop)는 비동기 함수 도구가 완료될 때까지 대기합니다. 데이터베이스 쓰기가 끝나기 전에 회의 예약을 확정하려면 쓰기 작업을 워커로 옮기세요. 도구는 캘린더에서 예약을 확인할 때까지 기다린 다음, 데이터를 영속적으로 보관하는 큐에 저장 작업을 제출합니다.

[백그라운드 예약 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/background_booking.py)에서는 큐가 작업을 수락하지만, 도구는 응답을 기다리다가 타임아웃됩니다. 도구는 이 경우에도 확정된 예약을 알립니다. 애플리케이션은 원래 이벤트를 대기 상태로 유지하고 저장 작업만 재시도합니다. 워커는 캘린더 ID와 이벤트 ID를 데이터베이스의 고유 키로 사용합니다. 두 번 전달된 작업은 모두 동일한 행을 업데이트합니다.

데이터베이스의 고유 키로는 두 번째 캘린더 이벤트가 생성되는 것을 방지할 수 없습니다. 캘린더를 호출하기 전에 요청 ID 하나와 승인된 예약 세부 정보를 저장하세요. 같은 예약을 재시도할 때는 해당 ID를 재사용하세요. 캘린더가 요청당 최대 하나의 이벤트만 생성된다고 보장할 수 없다면 [재시도하기 전에 기존 처리 결과를 확인하고 상태를 조정하세요](human_in_the_loop.md#recovering-after-a-crash).

### 함수 도구의 이미지 또는 파일 반환 {#returning-images-or-files-from-function-tools}

텍스트 출력뿐 아니라 하나 이상의 이미지나 파일을 함수 도구의 출력으로 반환할 수 있습니다. 이를 위해 다음 유형을 반환할 수 있습니다.

-   이미지: [`ToolOutputImage`][agents.tool.ToolOutputImage](또는 TypedDict 버전인 [`ToolOutputImageDict`][agents.tool.ToolOutputImageDict])
-   파일: [`ToolOutputFileContent`][agents.tool.ToolOutputFileContent](또는 TypedDict 버전인 [`ToolOutputFileContentDict`][agents.tool.ToolOutputFileContentDict])
-   텍스트: 문자열, 문자열로 변환할 수 있는 객체 또는 [`ToolOutputText`][agents.tool.ToolOutputText](또는 TypedDict 버전인 [`ToolOutputTextDict`][agents.tool.ToolOutputTextDict])

### 커스텀 함수 도구 {#custom-function-tools}

경우에 따라 Python 함수를 바로 도구로 사용하지 않고 [`FunctionTool`][agents.tool.FunctionTool]을 직접 생성할 수도 있습니다. 다음을 제공해야 합니다.

-   `name`
-   `description`
-   인수의 JSON 스키마인 `params_json_schema`
-   [`ToolContext`][agents.tool_context.ToolContext]와 JSON 문자열 형식의 인수를 받아 도구 출력(예: 텍스트, 구조화된 도구 출력 객체 또는 출력 목록)을 반환하는 비동기 함수 `on_invoke_tool`

```python
from typing import Any

from pydantic import BaseModel

from agents import RunContextWrapper, FunctionTool


def do_some_work(data: str) -> str:
    return "done"


class FunctionArgs(BaseModel):
    username: str
    age: int


async def run_function(ctx: RunContextWrapper[Any], args: str) -> str:
    parsed = FunctionArgs.model_validate_json(args)
    return do_some_work(data=f"{parsed.username} is {parsed.age} years old")


tool = FunctionTool(
    name="process_user",
    description="Processes extracted user data",
    params_json_schema=FunctionArgs.model_json_schema(),
    on_invoke_tool=run_function,
)
```

### 인수 및 독스트링 자동 파싱 {#automatic-argument-and-docstring-parsing}

앞서 설명한 것처럼 SDK는 함수 시그니처를 자동으로 파싱해 도구 스키마를 추출하고, 독스트링을 파싱해 도구와 개별 인수의 설명을 추출합니다. 다음 사항을 참고하세요.

1. 시그니처는 `inspect` 모듈을 통해 파싱합니다. 타입 어노테이션에서 인수의 타입을 파악하고, 전체 스키마를 나타내는 Pydantic 모델을 동적으로 빌드합니다. Python 기본 타입, Pydantic 모델, TypedDict 등 대부분의 타입을 지원합니다.
2. 독스트링을 파싱하는 데 `griffe`을 사용합니다. 지원하는 독스트링 형식은 `google`, `sphinx`, `numpy`입니다. SDK가 독스트링 형식을 자동으로 감지하려고 시도하지만 항상 성공하는 것은 아니므로, `function_tool` 호출 시 명시적으로 설정할 수 있습니다. `use_docstring_info`을 `False`로 설정해 독스트링 파싱을 비활성화할 수도 있습니다. Google 스타일 독스트링에서는 요약 텍스트 뒤에 빈 줄 없이 `Args:`, `Arguments:`, `Params:`, `Parameters:` 섹션이 바로 이어져도 파서가 이를 인식합니다.

스키마 추출 코드는 [`agents.function_schema`][]에 있습니다.

### Pydantic Field를 사용한 인수 제약 조건 및 설명 지정 {#constraining-and-describing-arguments-with-pydantic-field}

Pydantic의 [`Field`](https://docs.pydantic.dev/latest/concepts/fields/)를 사용해 도구 인수에 제약 조건(예: 숫자의 최솟값과 최댓값, 문자열의 길이 또는 패턴)과 설명을 추가할 수 있습니다. Pydantic과 마찬가지로 기본값 기반(`arg: int = Field(..., ge=1)`) 및 `Annotated`(`arg: Annotated[int, Field(..., ge=1)]`) 형식을 모두 지원합니다. 생성되는 JSON 스키마와 검증에 이러한 제약 조건이 반영됩니다.

가변 매개변수의 어노테이션은 수집된 개별 값에 적용됩니다. 따라서 SDK는 `*args` 또는 `**kwargs`를 통해 전달된 각 값에 `Annotated[..., Field(...)]`의 제약 조건을 적용합니다. 가변 매개변수를 생략해도 유효하며, 빈 컬렉션으로 처리됩니다.

SDK는 가변 매개변수(`*args` 또는 `**kwargs`)의 어노테이션에 있는 `Field(description=...)`을 무시합니다. 수집되는 매개변수에 설명을 추가하려면 함수 독스트링에 매개변수 항목을 넣거나, `*scores: Annotated[int, "Exam scores", Field(ge=0, le=100)]`처럼 `Annotated`에 문자열을 지정하세요. 독스트링 파싱이 활성화되어 있고 두 곳에서 모두 설명을 제공하면 독스트링의 설명이 우선합니다.

`**kwargs`에는 `@tool(strict_mode=False)`을 사용하고, 해당 매개변수와 이름이 같은 중첩 객체에 키워드 값을 전달하세요. 예를 들어 `**scores: int`을 포함하는 도구는 `{"scores": {"exam": 90}}`을 받습니다.

스칼라 위치 값에는 `*args: T`로 타입을 지정하세요. 각 위치 값 자체가 동일한 타입의 요소로 구성된 튜플이라면 `*args: tuple[T, ...]`을 사용하세요. `*args: tuple[int, str]` 같은 고정 길이 튜플 어노테이션은 하나의 고정된 튜플 형태로 가변 개수의 위치 값 시퀀스를 표현할 수 없으므로 SDK에서 거부합니다.

```python
from typing import Annotated
from pydantic import Field
from agents.decorators import tool


# Default-based form
@tool
def score_a(score: int = Field(..., ge=0, le=100, description="Score from 0 to 100")) -> str:
    return f"Score recorded: {score}"


# Annotated form
@tool
def score_b(
    score: Annotated[int, Field(..., ge=0, le=100, description="Score from 0 to 100")],
) -> str:
    return f"Score recorded: {score}"
```

### 함수 도구 타임아웃 {#function-tool-timeouts}

`@function_tool(timeout=...)`를 사용하여 비동기 함수 도구에 호출별 타임아웃을 설정할 수 있습니다.

```python
import asyncio
from agents import Agent
from agents.decorators import tool


@tool(timeout=2.0)
async def slow_lookup(query: str) -> str:
    await asyncio.sleep(10)
    return f"Result for {query}"


agent = Agent(
    name="Timeout demo",
    instructions="Use tools when helpful.",
    tools=[slow_lookup],
)
```

타임아웃에 도달했을 때의 기본 동작은 `timeout_behavior="error_as_result"`입니다. 이 동작은 모델이 상황에 대응할 수 있도록 모델에 타임아웃 메시지(예: `Tool 'slow_lookup' timed out after 2 seconds.`)를 보냅니다.

타임아웃 처리 방법을 다음과 같이 제어할 수 있습니다.

-   `timeout_behavior="error_as_result"`(기본값): 모델이 상황에 대응할 수 있도록 타임아웃 메시지를 반환합니다.
-   `timeout_behavior="raise_exception"`: [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError]를 발생시키고 실행을 실패로 처리합니다.
-   `timeout_error_function=...`: `error_as_result`를 사용할 때 타임아웃 메시지를 맞춤 설정합니다.

```python
import asyncio
from agents import Agent, Runner, ToolTimeoutError
from agents.decorators import tool


@tool(timeout=1.5, timeout_behavior="raise_exception")
async def slow_tool() -> str:
    await asyncio.sleep(5)
    return "done"


agent = Agent(name="Timeout hard-fail", tools=[slow_tool])

try:
    await Runner.run(agent, "Run the tool")
except ToolTimeoutError as e:
    print(f"{e.tool_name} timed out in {e.timeout_seconds} seconds")
```

!!! note

    타임아웃 구성은 비동기 `@function_tool` 핸들러에서만 지원됩니다.

### 함수 도구의 오류 처리 {#handling-errors-in-function-tools}

`@function_tool`을 통해 함수 도구를 생성할 때 `failure_error_function`를 전달할 수 있습니다. 이 함수는 도구 호출이 실패한 경우 LLM에 오류 응답을 제공합니다.

-   기본적으로 아무것도 전달하지 않으면 `default_tool_error_function`을 실행해 오류가 발생했음을 LLM에 알립니다.
-   자체 오류 함수를 전달하면 해당 함수를 대신 실행하고 응답을 LLM에 보냅니다.
-   `None`를 명시적으로 전달하면 모든 도구 호출 오류를 다시 발생시켜 직접 처리할 수 있게 합니다. 예를 들어 모델이 유효하지 않은 JSON을 생성한 경우에는 `ModelBehaviorError`가, 코드가 비정상적으로 종료된 경우에는 `UserError`이 발생할 수 있습니다.

```python
from agents import RunContextWrapper
from agents.decorators import tool
from typing import Any


def my_custom_error_function(context: RunContextWrapper[Any], error: Exception) -> str:
    """A custom function to provide a user-friendly error message."""
    print(f"A tool call failed with the following error: {error}")
    return "An internal server error occurred. Please try again later."


@tool(failure_error_function=my_custom_error_function)
def get_user_profile(user_id: str) -> str:
    """Fetches a user profile from a mock API.
    This function demonstrates a 'flaky' or failing API call.
    """
    if user_id == "user_123":
        return "User profile for user_123 successfully retrieved."
    else:
        raise ValueError(
            f"Could not retrieve profile for user_id: {user_id}. API returned an error."
        )
```

`FunctionTool` 객체를 수동으로 생성하는 경우에는 `on_invoke_tool` 함수 내에서 오류를 처리해야 합니다.

### LangChain Runnable의 인용 보존 {#preserve-citations-from-a-langchain-runnable}

답변과 인용을 생성하는 LangChain Runnable을 하나의 함수 도구로 래핑하세요. [LangChain 인용 코드 예제](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/langchain_citations.py)는 [로컬 컨텍스트](context.md#local-context)를 통해 원래 질문을 전달합니다. 에이전트는 검색 도구를 반드시 사용합니다. [`tool_use_behavior="stop_on_first_tool"`](agents.md#tool-use-behavior)는 모델을 다시 호출하지 않고 결과를 반환합니다.

체인을 사용하려면 `await ask(Search(question, rag_chain.astream, on_text), model)`을 호출하세요. 도구는 `astream`에서 새 답변 텍스트 조각이 나올 때마다 `on_text` 미리보기 콜백으로 전달합니다. Runnable이 완성된 결과 하나를 반환하면 콜백은 답변 전체를 한 번에 받습니다. [`Runner.run_streamed()`](streaming.md#choose-what-to-show-users)은 함수 도구 내부의 텍스트를 스트리밍하지 않습니다.

도구는 `failure_error_function=None`를 설정해 애플리케이션이 결과를 파싱하기 전에 검색 오류를 전달받도록 합니다. 실행이 성공하고 응답이 인용 스키마와 일치하는 경우에만 최종 답변을 표시하세요. 두 단계 중 하나라도 실패하면 미리보기를 폐기하세요. 인용된 페이지가 답변의 근거가 되는지는 스키마 검사로 확인할 수 없습니다.

Runnable에 대화 기록이 필요한 경우 Runnable의 입력에 해당 기록을 전달하세요. SDK [세션](sessions/index.md)은 에이전트의 대화 기록을 관리합니다. 이 코드 예제는 현재 질문만 Runnable에 보냅니다.

## Agents as tools {#agents-as-tools}

일부 워크플로에서는 중앙 에이전트가 다른 에이전트에 제어권을 넘기는 대신 여러 전문 에이전트를 조율하도록 구성할 수 있습니다. 이를 위해 에이전트를 도구로 모델링할 수 있습니다.

```python
import asyncio

from agents import Agent, Runner

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You translate the user's message to Spanish",
)

french_agent = Agent(
    name="French agent",
    instructions="You translate the user's message to French",
)

orchestrator_agent = Agent(
    name="orchestrator_agent",
    instructions=(
        "You are a translation agent. You use the tools given to you to translate. "
        "If asked for multiple translations, you call the relevant tools."
    ),
    tools=[
        spanish_agent.as_tool(
            tool_name="translate_to_spanish",
            tool_description="Translate the user's message to Spanish",
        ),
        french_agent.as_tool(
            tool_name="translate_to_french",
            tool_description="Translate the user's message to French",
        ),
    ],
)


async def main():
    result = await Runner.run(orchestrator_agent, input="Say 'Hello, how are you?' in Spanish.")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

### 도구로 사용하는 에이전트의 맞춤 설정 {#customizing-tool-agents}

`agent.as_tool`는 에이전트를 도구로 변환하는 편의 메서드입니다. `max_turns`, `run_config`, `hooks`, `previous_response_id`, `conversation_id`, `session`, `needs_approval`와 같은 일반적인 런타임 옵션을 지원합니다. 또한 `parameters`, `input_builder`, `include_input_schema`를 통해 구조화된 입력을 지원합니다.

상태 옵션은 도구 호출로 시작된 중첩 에이전트 실행을 구성합니다. 상위 실행의 대화 상태는 자동으로 상속되지 않습니다. 상위 실행과 중첩 실행 간에 클라이언트에서 관리하는 기록을 공유하려면 둘 다에 동일한 `session`을 명시적으로 전달하세요. `Runner.run`과 마찬가지로 중첩 실행에 사용할 상태 관리 방식은 하나만 선택하세요. 클라이언트에서 관리하는 `session`을 사용하거나 `previous_response_id` 또는 `conversation_id`을 통해 서버에서 관리하는 방식으로 대화를 이어갈 수 있습니다.

```python
from agents.decorators import tool


@tool
async def run_my_agent() -> str:
    """A tool that runs the agent with custom configs"""

    agent = Agent(name="My agent", instructions="...")

    result = await Runner.run(agent, input="...", max_turns=5, run_config=...)

    return str(result.final_output)
```

### 도구로 사용하는 에이전트의 구조화된 입력 {#structured-input-for-tool-agents}

기본적으로 `Agent.as_tool()`은 문자열 필드 `input`(`{"input": "..."}`) 하나를 포함한 객체를 입력으로 받습니다. `parameters`(Pydantic 모델 타입 또는 데이터 클래스 타입)를 전달해 구조화된 스키마를 노출할 수 있습니다.

추가 옵션:

- `include_input_schema=True`는 생성된 중첩 실행 입력에 전체 JSON 스키마를 포함합니다.
- `input_builder=...`을 사용하면 구조화된 도구 인수를 중첩 에이전트 입력으로 변환하는 방식을 완전히 맞춤 설정할 수 있습니다.
- `RunContextWrapper.tool_input`에는 파싱된 구조화 페이로드가 중첩 실행 컨텍스트 내에 포함됩니다.

```python
from pydantic import BaseModel, Field


class TranslationInput(BaseModel):
    text: str = Field(description="Text to translate.")
    source: str = Field(description="Source language.")
    target: str = Field(description="Target language.")


translator_tool = translator_agent.as_tool(
    tool_name="translate_text",
    tool_description="Translate text between languages.",
    parameters=TranslationInput,
    include_input_schema=True,
)
```

실행 가능한 전체 코드 예제는 `examples/agent_patterns/agents_as_tools_structured.py`을 참조하세요.

### 도구로 사용하는 에이전트의 승인 단계 {#approval-gates-for-tool-agents}

`Agent.as_tool(..., needs_approval=...)`는 `function_tool`과 동일한 승인 흐름을 사용합니다. 승인이 필요한 경우 실행이 일시 중지되고 대기 중인 항목이 `result.interruptions`에 표시됩니다. 그런 다음 `result.to_state()`를 사용하고 `state.approve(...)` 또는 `state.reject(...)`를 호출한 후 실행을 재개하세요. 전체 일시 중지 및 재개 패턴은 [휴먼인더루프 (HITL) 가이드](human_in_the_loop.md)를 참조하세요.

### 맞춤 출력 추출 {#custom-output-extraction}

관리 에이전트가 받을 내용을 선택하려면 `custom_output_extractor`를 `Agent.as_tool()`에 전달하세요. 비동기 함수는 중첩 실행 결과를 받아 문자열을 도구 출력으로 반환합니다.

아래의 날씨 에이전트는 딕셔너리를 반환하는 도구를 호출합니다. [`ToolCallOutputItem.output`][agents.items.ToolCallOutputItem]에는 도구가 반환한 원래 값이 들어 있습니다.

추출기는 최신 결과부터 오래된 결과 순으로 도구 결과를 확인합니다. 도구가 딕셔너리를 제공했는지 JSON 텍스트를 제공했는지와 관계없이, 처음 발견한 JSON 객체를 반환합니다. 형식이 잘못된 텍스트, 목록, JSON으로 인코딩할 수 없는 값은 건너뜁니다. 일치하는 객체를 찾지 못하면 `"{}"`을 반환합니다.

```python
import json

from agents import Agent, RunResult, RunResultStreaming, ToolCallOutputItem
from agents.decorators import tool


@tool
def get_forecast(city: str) -> dict[str, str]:
    """Return a sample forecast for a city."""
    return {"city": city, "forecast": "sunny"}


async def extract_json_payload(run_result: RunResult | RunResultStreaming) -> str:
    for item in reversed(run_result.new_items):
        if not isinstance(item, ToolCallOutputItem):
            continue
        value = item.output
        try:
            if isinstance(value, str):
                value = json.loads(value)
            if isinstance(value, dict):
                return json.dumps(value, allow_nan=False)
        except (TypeError, ValueError):
            continue
    return "{}"


data_agent = Agent(
    name="Weather agent",
    instructions="Call get_forecast for the requested city.",
    tools=[get_forecast],
)
json_tool = data_agent.as_tool(
    tool_name="get_forecast_json",
    tool_description="Return the forecast for a city as a JSON object.",
    custom_output_extractor=extract_json_payload,
)
```

`json_tool`를 관리 에이전트의 `tools` 목록에 추가하세요. 여기서 `get_forecast`은 중첩 실행의 유일한 도구입니다. 여러 도구가 객체를 반환한다면 `call_id`를 사용해 각 결과를 해당 [`ToolCallItem`][agents.items.ToolCallItem]과 연결하세요. 데이터를 공유하기 전에 `tool_name`를 확인하고 애플리케이션에 필요한 필드를 검증하세요.

외부 도구의 이름, 호출 ID 또는 가공되지 않은 인수를 확인하려면 중첩 실행 결과의 [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation]을 읽으세요. [결과 가이드](results.md#agent-as-tool-metadata)를 참조하세요.

### 중첩 에이전트 실행의 스트리밍 {#streaming-nested-agent-runs}

`on_stream` 콜백을 `as_tool`에 전달하면 중첩 에이전트에서 발생하는 스트리밍 이벤트를 수신하면서 스트림이 완료된 후에는 최종 출력도 반환할 수 있습니다.

동작 방식:

- 이벤트 유형은 `StreamEvent["type"]`과 동일합니다. `raw_response_event`, `run_item_stream_event`, `agent_updated_stream_event`이 있습니다.
- `on_stream`를 제공하면 중첩 에이전트가 자동으로 스트리밍 모드에서 실행되며, 스트림의 모든 이벤트를 처리한 후 최종 출력을 반환합니다.
- 핸들러는 동기 또는 비동기일 수 있습니다. 각 이벤트는 도착하는 순서대로 전달됩니다.
- 모델의 도구 호출을 통해 도구가 실행되면 `tool_call`이 포함됩니다. 직접 호출에서는 `None`가 설정되지 않을 수 있습니다.
- 실행 가능한 전체 샘플 코드는 `examples/agent_patterns/agents_as_tools_streaming.py`를 참조하세요.

```python
from agents import AgentToolStreamEvent


async def handle_stream(event: AgentToolStreamEvent) -> None:
    # Inspect the underlying StreamEvent along with agent metadata.
    print(f"[stream] {event['agent'].name} :: {event['event'].type}")


billing_agent_tool = billing_agent.as_tool(
    tool_name="billing_helper",
    tool_description="Answer billing questions.",
    on_stream=handle_stream,  # Can be sync or async.
)
```

### 조건부 도구 활성화 {#conditional-tool-enabling}

`is_enabled` 매개변수를 사용해 런타임에 에이전트 도구를 조건부로 활성화하거나 비활성화할 수 있습니다. 이를 통해 컨텍스트, 사용자 기본 설정, 런타임 조건에 따라 LLM에서 사용할 수 있는 도구를 동적으로 필터링할 수 있습니다.

```python
import asyncio
from agents import Agent, AgentBase, Runner, RunContextWrapper
from pydantic import BaseModel


class LanguageContext(BaseModel):
    language_preference: str = "french_spanish"


def french_enabled(ctx: RunContextWrapper[LanguageContext], agent: AgentBase) -> bool:
    """Enable French for French+Spanish preference."""
    return ctx.context.language_preference == "french_spanish"


# Create specialized agents
spanish_agent = Agent(
    name="spanish_agent",
    instructions="You respond in Spanish. Always reply to the user's question in Spanish.",
)

french_agent = Agent(
    name="french_agent",
    instructions="You respond in French. Always reply to the user's question in French.",
)

# Create orchestrator with conditional tools
orchestrator = Agent(
    name="orchestrator",
    instructions=(
        "You are a multilingual assistant. You use the tools given to you to respond to users. "
        "You must call ALL available tools to provide responses in different languages. "
        "You never respond in languages yourself, you always use the provided tools."
    ),
    tools=[
        spanish_agent.as_tool(
            tool_name="respond_spanish",
            tool_description="Respond to the user's question in Spanish",
            is_enabled=True,  # Always enabled
        ),
        french_agent.as_tool(
            tool_name="respond_french",
            tool_description="Respond to the user's question in French",
            is_enabled=french_enabled,
        ),
    ],
)


async def main():
    context = LanguageContext(language_preference="french_spanish")
    result = await Runner.run(orchestrator, "How are you?", context=context)
    print(result.final_output)


asyncio.run(main())
```

`is_enabled` 매개변수는 다음 값을 허용합니다.

-   **불리언 값**: `True`(항상 활성화) 또는 `False`(항상 비활성화)
-   **호출 가능한 함수**: `(context, agent)`을 받아 불리언 값을 반환하는 함수
-   **비동기 함수**: 복잡한 조건부 로직에 사용하는 비동기 함수

비활성화된 도구는 런타임에 LLM에 전혀 노출되지 않으므로 다음과 같은 경우에 유용합니다.

-   요청별 기능 노출 제어
-   환경별 도구 가용성 제어(개발 환경과 프로덕션 환경)
-   서로 다른 도구 구성에 대한 A/B 테스트
-   런타임 상태에 따른 동적 도구 필터링

로컬로 구성된 함수 도구의 경우 러너는 호출 전에 `is_enabled`을 다시 평가합니다. 다만 `is_enabled`는 도구 노출 및 호출 전달을 제어할 뿐, 도구 인수나 액세스하는 리소스에 따라 달라지는 권한 검사를 대신하지 않습니다. 이러한 검사는 도구 구현 내부에서 수행하거나, 적절한 경우 [도구 입력 가드레일](guardrails.md#tool-guardrails)과 [승인](human_in_the_loop.md)을 사용하세요. MCP 서버는 보호된 작업의 권한을 자체적으로 검사해야 합니다.

함수 도구, MCP 도구, 핸드오프에 하나의 애플리케이션 정책을 적용하는 패턴은 [컨텍스트 관리](context.md#use-local-context-for-capability-visibility)를 참조하세요.

## 실험적 기능: Codex 도구 {#experimental-codex-tool}

`codex_tool`은 Codex CLI를 래핑하여 에이전트가 도구 호출 중에 작업 공간 범위로 제한된 작업(셸, 파일 편집, MCP 도구)을 실행할 수 있도록 합니다. 이 인터페이스는 실험적이며 변경될 수 있습니다.

메인 에이전트가 현재 실행을 벗어나지 않고 범위가 명확한 작업 공간 작업을 Codex에 위임하려는 경우 이 도구를 사용하세요. 기본 도구 이름은 `codex`입니다. 커스텀 이름을 설정할 경우 `codex`이거나 `codex_`으로 시작해야 합니다. 에이전트에 Codex 도구가 여러 개 포함된 경우 각 도구의 이름은 고유해야 합니다.

```python
from agents import Agent
from agents.extensions.experimental.codex import ThreadOptions, TurnOptions, codex_tool

agent = Agent(
    name="Codex Agent",
    instructions="Use the codex tool to inspect the workspace and answer the question.",
    tools=[
        codex_tool(
            sandbox_mode="workspace-write",
            working_directory="/path/to/repo",
            default_thread_options=ThreadOptions(
                model="gpt-6.2-sol",
                model_reasoning_effort="low",
                network_access_enabled=True,
                web_search_mode="disabled",
                approval_policy="never",
            ),
            default_turn_options=TurnOptions(
                idle_timeout_seconds=60,
            ),
            persist_session=True,
        )
    ],
)
```

다음 옵션 그룹부터 살펴보세요.

-   실행 범위: `sandbox_mode`과 `working_directory`은 Codex가 작업할 수 있는 범위를 정의합니다. 두 옵션을 함께 사용하고, 작업 디렉터리가 Git 리포지토리 내에 있지 않으면 `skip_git_repo_check=True`를 설정하세요.
-   스레드 기본값: `default_thread_options=ThreadOptions(...)`은 모델, 추론 노력 수준, 승인 정책, 추가 디렉터리, 네트워크 액세스 및 웹 검색 모드를 구성합니다. 레거시 `web_search_enabled`보다 `web_search_mode`을 우선 사용하세요.
-   턴 기본값: `default_turn_options=TurnOptions(...)`은 `idle_timeout_seconds`, 선택적 취소용 `signal` 등 턴별 동작을 구성합니다.
-   도구 입출력: 도구 호출에는 `{ "type": "text", "text": ... }` 또는 `{ "type": "local_image", "path": ... }`이 있는 `inputs` 항목이 하나 이상 포함되어야 합니다. `output_schema`를 사용하면 Codex에 구조화된 응답을 요구할 수 있습니다.

스레드 재사용과 영속성은 별도로 제어합니다.

-   `persist_session=True`은 동일한 도구 인스턴스를 반복해서 호출할 때 하나의 Codex 스레드를 재사용합니다.
-   `use_run_context_thread_id=True`은 동일한 변경 가능 컨텍스트 객체를 공유하는 여러 실행에 걸쳐 스레드 ID를 실행 컨텍스트에 저장하고 재사용합니다.
-   스레드 ID는 호출별 `thread_id`, 활성화된 경우 실행 컨텍스트의 스레드 ID, 설정된 `thread_id` 옵션 순으로 우선 적용됩니다.
-   기본 실행 컨텍스트 키는 `name="codex"`의 경우 `codex_thread_id`이며, `name="codex_<suffix>"`의 경우 `codex_thread_id_<suffix>`입니다. `run_context_thread_id_key`로 재정의할 수 있습니다.

런타임 구성:

-   인증: `CODEX_API_KEY`(권장) 또는 `OPENAI_API_KEY`을 설정하거나 `codex_options={"api_key": "..."}`을 전달합니다.
-   런타임: `codex_options.base_url`는 CLI 기본 URL을 재정의합니다.
-   바이너리 탐색: CLI 경로를 고정하려면 `codex_options.codex_path_override`(또는 `CODEX_PATH`)을 설정하세요. 그렇지 않으면 SDK는 `PATH`에서 `codex`를 찾고, 찾지 못하면 번들로 제공된 공급업체 바이너리를 사용합니다.
-   환경: `codex_options.env`은 하위 프로세스의 환경을 완전히 제어합니다. 이를 제공하면 하위 프로세스는 `os.environ`을 상속하지 않습니다.
-   스트림 제한: `codex_options.codex_subprocess_stream_limit_bytes`(또는 `OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES`)는 stdout 및 stderr의 읽기 제한을 제어합니다. 유효 범위는 `65536`부터 `67108864`까지이며 기본값은 `8388608`입니다.
-   스트리밍: `on_stream`는 스레드 및 턴 수명 주기 이벤트와 항목 이벤트(`reasoning`, `command_execution`, `mcp_tool_call`, `file_change`, `web_search`, `todo_list`, `error` 항목 업데이트)를 받습니다.
-   출력: 결과에는 `response`, `usage`, `thread_id`가 포함되며, 사용량은 `RunContextWrapper.usage`에 추가됩니다.

레퍼런스:

-   [Codex 도구 API 레퍼런스](ref/extensions/experimental/codex/codex_tool.md)
-   [ThreadOptions 레퍼런스](ref/extensions/experimental/codex/thread_options.md)
-   [TurnOptions 레퍼런스](ref/extensions/experimental/codex/turn_options.md)
-   실행 가능한 전체 샘플 코드는 `examples/tools/codex.py` 및 `examples/tools/codex_same_thread.py`을 참조하세요.