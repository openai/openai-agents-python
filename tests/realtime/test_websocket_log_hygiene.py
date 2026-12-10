import logging
from unittest.mock import AsyncMock, patch

import pytest

from agents.realtime.openai_realtime import OpenAIRealtimeSIPModel, OpenAIRealtimeWebSocketModel


@pytest.mark.asyncio
@pytest.mark.parametrize("model_type", [OpenAIRealtimeWebSocketModel, OpenAIRealtimeSIPModel])
@pytest.mark.parametrize("transport_config", [None, {"ping_interval": None}])
async def test_realtime_transport_suppresses_sensitive_debug_records(
    model_type, transport_config, caplog
):
    async def connect(url, **kwargs):
        transport_logger = kwargs["logger"]
        transport_logger.debug("synthetic handshake data")
        transport_logger.warning("connection diagnostic")
        return AsyncMock()

    with caplog.at_level(logging.DEBUG, logger="websockets.client"):
        with patch("websockets.connect", side_effect=connect):
            await model_type()._create_websocket_connection(
                "wss://example.invalid/realtime", {}, transport_config
            )

    assert "synthetic handshake data" not in caplog.text
    assert "connection diagnostic" in caplog.text
