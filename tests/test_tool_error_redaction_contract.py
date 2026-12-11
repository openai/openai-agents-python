from typing import Any

import pytest
from openai.types.responses import ResponseCompletedEvent, ResponseCustomToolCall
from pydantic import BaseModel

from agents import Agent, ApplyPatchTool, FunctionTool, RunConfig, RunErrorDetails, Runner, _debug
from agents.decorators import tool
from agents.editor import ApplyPatchOperation, ApplyPatchResult
from agents.exceptions import ModelBehaviorError, UserError
from agents.testing import ModelStep, ScriptedModel

from .model_test_helpers import get_response_obj
from .test_responses import get_function_tool_call, get_text_message


class _Output(BaseModel):
    value: int


class _UnusedEditor:
    async def create_file(self, operation: ApplyPatchOperation) -> ApplyPatchResult:
        pytest.fail("Invalid JSON must fail before editor invocation.")

    async def update_file(self, operation: ApplyPatchOperation) -> ApplyPatchResult:
        pytest.fail("Invalid JSON must fail before editor invocation.")

    async def delete_file(self, operation: ApplyPatchOperation) -> ApplyPatchResult:
        pytest.fail("Invalid JSON must fail before editor invocation.")


def _scenario(kind: str) -> tuple[Any, Any, type[Exception]]:
    @tool(failure_error_function=None)
    async def input_tool(value: int) -> str:
        return str(value)

    @tool(failure_error_function=None, output_type=_Output)
    async def output_tool() -> Any:
        return {"value": "ordinary synthetic value"}

    @tool(output_type=_Output, failure_error_function=lambda ctx, error: "ordinary synthetic value")
    async def typed_handler_output() -> Any:
        raise ValueError("ordinary synthetic failure")

    if kind == "typed-handler-output":
        return (
            typed_handler_output,
            get_function_tool_call(typed_handler_output.name, "{}"),
            UserError,
        )
    if kind in {"input-json", "input-shape", "input-validation"}:
        arguments = {
            "input-json": "{",
            "input-shape": "[]",
            "input-validation": '{"value":"ordinary synthetic value"}',
        }[kind]
        return input_tool, get_function_tool_call(input_tool.name, arguments), ModelBehaviorError
    if kind == "typed-output":
        return output_tool, get_function_tool_call(output_tool.name, "{}"), UserError
    if kind in {"schema-json", "schema-shape"}:

        async def schema_output(ctx: Any, arguments: str) -> Any:
            return "{" if kind == "schema-json" else []

        raw_tool = FunctionTool(
            name="schema_output",
            description="Synthetic output validation fixture.",
            params_json_schema={"type": "object", "properties": {}},
            on_invoke_tool=schema_output,
            output_json_schema={"type": "object", "properties": {}},
        )
        return raw_tool, get_function_tool_call(raw_tool.name, "{}"), UserError
    patch_tool = ApplyPatchTool(editor=_UnusedEditor())
    if kind in {"patch-function", "patch-shape"}:
        call = get_function_tool_call("apply_patch", "[]" if kind == "patch-shape" else "{")
    else:
        call = ResponseCustomToolCall(
            type="custom_tool_call", name="apply_patch", call_id="patch", input="{"
        )
    return patch_tool, call, ModelBehaviorError


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("redacted", [False, True])
@pytest.mark.parametrize(
    "kind",
    [
        "input-json",
        "input-shape",
        "input-validation",
        "typed-output",
        "typed-handler-output",
        "schema-json",
        "schema-shape",
        "patch-function",
        "patch-shape",
        "patch-custom",
    ],
)
async def test_runner_validation_error_redaction_contract(
    monkeypatch: pytest.MonkeyPatch, streamed: bool, redacted: bool, kind: str
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", redacted)
    selected_tool, call, error_type = _scenario(kind)
    # Legacy custom tool calls require exact normalized stream events.
    step = (
        ModelStep.stream(
            [
                ResponseCompletedEvent(
                    type="response.completed", response=get_response_obj([call]), sequence_number=0
                )
            ],
            output=[call],
        )
        if kind == "patch-custom" and streamed
        else ModelStep(output=[call])
    )
    agent = Agent(name="synthetic", model=ScriptedModel(steps=[step]), tools=[selected_tool])
    with pytest.raises(error_type) as caught:
        if streamed:
            result = Runner.run_streamed(
                agent, "ordinary input", run_config=RunConfig(tracing_disabled=True)
            )
            async for _ in result.stream_events():
                pass
        else:
            await Runner.run(agent, "ordinary input", run_config=RunConfig(tracing_disabled=True))
    expected_message = (
        "Invalid JSON input for tool"
        if kind.startswith("input-")
        else "returned an output that does not match"
        if kind == "typed-output"
        else "does not match its declared output schema"
        if kind == "typed-handler-output"
        else "Function tool output schema requires a JSON object"
        if kind.startswith("schema-")
        else "Apply patch arguments must be a JSON object"
        if kind == "patch-shape"
        else "Invalid apply_patch"
    )
    assert expected_message in str(caught.value)
    if redacted:
        assert caught.value.run_data is None
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
    else:
        assert isinstance(caught.value.run_data, RunErrorDetails)
        assert caught.value.run_data.input == "ordinary input"
        if kind not in {"input-shape", "schema-shape", "patch-shape"}:
            assert caught.value.__cause__ is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("custom_handler", [False, True])
async def test_handled_parse_errors_keep_existing_result_policy(custom_handler: bool) -> None:
    errors: list[Exception] = []

    def handle_error(ctx: Any, error: Exception) -> str:
        errors.append(error)
        return "Application-approved synthetic error"

    async def handler(value: int) -> str:
        return str(value)

    selected_tool = (
        tool(handler, failure_error_function=handle_error) if custom_handler else tool(handler)
    )
    model = ScriptedModel(
        steps=[[get_function_tool_call(selected_tool.name, "{")], [get_text_message("done")]]
    )
    result = await Runner.run(
        Agent(name="synthetic", model=model, tools=[selected_tool]),
        "ordinary input",
        run_config=RunConfig(tracing_disabled=True),
    )
    assert result.final_output == "done"
    outputs = [item.output for item in result.new_items if item.type == "tool_call_output_item"]
    assert outputs == [
        "Application-approved synthetic error"
        if custom_handler
        else "An error occurred while running the tool."
    ]
    if custom_handler:
        assert len(errors) == 1
        assert isinstance(errors[0], ModelBehaviorError)
        assert str(errors[0]) == f"Invalid JSON input for tool {selected_tool.name}"


@pytest.mark.parametrize("redacted", [False, True])
def test_sync_runner_preserves_validation_diagnostics_policy(
    monkeypatch: pytest.MonkeyPatch, redacted: bool
) -> None:
    monkeypatch.setattr(_debug, "DONT_LOG_TOOL_DATA", redacted)
    selected_tool, call, _ = _scenario("input-json")
    agent = Agent(name="synthetic", model=ScriptedModel(steps=[[call]]), tools=[selected_tool])
    with pytest.raises(ModelBehaviorError) as caught:
        Runner.run_sync(agent, "ordinary input", run_config=RunConfig(tracing_disabled=True))
    assert (caught.value.run_data is None) is redacted
    if redacted:
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
