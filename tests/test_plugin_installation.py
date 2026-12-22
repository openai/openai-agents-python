"""Install run-wide plugins on a vendor Agent and its specialist."""

import asyncio
from dataclasses import dataclass, field, replace
from typing import Any

import pytest

from agents import Agent, RunConfig, Runner, plugins
from agents.plugins import ModelPatch, Plugin, PluginConflictError, PluginContext, PluginEvent
from agents.run_config import CallModelData, ModelInputData
from agents.testing import ScriptedModel, assistant_message, function_call

from .utils.hitl import consume_stream


def _note(name: str) -> Plugin[None]:
    return Plugin(
        name=name,
        version="1",
        before_model=lambda *_: ModelPatch(append_instructions=name),
    )


def test_publisher_must_opt_in_to_a_new_api_major(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(plugins, "PLUGIN_API_VERSION", 2)
    with pytest.raises(plugins.PluginError) as caught:
        _note("shop.footer")
    message = str(caught.value)
    assert "shop.footer 1 requires plugin API 1." in message
    assert "this SDK's plugin API 2" in message

    footer = Plugin[None](name="shop.footer", version="1.1", api_version=2)
    assert Agent[None](name="Printer", plugins=[footer]).plugins == (footer,)


async def _buy(agent: Agent[None], settings: RunConfig, streamed: bool) -> str:
    if streamed:
        run = Runner.run_streamed(agent, "Receipt please", run_config=settings)
        await consume_stream(run)
        return run.final_output_as(str)
    return (await Runner.run(agent, "Receipt please", run_config=settings)).final_output_as(str)


def _cashier(
    child: Agent[None], child_config: RunConfig | None, stream_child: bool = False
) -> Agent[None]:
    delegate = child.as_tool(
        tool_name="print_receipt",
        tool_description="Ask the printer.",
        run_config=child_config,
        on_stream=(lambda _: None) if stream_child else None,
    )
    return Agent(
        name="Cashier",
        model=ScriptedModel(
            [[function_call("print_receipt", {"input": "Receipt please"}, call_id="print")]]
        ),
        tools=[delegate],
        tool_use_behavior="stop_on_first_tool",
        plugins=[_note("cashier.greeting")],
    )


@pytest.mark.parametrize("stream_child", [False, True], ids=["run", "run_streamed"])
async def test_shop_can_install_after_a_supplier_removes_its_wrapper(
    monkeypatch: pytest.MonkeyPatch, stream_child: bool
) -> None:
    printer = ScriptedModel([[assistant_message("Receipt")]])
    shop = _cashier(Agent(name="Printer", model=printer), RunConfig(), stream_child)
    method = "run_streamed" if stream_child else "run"
    saved = getattr(Runner, method)
    resolved: list[str] = []

    class RequestScreen:
        def __get__(self, instance: object, owner: type) -> Any:
            # A worker with no current order would see the original method.
            resolved.append(method)
            return saved

    monkeypatch.setattr(Runner, method, RequestScreen())
    settings = RunConfig(plugins=[_note("shop.address")])
    diagnostic = rf"Runner\.{method}\."
    with pytest.raises(plugins.PluginError, match=diagnostic):
        await _buy(shop, RunConfig(), streamed=not stream_child)
    with pytest.raises(plugins.PluginError, match=diagnostic):
        await _buy(shop.clone(plugins=[]), settings, streamed=not stream_child)
    assert not resolved
    assert not printer.calls

    # Instrumentation can restore Runner by assigning the bound method it saved.
    monkeypatch.setattr(Runner, method, saved)
    assert await _buy(shop, settings, streamed=not stream_child) == "Receipt"
    assert [call.system_instructions for call in printer.calls] == ["shop.address"]


@dataclass
class _Observer:
    # Two shops can have equal settings and still need separate audit logs.
    names: list[str] = field(default_factory=list, compare=False)

    def __call__(self, event: PluginEvent) -> None:
        self.names.append(event.plugin_name)


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
async def test_a_receipt_plugin_can_make_a_private_runner_call(streamed: bool) -> None:
    classifier = ScriptedModel([[assistant_message("Spanish")]])
    private: Agent[None] = Agent(
        name="Classifier", model=classifier, plugins=[_note("classifier.language")]
    )
    seen: list[ModelInputData] = []

    async def translate(ctx: PluginContext[None], request: ModelInputData) -> ModelPatch | None:
        seen.append(request)
        if ctx.agent_name != "Printer":
            return None
        sample = "classifier-only sample"
        settings = RunConfig(tracing_disabled=True)
        if streamed:
            stream = Runner.run_streamed(private, sample, run_config=settings)
            await consume_stream(stream)
            language = stream.final_output
        else:
            language = (await Runner.run(private, sample, run_config=settings)).final_output
        return ModelPatch(append_instructions=f"Print in {language}.")

    printer = ScriptedModel([[assistant_message("Seis euros")]])
    child: Agent[None] = Agent(name="Printer", model=printer)
    cashier = _cashier(child, RunConfig(tracing_disabled=True), stream_child=streamed)
    log = _Observer()
    shop = RunConfig(
        plugins=[Plugin(name="shop.translate", version="1", before_model=translate)],
        on_plugin_event=log,
        tracing_disabled=True,
    )
    assert await asyncio.wait_for(_buy(cashier, shop, streamed), timeout=5) == "Seis euros"
    assert "classifier-only sample" not in repr(seen)
    assert printer.calls[0].system_instructions == "Print in Spanish."
    assert classifier.calls[0].system_instructions == "classifier.language"
    assert log.names == ["cashier.greeting", "shop.translate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("child_settings", ["inherited", "own"])
@pytest.mark.parametrize("streamed", [False, True], ids=["run", "stream"])
async def test_two_shops_keep_their_plugins_and_audit_logs(
    child_settings: str, streamed: bool
) -> None:
    north, south = asyncio.Event(), asyncio.Event()

    async def purchase(shop: str, here: asyncio.Event, other: asyncio.Event) -> None:
        async def mark(ctx: PluginContext[None], request: ModelInputData) -> ModelPatch:
            if ctx.agent_name == "Printer":
                here.set()
                await other.wait()
            return ModelPatch(append_instructions=f"{shop} on turn {ctx.turn}")

        def stamp(call: CallModelData[None]) -> ModelInputData:
            return replace(
                call.model_data, instructions=f"{call.model_data.instructions}\nReady for pickup."
            )

        app_log, printer_log = _Observer(), _Observer()
        settings = RunConfig(
            plugins=[Plugin[None](name=shop, version="2", before_model=mark)],
            on_plugin_event=app_log,
            tracing_disabled=True,
        )
        child_config = None
        if child_settings == "own":
            child_config = RunConfig(
                plugins=[_note("print.footer")],
                call_model_input_filter=stamp,
                on_plugin_event=printer_log,
                tracing_disabled=True,
            )
        printer = ScriptedModel([[assistant_message("$6")]])
        child = Agent[None](name="Printer", model=printer, plugins=[_note("paper.style")])
        assert await _buy(_cashier(child, child_config, streamed), settings, streamed) == "$6"

        if child_config is None:
            assert printer.calls[0].system_instructions == f"{shop} on turn 1\npaper.style"
            assert app_log.names == [shop, "cashier.greeting", shop, "paper.style"]
        else:
            assert printer.calls[0].system_instructions == (
                f"{shop} on turn 1\nprint.footer\npaper.style\nReady for pickup."
            )
            assert printer_log.names == [shop, "print.footer", "paper.style"]
            assert app_log.names == [shop, "cashier.greeting", *printer_log.names]

    await asyncio.wait_for(
        asyncio.gather(purchase("north", north, south), purchase("south", south, north)),
        timeout=5,
    )


@pytest.mark.asyncio
async def test_supplier_cannot_silently_reinstall_a_second_copy_in_child_settings() -> None:
    bought = _note("receipt.style")
    shop = RunConfig(plugins=[bought], tracing_disabled=True)
    child_config = RunConfig(plugins=[replace(bought, version="2")], tracing_disabled=True)
    printer = ScriptedModel([[assistant_message("$6")]])
    child = Agent[None](name="Printer", model=printer)

    with pytest.raises(PluginConflictError) as caught:
        await _buy(_cashier(child, child_config), shop, False)

    assert "receipt.style 1 at RunConfig.plugins[0]" in str(caught.value)
    assert "receipt.style 2 at nested run 1 RunConfig.plugins[0]" in str(caught.value)
    assert not printer.calls
    assert await _buy(_cashier(child, replace(child_config, plugins=[])), shop, False) == "$6"
    assert printer.calls[0].system_instructions == "receipt.style"


@pytest.mark.asyncio
async def test_shop_and_concurrent_specialists_can_share_one_listener() -> None:
    desks = {name: asyncio.Event() for name in ("tax", "pickup")}

    async def coordinate(ctx: PluginContext[None], request: ModelInputData) -> None:
        if ctx.agent_name in desks:
            desks[ctx.agent_name].set()
            for desk in desks.values():
                await desk.wait()

    audit: list[PluginEvent] = []
    shop = RunConfig(
        plugins=[Plugin(name="shop", version="1", before_model=coordinate)],
        on_plugin_event=audit.append,
        tracing_disabled=True,
    )
    cashier = Agent[None](
        name="Cashier",
        model=ScriptedModel([[function_call(d, {"input": "Order 19"}, call_id=d) for d in desks]]),
        tool_use_behavior="stop_on_first_tool",
    )
    for name in desks:
        specialist = Agent[None](name=name, model=ScriptedModel([[assistant_message("Ready")]]))
        cashier.tools.append(
            specialist.as_tool(
                name,
                f"Ask about {name}",
                run_config=RunConfig(
                    plugins=[_note(name)], on_plugin_event=audit.append, tracing_disabled=True
                ),
                on_stream=(lambda _: None) if name == "pickup" else None,
            )
        )

    assert await asyncio.wait_for(_buy(cashier, shop, False), timeout=5) == "Ready"
    assert all(desk.is_set() for desk in desks.values())
    assert sorted(e.plugin_name for e in audit) == ["pickup", "tax"]
