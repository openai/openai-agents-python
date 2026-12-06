"""Compose the existing CLI tool with alpha's application approval boundary.

Use the existing CodexToolOptions for
executable selection, CLI/thread/turn options, output schema, on_stream, thread_id,
persist_session and image_attachments. Collect ItemCompletedEvent items in
on_stream. CodexToolResult includes the resumed ID and CLI usage.

Only register this specialist when the application permits a local CLI process.
Alpha's approval_handler must also approve each invocation. Images are denied
unless the application supplies an image_attachments reference mapping. CLI
sandbox/approval options describe the child process and do not authorize the
parent to read images. Never populate that mapping from model-supplied paths.
"""

import json
from typing import Any
from uuid import uuid4

from openai_agents.classic import RunConfig
from openai_agents.classic.extensions.experimental.codex import CodexToolOptions, codex_tool
from openai_agents.classic.tool_context import ToolContext
from openai_agents.codex import FunctionTool


def cli_specialist(options: CodexToolOptions) -> FunctionTool:
    """Adapt the official CLI tool without invoking a Classic Runner.

    This recipe has no Classic run context. Select enabled tools in the app and
    use explicit thread IDs or persist_session instead of run-context thread IDs.
    """
    if options.is_enabled is not True or options.use_run_context_thread_id:
        raise ValueError("Select enabled CLI tools and explicit thread IDs in the application")
    delegate = codex_tool(options)

    async def invoke(arguments: dict[str, Any]) -> str:
        encoded = json.dumps(arguments)
        context = ToolContext(
            context=None,
            tool_name=delegate.name,
            tool_call_id=uuid4().hex,
            tool_arguments=encoded,
            run_config=RunConfig(tracing_disabled=True),
        )
        return str(await delegate.on_invoke_tool(context, encoded))

    return FunctionTool(
        name=delegate.name,
        description=delegate.description,
        parameters=delegate.params_json_schema,
        handler=invoke,
        needs_approval=True,
    )
