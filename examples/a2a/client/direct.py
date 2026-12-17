import asyncio

from a2a.types import Message, TaskState

from .connection import warehouse


async def main() -> None:
    reply = await warehouse().send_message("blue mugs")
    if isinstance(reply, Message):
        print(reply.parts[0].text)
    else:
        print(TaskState.Name(reply.status.state))


if __name__ == "__main__":
    asyncio.run(main())
