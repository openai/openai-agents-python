# A2A executor

Import these symbols from `agents.extensions.a2a`. See [Serving agents with A2A](../../../a2a/executor.md) for an HTTP service and the [task lifecycle](https://a2a-protocol.org/v1.0.0/topics/life-of-a-task/) for the states visible to clients.

::: agents.extensions.a2a.executor
    options:
        merge_init_into_class: true
        show_source: false
        members:
            - A2AExecutor
            - A2ARunOptions
            - with_publisher
            - A2AApprovalHandler
            - A2ARetryableResumeError

## `A2APublisher` { #agents.extensions.a2a.A2APublisher }

```python
A2APublisher = Callable[[str | Artifact], Awaitable[None]]
```

A [`with_publisher()`](#agents.extensions.a2a.executor.with_publisher) factory receives this callable for one execution. Await `publish("Checking stock")` to queue a working status message or `publish(artifact)` to queue a complete artifact. Each artifact needs a nonblank ID unique within the task and at least one part.

The publisher is active only while the Runner executes. Calling it during preparation or after the run raises `RuntimeError`. A successful await confirms that the event was queued. The handler owns persistence and delivery. See [publishing progress](../../../a2a/executor.md#publish-progress-and-artifacts).
