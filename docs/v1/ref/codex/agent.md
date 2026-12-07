---
released: true
---

<a id="openai_agents.codex.agent.Agent.base_instructions"></a>

[Run a history tutor](../../quickstart.md#5-run-the-tutor) with [`Agent`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/agent/#openai_agents.codex.agent.Agent). In alpha.5, custom `instructions` replace the Codex base prompt by default. Omit `instructions` or pass `None` to keep the base prompt. Set `instructions_mode="codex"` to append your instructions to the base prompt.

Use `Agent.as_tool()` to expose an agent as a function tool. Each call starts a fresh conversation and returns the child agent's final text by default.

If you previously used `base_instructions`, [pass that prompt as `instructions`](../../runtime.md#set-agent-instructions). If you supplied both `base_instructions` and `instructions`, join the strings with a blank line and put the base prompt first.

::: openai_agents.codex.agent
