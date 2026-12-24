---
search:
  exclude: true
---
# REPL 유틸리티

SDK는 터미널에서 직접 에이전트의 동작을 빠르게 대화형으로 테스트할 수 있도록 `run_demo_loop`을 제공합니다.


```python
import asyncio
from agents import Agent, run_demo_loop


async def main() -> None:
    agent = Agent(name="Assistant", instructions="You are a helpful assistant.")
    await run_demo_loop(agent)


if __name__ == "__main__":
    asyncio.run(main())
```

`run_demo_loop`은 사용자에게 반복해서 입력을 요청하며, 대화 턴 사이에도 대화 기록을 유지합니다. 기본적으로 모델 출력을 생성되는 대로 스트리밍합니다. 위 예제를 실행하면 run_demo_loop가 대화형 채팅 세션을 시작합니다. 이 세션은 계속해서 입력을 요청하고, 에이전트가 지금까지 논의한 내용을 파악할 수 있도록 대화 턴 사이에 전체 대화 기록을 유지하며, 에이전트의 응답을 생성되는 즉시 실시간으로 스트리밍합니다.

채팅 세션을 종료하려면 `quit` 또는 `exit`을 입력하고 Enter 키를 누르거나 `Ctrl-D` 단축키를 사용하면 됩니다.

데모는 모델 체크포인트에서 멈추며 실행을 저장하지 않습니다. [추론 제한 시간 이후에 재개](running_agents.md#resume-in-another-process)하려면 `Runner`를 직접 사용하세요.