import asyncio

from pydantic import BaseModel, Field

from agents import Agent, Runner
from agents.agent_tool_input import StructuredToolInputBuilderOptions, default_tool_input_builder

"""
This example shows structured input for agent-as-tool calls.
"""


class TranslationInput(BaseModel):
    text: str = Field(description="Text to translate.")
    source: str = Field(description="Source language code or name.")
    target: str = Field(description="Target language code or name.")


def build_translation_input(options: StructuredToolInputBuilderOptions) -> str:
    # Show which fields passed validation without printing the user's text.
    print(f"Validated translation fields: {', '.join(options['params'])}")
    return default_tool_input_builder(options)


translator = Agent(
    name="translator",
    instructions=(
        "Translate the input text into the target language. "
        "If the target is not clear, ask the user for clarification."
    ),
)

orchestrator = Agent(
    name="orchestrator",
    instructions=(
        "You are a task dispatcher. Always call the tool with sufficient input. "
        "Do not handle the translation yourself."
    ),
    tools=[
        translator.as_tool(
            tool_name="translate_text",
            tool_description=(
                "Translate text between languages. Provide text, source language, "
                "and target language."
            ),
            parameters=TranslationInput,
            input_builder=build_translation_input,
            # By default, the input schema will be included in a simpler format.
            # Set include_input_schema to true to include the full JSON Schema:
            # include_input_schema=True,
        )
    ],
)


async def main() -> None:
    query = 'Translate "Hola" from Spanish to French.'

    response1 = await Runner.run(translator, query)
    print(f"Translator agent direct run: {response1.final_output}")

    response2 = await Runner.run(orchestrator, query)
    print(f"Translator agent as tool: {response2.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
