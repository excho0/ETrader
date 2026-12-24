import asyncio
import logging
from types import SimpleNamespace

import pytest
from ib_async import Contract, ContractDescription
from ib_async._requests import ReqIdKey
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.models.trading import StockSymbolSearchRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def symbol_samples_frame(req_id, *, con_id='123', type_count='1', derivative='OPT', server_version=176):
    fields = ['79', str(req_id), '1', con_id, 'ABC', 'STK', 'NYSE', 'USD', type_count]
    if type_count == '1':
        fields.append(derivative)
    if server_version >= 176:
        fields.extend(['Example issuer', 'issuer-1'])
    return fields


def process_symbol_samples(decoder, req_id, *, con_id='123', derivative='OPT', malformed=False,
                           description_count=1, canary_text=None):
    proto_class = decoder._protoDispatch[79].protoClass
    message = proto_class(reqId=req_id)
    for index in range(description_count):
        description = message.contractDescriptions.add()
        description.contract.conId = int(con_id) + index
        description.contract.symbol = 'ABC'
        description.contract.secType = '' if malformed else 'STK'
        description.contract.primaryExch = 'NYSE'
        description.contract.currency = 'USD'
        description.contract.description = canary_text or 'Example issuer'
        description.contract.issuerId = 'issuer-1'
        description.derivativeSecTypes.append(derivative)
    decoder.processProtoBuf(79, message.SerializeToString())


def descriptions(count):
    return [ContractDescription(contract=Contract(conId=i + 1, symbol='ABC', secType='STK',
             primaryExchange='NYSE', currency='USD', description='Example', issuerId='issuer'),
             derivativeSecTypes=['OPT', 'WAR']) for i in range(count)]


@pytest.mark.asyncio
async def test_stock_search_returns_identity_and_explicit_truncation():
    service = TradingService(Settings(env='test'))
    async def search(pattern):
        assert pattern == 'Acme'
        return descriptions(16)
    service._client = SimpleNamespace(search_stock_symbols=search)
    result = await service.search_stock_symbols(StockSymbolSearchRequest(pattern=' Acme ', limit=2))
    assert result.broker_returned_count == 16 and len(result.matches) == 2
    assert result.truncated_by_limit and result.broker_may_have_more
    assert result.matches[0].con_id == 1 and result.matches[0].derivative_sec_types == ['OPT', 'WAR']
    assert 'not a complete securities catalog' in result.notice


@pytest.mark.asyncio
async def test_stock_search_preserves_other_broker_security_types():
    service = TradingService(Settings(env='test'))

    async def search(_pattern):
        contract = Contract(conId=123, symbol='ABC.IND', secType='IND')
        return [ContractDescription(contract=contract, derivativeSecTypes=[])]

    service._client = SimpleNamespace(search_stock_symbols=search)
    result = await service.search_stock_symbols(StockSymbolSearchRequest(pattern='ABC'))

    assert result.matches[0].sec_type == 'IND'
    assert 'other security types' in result.notice


@pytest.mark.asyncio
async def test_stock_search_paces_requests_and_distinguishes_timeout_from_empty():
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.02))
    calls = []
    ids = iter([101, 102])
    async def connected(): pass
    def matching(req_id, pattern):
        calls.append(asyncio.get_running_loop().time())
        if req_id == 101:
            client.ib.wrapper.symbolSamples(req_id, [])
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: next(ids)
    client.ib.client.reqMatchingSymbols = matching
    first, second = await asyncio.gather(client.search_stock_symbols('A'), client.search_stock_symbols('B'),
                                          return_exceptions=True)
    assert first == [] and isinstance(second, TradingConnectionError)
    assert calls[1] - calls[0] >= 1.0
    assert client.ib.wrapper.requests.get(ReqIdKey(101)) is None
    assert not client.ib.wrapper.requests.answering(ReqIdKey(101))
    assert client.ib.wrapper.requests.answering(ReqIdKey(102))


def test_stock_search_rejects_empty_and_control_characters():
    with pytest.raises(ValidationError):
        StockSymbolSearchRequest(pattern='  ')
    with pytest.raises(ValidationError):
        StockSymbolSearchRequest(pattern='A\nB')
    with pytest.raises(ValidationError):
        StockSymbolSearchRequest(pattern='A', limit=17)


@pytest.mark.asyncio
async def test_stock_search_rejects_changed_session():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    def matching(req_id, pattern):
        client._session_generation += 1
        client.ib.wrapper.symbolSamples(req_id, [])
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    client.ib.client.reqMatchingSymbols = matching
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.search_stock_symbols('ABC')


@pytest.mark.parametrize('timeout', [0, -1, float('inf'), float('nan'), 301, True, '30'])
async def test_search_rejects_invalid_timeout_before_connecting(timeout):
    from unittest.mock import AsyncMock
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test').model_copy(update={'ib_request_timeout_seconds': timeout}))
    client.ensure_connected = AsyncMock()
    with pytest.raises(TradingValidationError, match='finite timeout'):
        await client.search_stock_symbols('ABC')
    client.ensure_connected.assert_not_awaited()


async def test_search_deadline_is_bounded_and_private_errors_are_withheld():
    from unittest.mock import AsyncMock
    import traceback
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.02))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    ids = iter([101, 102])
    client.ib.client.getReqId = lambda: next(ids)
    client.ib.client.reqMatchingSymbols = lambda *_: None
    with pytest.raises(TradingConnectionError, match='timed out'):
        await client.search_stock_symbols('ABC')
    client._last_symbol_search_at = None
    def fail(*_): raise RuntimeError('PRIVATE_SEARCH_CANARY')
    client.ib.client.reqMatchingSymbols = fail
    with pytest.raises(TradingConnectionError, match='failed') as error:
        await client.search_stock_symbols('ABC')
    assert 'PRIVATE_SEARCH_CANARY' not in ''.join(traceback.format_exception(error.value))
    assert error.value.__context__ is None


async def test_late_result_cleanup_and_foreign_collision():
    from unittest.mock import AsyncMock
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.02))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    client.ib.client.reqMatchingSymbols = lambda *_: None
    with pytest.raises(TradingConnectionError, match='timed out'):
        await client.search_stock_symbols('ABC')
    client.ib.wrapper.symbolSamples(101, [])
    client._last_symbol_search_at = None
    client.ib.client.getReqId = lambda: 102
    client.ib.client.reqMatchingSymbols = lambda req_id, _: client.ib.wrapper.symbolSamples(req_id, [])
    assert await client.search_stock_symbols('ABC') == []
    assert client.ib.wrapper.requests.get(ReqIdKey(101)) is None
    assert not client.ib.wrapper.requests.answering(ReqIdKey(101))
    assert not client.ib.wrapper.requests.answering(ReqIdKey(102))
    client._last_symbol_search_at = None
    client.ib.client.getReqId = lambda: 103
    foreign = client.ib.wrapper.requests.open(ReqIdKey(103)).future
    with pytest.raises(TradingConnectionError, match='identity'):
        await client.search_stock_symbols('ABC')
    assert client.ib.wrapper.requests.get(ReqIdKey(103)).future is foreign


def test_search_endpoint_requires_read_access():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    service = TradingService(Settings(env='test'))
    async def search(_): return descriptions(1)
    service._client = SimpleNamespace(search_stock_symbols=search)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(_env_file=None, env='test', auth_enabled=True,
                                                               auth_agent_token='read-only-test-token')
    with TestClient(app) as http:
        assert http.post('/trading/contracts/stock-symbol-search', json={'pattern': 'ABC'}).status_code == 401
        response = http.post('/trading/contracts/stock-symbol-search', json={'pattern': 'ABC'},
                             headers={'Authorization': 'Bearer read-only-test-token'})
    assert response.status_code == 200 and response.json()['matches'][0]['con_id'] == 1


async def test_pending_and_lifetime_request_limits_fail_closed():
    from unittest.mock import AsyncMock
    client = IBGatewayClient(Settings(env='test'))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    client._symbol_search_generation = client._session_generation
    for req_id in range(1, 65):
        key = ReqIdKey(req_id)
        request = client.ib.wrapper.requests.open(key)
        client._symbol_search_pending[req_id] = (request.future, key)
    with pytest.raises(TradingConnectionError, match='pending limit'):
        await client.search_stock_symbols('ABC')
    client._symbol_search_pending.clear()
    client._symbol_search_used_ids = set(range(1, 4097))
    with pytest.raises(TradingConnectionError, match='pending limit'):
        await client.search_stock_symbols('ABC')


async def test_used_request_identity_cannot_be_reused_in_same_session():
    from unittest.mock import AsyncMock
    client = IBGatewayClient(Settings(env='test'))
    client.ensure_connected = AsyncMock()
    client.is_connected = lambda: True
    client._symbol_search_generation = client._session_generation
    client._symbol_search_used_ids.add(101)
    client.ib.client.getReqId = lambda: 101
    with pytest.raises(TradingConnectionError, match='identity'):
        await client.search_stock_symbols('ABC')


async def test_zero_is_a_valid_stock_search_request_identity():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 0
    client.ib.client.reqMatchingSymbols = lambda req_id, _: client.ib.wrapper.symbolSamples(req_id, [])

    assert await client.search_stock_symbols('ABC') == []
    assert 0 in client._symbol_search_used_ids
    assert not client.ib.wrapper.requests.get(ReqIdKey(0))


async def test_search_rejects_broker_replacement_during_response():
    from ib_async import IB
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    broker = client.ib
    broker.client.getReqId = lambda: 101
    def matching(req_id, _pattern):
        client._ib = IB()
        broker.wrapper.symbolSamples(req_id, [])
    broker.client.reqMatchingSymbols = matching
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.search_stock_symbols('ABC')
    with pytest.raises(TradingValidationError, match='client changed'):
        await client.search_stock_symbols('ABC')


async def test_used_search_id_remains_reserved_after_reconnect():
    from app.core.errors import TradingConnectionError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    client.ib.client.reqMatchingSymbols = lambda req_id, _: client.ib.wrapper.symbolSamples(req_id, [])
    assert await client.search_stock_symbols('ABC') == []
    client._session_generation += 1
    client._last_symbol_search_at = None
    with pytest.raises(TradingConnectionError, match='request identity'):
        await client.search_stock_symbols('ABC')


async def test_late_search_callback_cannot_complete_foreign_future_after_reconnect():
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    client.ib.client.reqMatchingSymbols = lambda req_id, _: client.ib.wrapper.symbolSamples(req_id, [])
    assert await client.search_stock_symbols('ABC') == []
    client._session_generation += 1
    foreign = client.ib.wrapper.requests.open(ReqIdKey(101)).future
    client.ib.wrapper.symbolSamples(101, [])
    assert not foreign.done()
    assert client.ib.wrapper.requests.get(ReqIdKey(101)).future is foreign
    client.ib.wrapper.requests.cancel(ReqIdKey(101), 'test cleanup', sent=False)


async def test_real_decoder_bounds_symbol_sample_frames_and_preserves_valid_rows():
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.03))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.decoder.serverVersion = 176
    client.ib.client.getReqId = lambda: 101
    decoder = client.ib.client.decoder
    client.ib.client.reqMatchingSymbols = lambda req_id, _: process_symbol_samples(decoder, req_id)

    rows = await client.search_stock_symbols('ABC')
    assert len(rows) == 1
    assert rows[0].contract.conId == 123
    assert rows[0].contract.description == 'Example issuer'
    assert rows[0].derivativeSecTypes == ['OPT']

    foreign = client.ib.wrapper.requests.open(ReqIdKey(102)).future
    process_symbol_samples(decoder, 102, con_id='456', derivative='WAR')
    assert (await foreign)[0].contract.conId == 456
    assert client._symbol_search_proto_guard.intact()


async def test_real_decoder_accepts_legacy_symbol_sample_frame_shape():
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.03))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.decoder.serverVersion = 175
    client.ib.client.getReqId = lambda: 101
    decoder = client.ib.client.decoder
    client.ib.client.reqMatchingSymbols = lambda req_id, _: process_symbol_samples(decoder, req_id)

    rows = await client.search_stock_symbols('ABC')
    assert len(rows) == 1 and rows[0].contract.conId == 123


async def test_malformed_symbol_sample_decoder_cannot_return_partial_results_or_log_frame(caplog):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.03))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    decoder = client.ib.client.decoder
    decoder.serverVersion = 176

    def matching(req_id, _pattern):
        process_symbol_samples(decoder, req_id)
        process_symbol_samples(decoder, req_id, malformed=True, canary_text='PRIVATE_SYMBOL_CANARY')
        decoder.processProtoBuf(79, b'not a valid protobuf')

    client.ib.client.reqMatchingSymbols = matching
    with caplog.at_level(logging.ERROR, logger='ib_async.Decoder'):
        with pytest.raises(TradingConnectionError, match='search failed'):
            await client.search_stock_symbols('ABC')

    assert client._symbol_search_proto_guard.failed
    assert 'PRIVATE_SYMBOL_CANARY' not in caplog.text
    assert not client.ib.wrapper.requests.answering(ReqIdKey(101))


async def test_symbol_sample_description_count_is_bounded_before_sdk_allocation(caplog):
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=0.02))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    decoder = client.ib.client.decoder
    client.ib.client.reqMatchingSymbols = lambda req_id, _: process_symbol_samples(
        decoder, req_id, description_count=4097
    )

    with caplog.at_level(logging.ERROR, logger='ib_async.Decoder'):
        with pytest.raises(TradingConnectionError, match='failed'):
            await client.search_stock_symbols('ABC')

    assert client._symbol_search_proto_guard.failed
    assert 'Error handling fields' not in caplog.text


async def test_search_rejects_callback_replacement_during_request():
    from app.core.errors import TradingValidationError
    client = IBGatewayClient(Settings(env='test'))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    client.ib.client.getReqId = lambda: 101
    def matching(req_id, _pattern):
        client.ib.wrapper.symbolSamples = lambda *_: None
        client.ib.wrapper.requests.set_result(ReqIdKey(req_id), [])
    client.ib.client.reqMatchingSymbols = matching
    with pytest.raises(TradingValidationError, match='session changed'):
        await client.search_stock_symbols('ABC')


async def test_search_never_claims_broker_results_are_complete():
    service = TradingService(Settings(env='test'))
    async def search(_pattern): return descriptions(1)
    service._client = SimpleNamespace(search_stock_symbols=search)
    result = await service.search_stock_symbols(StockSymbolSearchRequest(pattern='ABC'))
    assert result.broker_returned_count == 1 and result.broker_may_have_more
    assert 'at most 16' not in result.notice


async def test_reconnect_retires_owned_timed_out_future_and_discards_late_reply():
    from app.core.errors import TradingConnectionError
    client = IBGatewayClient(Settings(env='test', ib_request_timeout_seconds=.02))
    async def connected(): pass
    client.ensure_connected = connected
    client.is_connected = lambda: True
    ids = iter([101, 102])
    client.ib.client.getReqId = lambda: next(ids)
    client.ib.client.reqMatchingSymbols = lambda *_: None
    with pytest.raises(TradingConnectionError, match='timed out'):
        await client.search_stock_symbols('ABC')
    assert client.ib.wrapper.requests.answering(ReqIdKey(101))
    client._session_generation += 1
    client._last_symbol_search_at = None
    client.ib.client.reqMatchingSymbols = lambda req_id, _: client.ib.wrapper.symbolSamples(req_id, [])
    assert await client.search_stock_symbols('ABC') == []
    assert client.ib.wrapper.requests.get(ReqIdKey(101)) is None
    assert client.ib.wrapper.requests.answering(ReqIdKey(101))
    foreign = client.ib.wrapper.requests.open(ReqIdKey(101)).future
    client.ib.wrapper.symbolSamples(101, [])
    assert not foreign.done()
    client.ib.wrapper.requests.cancel(ReqIdKey(101), 'test cleanup', sent=False)
