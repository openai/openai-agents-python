"""Combine two independent wheels with an app's own usage policy."""

import asyncio
from dataclasses import asdict

from demo_turn import instruct_on
from handoff_limit import limit_handoffs

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.plugins import ModelPatch, ModelRequest, Plugin, PluginContext, PluginError
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from agents.usage import Usage


async def shorten(ctx: PluginContext, request: ModelRequest) -> ModelPatch | None:
    """Reduce the next answer's length after 100 reported tokens."""
    if ctx.total_tokens >= 100 and (request.max_tokens is None or request.max_tokens > 64):
        return ModelPatch(max_tokens=64)
    return None


async def main() -> None:
    set_trace_provider(DefaultTraceProvider())
    source = ScriptedModel(
        [
            ModelStep(
                output=[function_call("transfer_to_support", {}, call_id="t1")],
                usage=Usage(requests=1, input_tokens=90, output_tokens=10, total_tokens=100),
            )
        ]
    )
    target = ScriptedModel([[assistant_message("done")]])
    support = Agent(name="support", model=target, instructions="Help.")
    desk = Agent(name="desk", model=source, handoffs=[support])
    changes = []
    plugins = [
        limit_handoffs(1),
        instruct_on(2, "Be concise."),
        Plugin(name="app.length", version="1.0", before_model=shorten),
    ]
    config = RunConfig(
        model_settings=ModelSettings(max_tokens=256),
        plugins=plugins,
        on_plugin_change=changes.append,
        tracing_disabled=True,
    )
    result = await Runner.run(desk, "help", run_config=config)
    assert result.final_output == "done"
    assert source.calls[0].model_settings.max_tokens == 256
    assert target.calls[0].system_instructions == "Help.\nBe concise."
    assert target.calls[0].model_settings.max_tokens == 64
    assert [(edit.turn, edit.plugin, edit.field) for edit in changes] == [
        (2, "demo.turn", "instructions"),
        (2, "app.length", "max_tokens"),
    ]
    print([asdict(edit) for edit in changes])

    # A version mismatch fails before the provider receives another request.
    incompatible = Plugin("example.future", "2.0", api_version=2)
    try:
        await Runner.run(desk, "help", run_config=RunConfig(plugins=[incompatible]))
    except PluginError as exc:
        assert "example.future" in str(exc) and "API 2" in str(exc)
        print(exc)
    else:
        raise AssertionError("An incompatible API was accepted")
    assert len(source.calls) == len(target.calls) == 1


if __name__ == "__main__":
    asyncio.run(main())
