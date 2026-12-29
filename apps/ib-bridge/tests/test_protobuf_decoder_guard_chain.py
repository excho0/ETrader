"""Session guards leave the decoder hook chains as they found them.

The IB object and its decoder live across reconnects, and every guard wraps
decoder.logger and decoder.processProtoBuf. A guard that is not the last one
installed must still take itself out of both chains on restore().
"""

from ib_async import IB

from app.core.config import Settings
from app.services.ib_client import IBGatewayClient
from app.services.protobuf_decoder_guard import ProtobufDecoderGuard
from app.services.risk_execution_cache_guard import RiskExecutionCacheDecoderGuard
from app.services.risk_market_data_decoder_guard import RiskMarketDataDecoderGuard
from app.services.risk_open_order_cache_guard import RiskOpenOrderCacheDecoderGuard
from app.services.risk_pnl_cache_guard import RiskPnLCacheDecoderGuard
from app.services.risk_position_cache_guard import RiskPositionCacheDecoderGuard


def process_depth(decoder):
    depth, node = 0, decoder.processProtoBuf
    while hasattr(node, "original_process"):
        depth, node = depth + 1, node.original_process
    return depth


def logger_depth(decoder):
    depth, node = 0, decoder.logger
    while hasattr(node, "original_logger"):
        depth, node = depth + 1, node.original_logger
    return depth


def install_session_guards(client, broker, generation):
    return [
        RiskPositionCacheDecoderGuard(client, broker, generation),
        RiskExecutionCacheDecoderGuard(client, broker, generation),
        RiskOpenOrderCacheDecoderGuard(client, broker, generation),
        RiskPnLCacheDecoderGuard(client, broker, generation),
        RiskMarketDataDecoderGuard(client, broker, generation),
    ]


def test_restoring_in_install_order_does_not_grow_the_chains():
    client = IBGatewayClient(Settings(env="test"))
    broker = IB()
    client._ib = broker
    decoder = broker.client.decoder
    original_process, original_logger = decoder.processProtoBuf, decoder.logger

    for generation in range(1, 6):
        guards = install_session_guards(client, broker, generation)
        assert process_depth(decoder) == 5
        assert logger_depth(decoder) == 5
        for guard in guards:  # the order _connect_once used
            guard.restore()

    assert decoder.processProtoBuf == original_process
    assert decoder.logger is original_logger


def test_guard_below_the_top_splices_itself_out_and_the_rest_keep_working():
    decoder = IB().client.decoder
    original_process, original_logger = decoder.processProtoBuf, decoder.logger
    seen = []
    bottom = ProtobufDecoderGuard(decoder, (94,))
    middle = ProtobufDecoderGuard(decoder, (95,))
    top = ProtobufDecoderGuard(decoder, (79,), max_payload_bytes={79: 4},
                               on_failure=lambda message_id: seen.append(message_id))

    middle.restore()

    assert process_depth(decoder) == 2 and logger_depth(decoder) == 2
    assert top.intact() and bottom.intact()
    decoder.processProtoBuf(79, b"too long")
    assert top.failed and seen == [79]

    bottom.restore()
    top.restore()
    assert decoder.processProtoBuf == original_process
    assert decoder.logger is original_logger
