---
released: true
---

[Handle a failed turn](../../runtime.md#when-a-turn-fails). `RunError.state` contains a snapshot when one is available. `http_status_code` reports the structured HTTP status when available. `retryable` returns `True`, `False`, or `None` as retry advice. Your application must decide whether replaying the turn is safe.

::: openai_agents.codex.errors
