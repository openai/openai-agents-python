import asyncio

import httpx2
from a2a.types import Message

from agents.extensions.a2a import A2AClient, A2AError

from .connection import BASE_URL


async def main() -> None:
    url = f"{BASE_URL}/private/rpc"
    card = f"{BASE_URL}/private/card"
    try:
        await A2AClient(rpc_url=url, card_url=card).discover()
    except A2AError as error:
        if error.reason != "authorization":
            raise
        print("Anonymous discovery denied")

    async with (
        httpx2.AsyncClient(headers={"X-Demo-Role": "card-reader"}, trust_env=False) as cards,
        httpx2.AsyncClient(headers={"X-Demo-Role": "stock-reader"}, trust_env=False) as rpc,
    ):
        client = A2AClient(rpc_url=url, card_url=card, card_http_client=cards, http_client=rpc)
        reply = await client.send_message("blue mugs")
        if isinstance(reply, Message):
            print("Blue mugs:", reply.parts[0].text)


if __name__ == "__main__":
    asyncio.run(main())
