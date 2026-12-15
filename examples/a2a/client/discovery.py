import asyncio

from a2a.types import Message

from agents.extensions.a2a import A2AClient

from .connection import BASE_URL, warehouse


async def main() -> None:
    card = await warehouse().discover()
    if any(skill.id == "stock" for skill in card.skills):
        # Keep the RPC destination in trusted application configuration.
        client = A2AClient(rpc_url=f"{BASE_URL}/rpc", card=card)
        reply = await client.send_message("green mugs")
        if isinstance(reply, Message):
            print("Green mugs:", reply.parts[0].text)


if __name__ == "__main__":
    asyncio.run(main())
