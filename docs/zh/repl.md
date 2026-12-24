---
search:
  exclude: true
---
# REPL 工具

SDK 提供了 `run_demo_loop`，让你可以直接在终端中快速交互式测试智能体的行为。


```python
import asyncio
from agents import Agent, run_demo_loop


async def main() -> None:
    agent = Agent(name="Assistant", instructions="You are a helpful assistant.")
    await run_demo_loop(agent)


if __name__ == "__main__":
    asyncio.run(main())
```

`run_demo_loop` 会循环提示用户输入，并在各轮之间保留对话历史。默认情况下，模型输出会在生成时通过流式传输呈现。运行上面的示例时，run_demo_loop 会启动一个交互式聊天会话。它会不断提示你输入，保留各轮的完整对话历史（让智能体知道之前讨论过什么），并在智能体生成回复时自动实时呈现。

要结束此聊天会话，只需输入 `quit` 或 `exit`（然后按 Enter 键），或使用 `Ctrl-D` 快捷键。

演示会在模型检查点停止，不会保存本次运行。要[在达到推理时限后恢复运行](running_agents.md#resume-in-another-process)，请直接使用 `Runner`。