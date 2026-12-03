---
released: true
---

<a id="openai_agents.codex.agent.Agent.base_instructions"></a>

[Run a history tutor](../../quickstart.md#5-run-the-tutor) with [`Agent`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/agent/#openai_agents.codex.agent.Agent). `Agent.instructions_mode` and `Agent.as_tool()` require a development build.

To migrate a custom `base_instructions` prompt from an earlier development build, [pass it as `instructions`](../../runtime.md#set-agent-instructions). If you supplied both strings, join them with a blank line, base prompt first.

::: openai_agents.codex.agent
