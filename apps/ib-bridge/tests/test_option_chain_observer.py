import asyncio
import logging

import pytest
from ib_async import IB, Contract

from app.core.config import Settings
from app.core.errors import TradingConnectionError
from app.services.option_chain_observer import OptionChainObserver


class Client:
    def __init__(self, mode='success'):
        self._settings = Settings(env='test', ib_request_timeout_seconds=.02)
        self._session_generation = 1
        self.ib = IB()
        self.mode = mode
        self.next_id = 45
        self.ib.client.getReqId = lambda: self.next_id
        self.ib.client.reqSecDefOptParams = self.request

    def is_connected(self): return True

    def request(self, req_id, _symbol, _venue, _sec_type, con_id):
        if self.mode == 'timeout':
            return
        if self.mode == 'error':
            self.ib.errorEvent.emit(req_id, 200, 'PRIVATE_CANARY', None)
        if self.mode == 'wrong':
            con_id += 1
        strikes = [float('nan')] if self.mode == 'invalid' else [1.0, 2.0]
        self.ib.wrapper.securityDefinitionOptionParameter(req_id, 'SMART', con_id, 'ABC', '100', ['20271217'], strikes)
        self.ib.wrapper.securityDefinitionOptionParameterEnd(req_id)


def underlying(): return Contract(conId=123, symbol='ABC', secType='STK')


async def test_owned_callbacks_are_bounded_and_unrelated_are_forwarded():
    client = Client()
    observer = OptionChainObserver(client)
    values = await observer.observe(underlying(), '', 1)
    assert len(values) == 1 and values[0].underlyingConId == '123'
    assert 45 not in client.ib.wrapper._futures and 45 not in client.ib.wrapper._results
    future = client.ib.wrapper.startReq(46)
    client.ib.wrapper.securityDefinitionOptionParameter(46, 'NYSE', 999, 'X', '1', [], [])
    client.ib.wrapper.securityDefinitionOptionParameterEnd(46)
    assert (await future)[0].underlyingConId == 999


async def test_zero_is_a_valid_option_chain_request_identity():
    client = Client()
    client.next_id = 0
    observer = OptionChainObserver(client)

    values = await observer.observe(underlying(), '', 1)

    assert len(values) == 1
    assert observer.owned[0] is None
    assert 0 not in client.ib.wrapper._futures and 0 not in client.ib.wrapper._results


@pytest.mark.parametrize('mode', ['wrong', 'invalid', 'error'])
async def test_invalid_rows_or_broker_error_fail_closed(mode):
    client = Client(mode)
    observer = OptionChainObserver(client)
    with pytest.raises(TradingConnectionError) as exc:
        await observer.observe(underlying(), '', 1)
    assert 'PRIVATE_CANARY' not in str(exc.value)
    assert 45 not in client.ib.wrapper._futures


def option_chain_frame(req_id, con_id, strike):
    return ['75', str(req_id), 'SMART', str(con_id), 'ABC', '100', '1', '20271217',
            '2', str(strike), '2']


async def test_real_decoder_failure_after_valid_row_fails_even_if_end_follows(caplog):
    client = Client('timeout')
    observer = OptionChainObserver(client)
    decoder = client.ib.client.decoder

    def request(req_id, _symbol, _venue, _sec_type, con_id):
        decoder.interpret(option_chain_frame(req_id, con_id, 1.0))
        decoder.interpret(option_chain_frame(req_id, con_id, 'PRIVATE_OPTION_CHAIN_CANARY'))
        decoder.interpret(['76', str(req_id)])

    client.ib.client.reqSecDefOptParams = request
    with caplog.at_level(logging.ERROR, logger='ib_async.Decoder'):
        with pytest.raises(TradingConnectionError):
            await observer.observe(underlying(), '', 1)

    assert observer.owned[45] is None
    assert 45 not in client.ib.wrapper._futures
    assert 'PRIVATE_OPTION_CHAIN_CANARY' not in caplog.text


async def test_decoder_guard_forwards_unowned_option_chain_rows():
    client = Client('timeout')
    OptionChainObserver(client)
    future = client.ib.wrapper.startReq(46)
    decoder = client.ib.client.decoder
    decoder.interpret(option_chain_frame(46, 123, 1.0))
    decoder.interpret(['76', '46'])
    result = await future
    assert len(result) == 1 and result[0].underlyingConId == '123'


async def test_timeout_tombstones_late_callbacks_and_reused_id():
    client = Client('timeout')
    observer = OptionChainObserver(client)
    with pytest.raises(TradingConnectionError):
        await observer.observe(underlying(), '', 1)
    foreign = client.ib.wrapper.startReq(45)
    client.ib.wrapper.securityDefinitionOptionParameter(45, 'SMART', 123, 'X', '1', [], [])
    client.ib.wrapper.securityDefinitionOptionParameterEnd(45)
    assert not foreign.done()
    client.ib.wrapper._endReq(45)
    client._session_generation += 1
    with pytest.raises(TradingConnectionError, match='reused'):
        await observer.observe(underlying(), '', 2)


async def test_cancellation_retires_only_owned_future():
    client = Client('timeout')
    observer = OptionChainObserver(client)
    task = asyncio.create_task(observer.observe(underlying(), '', 1))
    while 45 not in observer.owned:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert 45 not in client.ib.wrapper._futures and observer.owned[45] is None


async def test_foreign_future_is_never_overwritten():
    client = Client()
    observer = OptionChainObserver(client)
    future = client.ib.wrapper.startReq(45)
    with pytest.raises(TradingConnectionError, match='reused'):
        await observer.observe(underlying(), '', 1)
    assert client.ib.wrapper._futures[45] is future and not future.done()
    client.ib.wrapper._endReq(45)


async def test_replaced_future_is_not_completed_by_end():
    client = Client('timeout')
    observer = OptionChainObserver(client)
    task = asyncio.create_task(observer.observe(underlying(), '', 1))
    while 45 not in observer.owned:
        await asyncio.sleep(0)
    original = client.ib.wrapper._futures[45]
    foreign = asyncio.get_running_loop().create_future()
    client.ib.wrapper._futures[45] = foreign
    client.ib.wrapper.securityDefinitionOptionParameterEnd(45)
    with pytest.raises(TradingConnectionError):
        await task
    assert not foreign.done()
    original.cancel()
    client.ib.wrapper._endReq(45)


async def test_lock_and_session_changes_fail_before_request():
    client = Client()
    observer = OptionChainObserver(client)
    await observer.lock.acquire()
    try:
        with pytest.raises(TradingConnectionError, match='queue timed out'):
            await observer.observe(underlying(), '', 1)
    finally:
        observer.lock.release()
    client._session_generation += 1
    with pytest.raises(TradingConnectionError, match='session'):
        await observer.observe(underlying(), '', 1)
    assert not observer.owned


async def test_synchronous_failure_is_redacted_without_exception_context():
    client = Client()
    observer = OptionChainObserver(client)
    def fail(*_): raise RuntimeError('PRIVATE_BROKER_CANARY')
    client.ib.client.reqSecDefOptParams = fail
    with pytest.raises(TradingConnectionError) as captured:
        await observer.observe(underlying(), '', 1)
    assert 'PRIVATE_BROKER_CANARY' not in str(captured.value)
    assert captured.value.__context__ is None
    assert 45 not in client.ib.wrapper._futures


async def test_replacing_broker_client_prevents_observation():
    client = Client()
    observer = OptionChainObserver(client)
    client.ib = IB()
    with pytest.raises(TradingConnectionError, match='callbacks changed'):
        await observer.observe(underlying(), '', 1)
    assert not observer.owned
