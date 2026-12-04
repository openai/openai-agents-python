---
released: true
---

[Add an order lookup](../../tools.md#add-an-order-lookup) with [`function_tool`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/tool/#openai_agents.codex.tool.function_tool). Use `input_transform` and `output_transform` to process tool arguments and results. `policy_timeout` sets a time limit in seconds for input transformation and approval together, and separately for output transformation. Set `defer_loading=True` to omit the tool definition from the initial model context.

::: openai_agents.codex.tool
    options:
      toc_label: Tool module
