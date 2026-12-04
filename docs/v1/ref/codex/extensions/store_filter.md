---
released: true
---

Your async transform must return a `ConversationState` to save the snapshot or raise an exception to reject it. Returning `None` raises `TypeError`. To skip a write and preserve the existing snapshot, set `record.state = None` inside the store lock.

::: openai_agents.codex.extensions.store_filter
