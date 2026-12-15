import asyncio

from a2a.types import Message, TaskState

from .connection import warehouse


async def main() -> None:
    client = warehouse()
    replies = await asyncio.gather(
        client.send_message("blue mugs"),
        client.send_message("closed site"),
    )
    for reply in replies:
        if isinstance(reply, Message):
            print("Blue mugs:", reply.parts[0].text)
        else:
            # A failed remote task is a valid response.
            print("Other site:", TaskState.Name(reply.status.state))


if __name__ == "__main__":
    asyncio.run(main())
