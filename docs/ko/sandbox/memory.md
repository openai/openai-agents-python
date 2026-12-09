---
search:
  exclude: true
---
# 에이전트 메모리

메모리를 사용하면 향후 샌드박스 에이전트 실행이 이전 실행에서 학습할 수 있습니다. 이는 메시지 기록을 저장하는 SDK의 대화형 [`Session`](../sessions/index.md) 메모리와는 별개입니다. 메모리는 이전 실행에서 얻은 교훈을 정제하여 샌드박스 워크스페이스의 파일에 저장합니다.

메모리는 향후 실행에서 다음 세 가지 비용을 줄일 수 있습니다.

1. 에이전트 비용: 에이전트가 워크플로를 완료하는 데 오랜 시간이 걸렸다면 다음 실행에서는 탐색이 덜 필요합니다. 이를 통해 토큰 사용량과 완료 시간을 줄일 수 있습니다.
2. 사용자 비용: 사용자가 에이전트를 수정하거나 선호 사항을 표현했다면 향후 실행에서 해당 피드백을 기억할 수 있습니다. 이를 통해 사람의 개입을 줄일 수 있습니다.
3. 컨텍스트 비용: 에이전트가 이전에 작업을 완료했고 사용자가 해당 작업을 기반으로 계속 진행하려는 경우, 사용자가 이전 스레드를 찾거나 전체 컨텍스트를 다시 입력할 필요가 없습니다. 따라서 작업 설명이 더 짧아집니다.

버그를 수정하고, 메모리를 생성하고, 스냅샷을 재개한 다음, 후속 검증 실행에서 해당 메모리를 사용하는 전체 2회 실행 예제는 [examples/sandbox/memory.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory.py)를 참조하세요. 별도의 메모리 레이아웃을 사용하는 멀티턴, 멀티 에이전트 예제는 [examples/sandbox/memory_multi_agent_multiturn.py](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/memory_multi_agent_multiturn.py)를 참조하세요.

## 메모리 활성화 {#enable-memory}

샌드박스 에이전트에 `Memory()`을 기능으로 추가합니다.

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

읽기가 활성화된 경우, 삽입된 요약만으로 충분하지 않을 때 에이전트가 메모리 파일을 읽고 검색할 수 있도록 `Memory()`에는 `Shell()`이 필요합니다. 실시간 메모리 업데이트가 활성화된 경우(기본값), 에이전트가 오래된 메모리를 발견하거나 사용자가 메모리 업데이트를 요청할 때 `memories/MEMORY.md`을 업데이트할 수 있도록 `Filesystem()`도 필요합니다.

기본적으로 메모리 산출물은 샌드박스 워크스페이스의 `memories/` 아래에 저장됩니다. 이후 실행에서 이를 재사용하려면 동일한 라이브 샌드박스 세션을 유지하거나 저장된 세션 상태 또는 스냅샷에서 재개하여 구성된 메모리 디렉터리 전체를 보존하고 재사용하세요. 비어 있는 새 샌드박스는 빈 메모리로 시작합니다.

`Memory()`은 메모리 읽기와 생성을 모두 활성화합니다. 내부 에이전트, 하위 에이전트, 검사기 또는 일회성 도구 에이전트의 실행처럼 유용한 신호를 많이 추가하지 않는 실행에서 메모리를 읽되 새 메모리는 생성하지 않아야 하는 에이전트에는 `Memory(generate=None)`을 사용하세요. 이후를 위해 메모리를 생성해야 하지만 사용자가 기존 메모리의 영향을 받지 않기를 원하는 실행에는 `Memory(read=None)`를 사용하세요.

## 메모리 읽기 {#read-memory}

메모리 읽기는 점진적 공개 방식을 사용합니다. 실행을 시작할 때 SDK는 일반적으로 유용한 팁, 사용자 선호 사항 및 사용 가능한 메모리에 대한 간단한 요약(`memory_summary.md`)을 에이전트의 개발자 프롬프트에 삽입합니다. 이를 통해 에이전트는 이전 작업이 관련 있을 수 있는지 판단하기에 충분한 컨텍스트를 얻습니다.

이전 작업이 관련 있어 보이면 에이전트는 현재 작업의 키워드를 사용하여 구성된 메모리 인덱스(`memories_dir` 아래의 `MEMORY.md`)를 검색합니다. 작업에 더 자세한 정보가 필요한 경우에만 구성된 `rollout_summaries/` 디렉터리에 있는 이전 롤아웃 요약을 엽니다.

메모리는 오래되어 현재와 맞지 않을 수 있습니다. 에이전트는 메모리를 지침으로만 취급하고 현재 환경을 신뢰하도록 지시받습니다. 기본적으로 메모리 읽기에는 `live_update`이 활성화되어 있으므로, 에이전트가 오래된 메모리를 발견하면 동일한 실행에서 구성된 `MEMORY.md`을 업데이트할 수 있습니다. 에이전트가 메모리를 읽되 실행 중에는 수정하지 않아야 하는 경우, 예를 들어 지연 시간에 민감한 실행에서는 실시간 업데이트를 비활성화하세요.

## 메모리 생성 {#generate-memory}

실행이 완료되면 샌드박스 런타임이 해당 실행 세그먼트를 대화 파일에 추가합니다. 누적된 대화 파일은 샌드박스 세션이 종료될 때 처리됩니다.

메모리 생성은 두 단계로 진행됩니다.

1. 1단계: 대화 추출. 메모리 생성 모델이 누적된 대화 파일 하나를 처리하고 대화 요약을 생성합니다. 시스템, 개발자 및 추론 콘텐츠는 제외됩니다. 대화가 너무 길면 시작과 끝을 보존하면서 컨텍스트 윈도우에 맞도록 잘립니다. 또한 2단계에서 통합할 수 있도록 대화에서 추출한 간결한 메모인 raw 메모리 추출본을 생성합니다.
2. 2단계: 레이아웃 통합. 통합 에이전트가 하나의 메모리 레이아웃에 대한 raw 메모리를 읽고, 더 많은 근거가 필요할 때 대화 요약을 열어 패턴을 `MEMORY.md`과 `memory_summary.md`에 추출합니다.

기본 워크스페이스 레이아웃은 다음과 같습니다.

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

`MemoryGenerateConfig`을 사용하여 메모리 생성을 구성할 수 있습니다.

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

GTM 에이전트를 위한 고객 및 회사 세부 정보처럼 사용 사례에서 가장 중요한 신호를 메모리 생성기에 알려주려면 `extra_prompt`를 사용하세요.

최근 raw 메모리가 `max_raw_memories_for_consolidation`(기본값 256)을 초과하면 2단계에서는 가장 최근 대화의 메모리만 유지하고 오래된 메모리는 제거합니다. 최신성은 대화가 마지막으로 업데이트된 시간을 기준으로 합니다. 이 망각 메커니즘은 메모리가 최신 환경을 반영하도록 도와줍니다.

## 멀티턴 대화 {#multi-turn-conversations}

멀티턴 샌드박스 채팅에서는 동일한 라이브 샌드박스 세션과 함께 일반 SDK `Session`을 사용하세요.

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

두 실행 모두 동일한 SDK 대화 세션(`session=conversation_session`)을 전달하므로 같은 `session.session_id`을 공유합니다. 그 결과 두 실행 모두 하나의 메모리 대화 파일에 추가됩니다. 이는 라이브 워크스페이스를 식별하며 메모리 대화 ID로 사용되지 않는 샌드박스(`sandbox`)와는 다릅니다. 1단계에서는 샌드박스 세션이 종료될 때 누적된 대화를 확인하므로, 서로 분리된 두 턴이 아니라 전체 대화에서 메모리를 추출할 수 있습니다.

여러 실행을 하나의 메모리 대화로 그룹화하려면 턴마다 동일한 ID를 재사용하세요. SDK는 `Runner.run(...)`에 전달된 `conversation_id`, 이어서 `session.session_id`, 그다음 `RunConfig.group_id`을 확인합니다. 앞뒤 공백을 제거하고 비어 있지 않은 첫 번째 값을 롤아웃 ID로 사용합니다. 사용할 수 있는 값이 없으면 실행마다 새 ID를 생성합니다.

SDK는 트랜스크립트 파일 이름 `<rollout-id>.jsonl`에 롤아웃 ID를 사용합니다. ID는 1~128자의 ASCII 문자여야 하고, 문자 또는 숫자로 시작하며, 문자, 숫자, `.`, `_`, `-`만 포함해야 합니다. 선택된 ID가 유효하지 않아도 실행은 성공할 수 있지만, SDK는 경고를 기록하고 메모리 생성을 위한 실행 저장을 건너뜁니다. 예를 들어 `SQLiteSession("team:42")`과 `RunConfig(group_id="team-42")`을 전달하면 SDK는 `team:42`을 선택하며 `team-42`으로 대체하지 않습니다.

대소문자를 구분하지 않는 스토리지에서는 `team-A` 및 `team-a`과 같은 ID로 인해 `sessions_dir`에서 트랜스크립트가 섞이거나 `memories_dir`에서 추출된 메모리를 덮어쓸 수 있습니다. 새 세션의 경우 각 대화에 소문자 UUID와 같은 고유한 불투명 ID를 할당하고 턴마다 재사용할 수 있습니다. 기존 SQLite 세션 ID를 변경하면 다른 기록이 선택됩니다.

## 에이전트별 메모리 분리를 위한 서로 다른 레이아웃 사용 {#use-different-layouts-to-isolate-memory-for-different-agents}

2단계에서는 트랜스크립트가 서로 분리되어 있어도 동일한 레이아웃을 공유하는 대화 전반의 교훈을 결합합니다. 에이전트 그룹 간에 메모리를 분리하려면 `MemoryLayoutConfig`을 사용하여 각 그룹에 `sessions_dir`와 `memories_dir` 모두에 대한 자체 물리적 디렉터리를 제공하세요. 해당 파일을 읽거나 쓸 수 있는 주체를 제어하려면 워크스페이스 권한을 별도로 설정하세요.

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

이렇게 하면 GTM 분석이 엔지니어링 버그 수정 메모리에 통합되거나 그 반대의 상황이 발생하지 않습니다.