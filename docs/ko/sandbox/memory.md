---
search:
  exclude: true
---
# 에이전트 메모리

메모리를 사용하면 이후 샌드박스 에이전트 실행에서 이전 실행의 경험을 활용할 수 있습니다. 이 메모리는 메시지 기록을 저장하는 SDK의 대화용 [`Session`](../sessions/index.md) 메모리와는 별개입니다. 메모리는 이전 실행에서 얻은 교훈을 정리해 샌드박스 작업 공간에 파일로 저장합니다.

메모리는 이후 실행에서 세 가지 비용을 줄일 수 있습니다.

1. 에이전트 비용: 에이전트가 워크플로를 완료하는 데 오래 걸렸다면, 다음 실행에서는 탐색을 덜 해도 됩니다. 따라서 토큰 사용량과 완료까지 걸리는 시간을 줄일 수 있습니다.
2. 사용자 비용: 사용자가 에이전트를 정정하거나 선호 사항을 알려 주었다면, 이후 실행에서 그 피드백을 기억할 수 있습니다. 따라서 사용자가 개입해야 하는 일이 줄어듭니다.
3. 컨텍스트 비용: 에이전트가 이전에 완료한 작업을 이어서 진행하려는 경우, 사용자가 이전 대화 스레드를 찾거나 전체 맥락을 다시 입력할 필요가 없습니다. 따라서 작업을 더 짧게 설명할 수 있습니다.

버그를 수정하고 메모리를 생성한 뒤, 스냅샷에서 세션을 재개하여 후속 검증 실행에서 해당 메모리를 사용하는 전체 2회 실행 예제는 [examples/sandbox/memory.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory.py)를 참조하세요. 별도의 메모리 레이아웃을 사용하는 멀티턴·멀티에이전트 예제는 [examples/sandbox/memory_multi_agent_multiturn.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory_multi_agent_multiturn.py)를 참조하세요.

## 메모리 활성화 {#enable-memory}

샌드박스 에이전트의 기능으로 `Memory()`을 추가합니다.

```python
from pathlib import Path
import tempfile

from agents.sandbox import LocalSnapshotSpec, SandboxAgent
from agents.sandbox.capabilities import Filesystem, Memory, Shell

agent = SandboxAgent(
    name="Memory-enabled reviewer",
    instructions="Inspect the workspace and preserve useful lessons for follow-up runs.",
    capabilities=[Memory(), Filesystem(), Shell()],
)

with tempfile.TemporaryDirectory(prefix="sandbox-memory-example-") as snapshot_dir:
    sandbox = await client.create(
        manifest=manifest,
        snapshot=LocalSnapshotSpec(base_path=Path(snapshot_dir)),
    )
```

읽기가 활성화되어 있으면 `Memory()`에 `Shell()`이 필요합니다. 이를 통해 주입된 요약만으로 충분하지 않을 때 에이전트가 메모리 파일을 읽고 검색할 수 있습니다. 실시간 메모리 업데이트가 활성화되어 있으면(기본값) `Filesystem()`도 필요합니다. 이를 통해 에이전트가 오래된 메모리를 발견하거나 사용자가 메모리 업데이트를 요청할 때 `memories/MEMORY.md`를 업데이트할 수 있습니다.

기본적으로 메모리 산출물은 샌드박스 작업 공간의 `memories/` 아래에 저장됩니다. 이후 실행에서 이 산출물을 재사용하려면 동일한 라이브 샌드박스 세션을 유지하거나 저장된 세션 상태 또는 스냅샷에서 재개하여, 설정된 메모리 디렉터리 전체를 보존하고 재사용하세요. 새로 만든 빈 샌드박스에서는 메모리도 비어 있습니다.

`Memory()`은 메모리 읽기와 생성을 모두 활성화합니다. 메모리를 읽되 새 메모리는 생성하지 않아야 하는 에이전트에는 `Memory(generate=None)`을 사용하세요. 예를 들어 내부 에이전트, 하위 에이전트, 검증 에이전트 또는 일회성 도구 에이전트의 실행에서 기억해 둘 만한 정보가 많지 않을 때 유용합니다. 이후에 사용할 메모리는 생성하되 현재 실행이 기존 메모리의 영향을 받지 않게 하려면 `Memory(read=None)`를 사용하세요.

## 메모리 읽기 {#read-memory}

메모리 읽기는 필요한 정보를 단계적으로 공개하는 방식으로 이루어집니다. 실행이 시작되면 SDK는 일반적으로 유용한 팁, 사용자 선호 사항, 사용 가능한 메모리를 담은 짧은 요약(`memory_summary.md`)을 에이전트의 개발자 프롬프트에 주입합니다. 에이전트는 이 맥락을 바탕으로 이전 작업이 현재 작업과 관련이 있는지 판단할 수 있습니다.

이전 작업이 관련 있어 보이면 에이전트는 현재 작업의 키워드로 설정된 메모리 인덱스(`memories_dir` 아래의 `MEMORY.md`)를 검색합니다. 작업에 더 자세한 정보가 필요할 때만 설정된 `rollout_summaries/` 디렉터리에서 해당 이전 롤아웃 요약을 엽니다.

메모리는 시간이 지나면 현재 상황과 맞지 않을 수 있습니다. 에이전트에는 메모리를 참고 자료로만 사용하고 현재 환경을 기준으로 판단하라는 지침이 주어집니다. 기본적으로 메모리 읽기에는 `live_update`가 활성화되어 있으므로, 에이전트가 오래된 메모리를 발견하면 같은 실행에서 설정된 `MEMORY.md`를 업데이트할 수 있습니다. 지연 시간에 민감한 실행처럼 에이전트가 실행 중에 메모리를 읽기만 하고 수정해서는 안 되는 경우에는 실시간 업데이트를 비활성화하세요.

## 메모리 생성 {#generate-memory}

실행이 끝나면 샌드박스 런타임이 해당 실행 구간을 대화 파일에 추가합니다. 누적된 대화 파일은 샌드박스 세션이 닫힐 때 처리됩니다.

메모리 생성은 두 단계로 이루어집니다.

1. 1단계: 대화 추출. 메모리 생성 모델이 누적된 대화 파일 하나를 처리하여 대화 요약을 생성합니다. 시스템, 개발자 및 추론 내용은 제외됩니다. 대화가 너무 길면 처음과 끝을 보존하면서 컨텍스트 창에 들어가도록 잘라냅니다. 또한 2단계에서 통합할 수 있도록 대화에서 핵심 내용을 간결하게 뽑아 메모리 추출본을 생성합니다.
2. 2단계: 레이아웃 통합. 통합 에이전트가 메모리 레이아웃 하나에 속한 미가공 메모리를 읽고, 근거가 더 필요하면 대화 요약을 엽니다. 그런 다음 공통 패턴을 추출하여 `MEMORY.md`과 `memory_summary.md`에 기록합니다.

기본 작업 공간 레이아웃은 다음과 같습니다.

```text
workspace/
├── sessions/
│   └── <rollout-id>.jsonl
└── memories/
    ├── memory_summary.md
    ├── MEMORY.md
    ├── raw_memories.md (intermediate)
    ├── phase_two_selection.json (intermediate)
    ├── raw_memories/ (intermediate)
    │   └── <rollout-id>.md
    ├── rollout_summaries/
    │   └── <rollout-id>_<slug>.md
    └── skills/
```

`MemoryGenerateConfig`로 메모리 생성을 구성할 수 있습니다.

```python
from agents.sandbox import MemoryGenerateConfig
from agents.sandbox.capabilities import Memory

memory = Memory(
    generate=MemoryGenerateConfig(
        max_raw_memories_for_consolidation=128,
        extra_prompt="Pay extra attention to what made the customer more satisfied or annoyed",
    ),
)
```

`extra_prompt`를 사용하여 사용 사례에서 가장 중요한 정보가 무엇인지 메모리 생성기에 알려 주세요. 예를 들어 GTM 에이전트라면 고객과 회사에 관한 세부 정보가 중요할 수 있습니다.

2단계에서는 각 메모리 레이아웃에 대해 가장 최근에 업데이트된 대화부터 미가공 메모리를 선택합니다. `max_raw_memories_for_consolidation`은 2단계에서 `raw_memories.md`에 포함하는 미가공 메모리 수를 제한합니다(기본값 256개). 이 제한으로 인해 개별 미가공 메모리 파일이나 대화 요약이 삭제되지는 않습니다.

## 멀티턴 대화 {#multi-turn-conversations}

멀티턴 샌드박스 채팅에서는 일반 SDK `Session`를 동일한 라이브 샌드박스 세션과 함께 사용하세요.

```python
from agents import Runner, SQLiteSession
from agents.run import RunConfig
from agents.sandbox import SandboxRunConfig

conversation_session = SQLiteSession("gtm-q2-pipeline-review")
sandbox = await client.create(manifest=agent.default_manifest)

async with sandbox:
    run_config = RunConfig(
        sandbox=SandboxRunConfig(session=sandbox),
        workflow_name="GTM memory example",
    )
    await Runner.run(
        agent,
        "Analyze data/leads.csv and identify one promising GTM segment.",
        session=conversation_session,
        run_config=run_config,
    )
    await Runner.run(
        agent,
        "Using that analysis, write a short outreach hypothesis.",
        session=conversation_session,
        run_config=run_config,
    )
```

두 실행 모두 동일한 SDK 대화 세션(`session=conversation_session`)을 전달하므로 같은 `session.session_id`를 공유합니다. 따라서 두 실행의 내용은 하나의 메모리 대화 파일에 추가됩니다. 이는 라이브 작업 공간을 식별하는 샌드박스(`sandbox`)와는 다릅니다. 샌드박스 식별자는 메모리 대화 ID로 사용되지 않습니다. 샌드박스 세션이 닫히면 1단계에서 누적된 대화를 처리하므로, 두 턴을 각각 따로 처리하는 대신 전체 대화에서 메모리를 추출할 수 있습니다.

여러 실행을 하나의 메모리 대화로 묶으려면 각 턴에서 같은 ID를 재사용하세요. SDK는 `Runner.run(...)`에 전달한 `conversation_id`, `session.session_id`, `RunConfig.group_id` 순으로 확인합니다. 각 값의 앞뒤 공백을 제거한 후 첫 번째로 비어 있지 않은 값을 롤아웃 ID로 사용합니다. 사용할 수 있는 값이 없으면 실행마다 새 ID를 생성합니다.

SDK는 대화 기록 파일 이름인 `<rollout-id>.jsonl`에 롤아웃 ID를 사용합니다. ID는 1~128자의 ASCII 문자열이어야 하며, 문자 또는 숫자로 시작하고 문자, 숫자, `.`, `_`, `-`만 포함할 수 있습니다. 선택된 ID가 유효하지 않아도 실행 자체는 성공할 수 있지만, SDK는 경고를 기록하고 메모리 생성을 위해 해당 실행을 저장하지 않습니다. 예를 들어 `SQLiteSession("team:42")`와 `RunConfig(group_id="team-42")`를 전달하면 SDK는 `team:42`을 선택하며, `team-42`로 대체하지 않습니다.

대소문자를 구분하지 않는 저장소에서는 `team-A`과 `team-a` 같은 ID로 인해 `sessions_dir`의 대화 기록이 섞이거나 `memories_dir`의 추출된 메모리가 덮어써질 수 있습니다. 새 세션에서는 소문자 UUID처럼 자체적으로 의미를 드러내지 않는 고유 ID를 각 대화에 할당하고, 여러 턴에 걸쳐 재사용할 수 있습니다. 기존 SQLite 세션 ID를 변경하면 다른 대화 기록이 선택됩니다.

## 에이전트 그룹별 메모리 레이아웃 분리 {#use-different-layouts-to-isolate-memory-for-different-agents}

2단계에서는 대화 기록이 별도로 저장되어 있어도 같은 레이아웃을 공유하는 대화에서 얻은 교훈을 통합합니다. 에이전트 그룹 간 메모리를 분리하려면 `MemoryLayoutConfig`를 사용하여 각 그룹의 `sessions_dir`과 `memories_dir`에 각각 별도의 물리적 디렉터리를 지정하세요. 작업 공간 권한은 별도로 설정하여 해당 파일을 읽거나 쓸 수 있는 주체를 제어하세요.

```python
from agents import SQLiteSession
from agents.sandbox import MemoryLayoutConfig, SandboxAgent
from agents.sandbox.capabilities import Filesystem, Memory, Shell

gtm_agent = SandboxAgent(
    name="GTM reviewer",
    instructions="Analyze GTM workspace data and write concise recommendations.",
    capabilities=[
        Memory(
            layout=MemoryLayoutConfig(
                memories_dir="memories/gtm",
                sessions_dir="sessions/gtm",
            )
        ),
        Filesystem(),
        Shell(),
    ],
)

engineering_agent = SandboxAgent(
    name="Engineering reviewer",
    instructions="Inspect engineering workspaces and summarize fixes and risks.",
    capabilities=[
        Memory(
            layout=MemoryLayoutConfig(
                memories_dir="memories/engineering",
                sessions_dir="sessions/engineering",
            )
        ),
        Filesystem(),
        Shell(),
    ],
)

gtm_session = SQLiteSession("gtm-q2-pipeline-review")
engineering_session = SQLiteSession("eng-invoice-test-fix")
```

이렇게 하면 GTM 분석이 엔지니어링 버그 수정 메모리에 통합되거나 그 반대의 경우가 발생하지 않습니다.