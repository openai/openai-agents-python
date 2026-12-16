import asyncio

from .connection import warehouse


async def main() -> None:
    client = warehouse()
    first = await client.send_message("blue mugs")
    if first.context_id:
        second = await client.send_message("green mugs", context_id=first.context_id)
        print("Same conversation:", first.context_id == second.context_id)


if __name__ == "__main__":
    asyncio.run(main())
