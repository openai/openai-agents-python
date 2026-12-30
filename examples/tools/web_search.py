import asyncio

from openai.types.responses import ResponseFunctionWebSearch

from agents import Agent, Runner, ToolCallItem, WebSearchTool, trace


async def main():
    agent = Agent(
        name="Web searcher",
        instructions="You are a helpful agent.",
        tools=[WebSearchTool(user_location={"type": "approximate", "city": "New York"})],
    )

    with trace("Web search example"):
        result = await Runner.run(
            agent,
            "search the web for 'local sports news' and give me 1 interesting update in a sentence.",
        )
        statuses = [
            item.raw_item.status
            for item in result.new_items
            if isinstance(item, ToolCallItem)
            and isinstance(item.raw_item, ResponseFunctionWebSearch)
        ]
        print(f"Web search calls: {', '.join(statuses) or 'none'}")
        print(result.final_output)
        # The New York Giants are reportedly pursuing quarterback Aaron Rodgers after his ...


if __name__ == "__main__":
    asyncio.run(main())
