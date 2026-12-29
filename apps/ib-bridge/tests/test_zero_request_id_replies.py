"""Replies to request ID 0 pass the protobuf validators.

ib_async hands out request IDs from the broker's nextValidId, which can be
0, and #890 made the request side accept 0. These tests build the reply
protos through the real decoder dispatch table so the validators see what
TWS sends.
"""

import pytest
from ib_async import IB

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient, _NewsArticleDecoderGuard, _valid_symbol_samples_proto
from app.services.option_chain_observer import _valid_option_chain_proto
from app.services.risk_open_order_cache_guard import RiskOpenOrderCacheDecoderGuard
from app.services.risk_pnl_cache_guard import RiskPnLCacheDecoderGuard


def proto_for(message_id):
    return IB().client.decoder._protoDispatch[message_id].protoClass()


@pytest.mark.parametrize("req_id", [0, 1])
def test_symbol_samples_reply_to_request_zero_is_valid(req_id):
    proto = proto_for(79)
    proto.reqId = req_id
    assert _valid_symbol_samples_proto(proto)


@pytest.mark.parametrize("req_id", [0, 1])
def test_news_article_reply_to_request_zero_is_valid(req_id):
    proto = proto_for(83)
    proto.reqId = req_id
    proto.articleType = 0
    proto.articleText = "text"
    assert _NewsArticleDecoderGuard._valid(proto)


@pytest.mark.parametrize("req_id", [0, 1])
def test_option_chain_reply_to_request_zero_is_valid(req_id):
    proto = proto_for(75)
    proto.reqId = req_id
    assert _valid_option_chain_proto(proto)


@pytest.mark.parametrize("message_id", [94, 95])
def test_pnl_reply_to_request_zero_keeps_the_cache_healthy(message_id):
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    order_guard = RiskOpenOrderCacheDecoderGuard(client, broker, generation=1)
    pnl_guard = RiskPnLCacheDecoderGuard(client, broker, generation=1)
    decoder = broker.client.decoder
    proto = decoder._protoDispatch[message_id].protoClass()
    proto.reqId = 0
    proto.dailyPnL = 1.25
    proto.unrealizedPnL = 2.5
    proto.realizedPnL = 3.75
    if message_id == 95:
        proto.position = "1"
        proto.value = 10.0
    decoder.processProtoBuf(message_id, proto.SerializeToString())

    assert pnl_guard.protobuf_guard.failed is False
    pnl_guard.restore()
    order_guard.restore()


@pytest.mark.parametrize("req_id", [-1, 2_147_483_647])
def test_out_of_range_request_ids_are_still_rejected(req_id):
    for message_id, validator in ((79, _valid_symbol_samples_proto), (75, _valid_option_chain_proto)):
        proto = proto_for(message_id)
        proto.reqId = req_id
        assert not validator(proto)
