import asyncio
import ast
import inspect
import textwrap
from types import SimpleNamespace

import pytest
from eventkit import Event
from ib_async import Contract, Order, OrderState
from ib_async._requests import RequestRegistry, WhatIfKey

from app.core.config import Settings
from app.core.errors import TradingConnectionError, TradingValidationError
from app.models.trading import PaperMarginPreviewRequest
from app.services.ib_client import IBGatewayClient
from app.services.trading import TradingService


def _ib_async_factory_sec_types():
    tree = ast.parse(textwrap.dedent(inspect.getsource(Contract.create)))
    factory_maps = [
        node.func.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'get'
        and isinstance(node.func.value, ast.Dict)
    ]
    assert len(factory_maps) == 1, 'ib_async Contract.create mapping changed; review Paper margin coverage'
    return sorted({
        key.value
        for key in factory_maps[0].keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value
    })


def query(**changes):
    values = dict(account='DU123', con_id=42, exchange='SMART', action='BUY', quantity=2, limit_price=10)
    values.update(changes)
    return PaperMarginPreviewRequest(**values)


class FakeWrapper:
    def __init__(self): self.requests = RequestRegistry()


class FakeWire:
    def __init__(self, owner, mode): self.owner, self.mode, self.sent = owner, mode, []
    def getReqId(self): return 100
    def placeOrder(self, req_id, contract, order):
        self.sent.append((req_id, contract, order))
        if self.mode == 'success':
            self.owner.wrapper.requests.set_result(WhatIfKey(req_id), OrderState(
                initMarginChange='12.5', maintMarginChange='9', equityWithLoanChange='-2',
                commissionAndFees=1.25, commissionCurrency='USD', warningText='estimate'))
        elif self.mode == 'error':
            self.owner.wrapper.requests.set_result(WhatIfKey(req_id), [])
            self.owner.errorEvent.emit(req_id, 123, 'sensitive broker error', None)


def client(mode='success', **overrides):
    config = dict(env='test', enable_paper_margin_preview=True, ib_target_mode='paper', ib_read_only=True,
                  ib_paper_account='DU123', allow_paper_orders=False, ib_request_timeout_seconds=0.02)
    config.update(overrides)
    result = IBGatewayClient(Settings(**config))
    ib = SimpleNamespace(wrapper=FakeWrapper(), errorEvent=Event(), isConnected=lambda: True,
                         managedAccounts=lambda: ['DU123'])
    ib.client = FakeWire(ib, mode)
    result._ib, result._connected_mode, result._session_generation = ib, 'paper', 1
    async def discover(_):
        return [SimpleNamespace(contract=Contract(conId=42, secType='STK', symbol='ABC', currency='USD'),
                                validExchanges='SMART,NYSE', orderTypes='LMT,MKT')]
    result.discover_contracts = discover
    return result


async def test_wire_only_sends_exact_paper_whatif_not_executable_order():
    broker = client()
    contract, state = await broker.paper_margin_preview(query())
    assert state.initMarginChange == '12.5' and contract.conId == 42
    assert len(broker._ib.client.sent) == 1
    _, sent_contract, sent = broker._ib.client.sent[0]
    assert sent.whatIf is True and sent.transmit is True and sent.account == 'DU123'
    assert sent.orderType == 'LMT' and sent.tif == 'DAY' and sent_contract.exchange == 'SMART'
    assert broker._settings.ib_read_only and not broker._settings.allow_paper_orders


@pytest.mark.parametrize('sec_type', [
    sec_type for sec_type in _ib_async_factory_sec_types()
    if sec_type not in {'BAG', 'CONTFUT', 'NEWS'}
])
async def test_paper_whatif_covers_each_ib_async_contract_factory_type(sec_type):
    broker = client()
    contract = Contract.create(secType=sec_type, conId=42, symbol='ABC', exchange='SMART', currency='USD')

    async def discover(_):
        return [SimpleNamespace(contract=contract, validExchanges='SMART', orderTypes='LMT')]

    broker.discover_contracts = discover
    resolved, state = await broker.paper_margin_preview(query())

    assert resolved.secType == contract.secType
    assert resolved.conId == 42 and state.initMarginChange == '12.5'
    assert len(broker._ib.client.sent) == 1
    _, sent_contract, sent_order = broker._ib.client.sent[0]
    assert sent_contract.secType == contract.secType and sent_contract.conId == 42
    assert sent_order.whatIf is True and sent_order.transmit is True and sent_order.account == 'DU123'


@pytest.mark.parametrize('overrides', [
    {'enable_paper_margin_preview':False}, {'ib_target_mode':'live'}, {'ib_target_mode':'auto'},
    {'ib_read_only':False}, {'allow_paper_orders':True}, {'allow_live_orders':True},
    {'ib_paper_account':None}, {'ib_paper_account':'U123'},
])
async def test_unsafe_configuration_is_rejected_before_any_wire_call(overrides):
    broker = client(**overrides)
    with pytest.raises(TradingValidationError):
        await broker.paper_margin_preview(query())
    assert broker._ib.client.sent == []


async def test_wrong_or_multiple_accounts_and_live_mode_are_rejected():
    for accounts, mode in [(['DU999'], 'paper'), (['DU123','DU999'], 'paper'), (['DU123'], 'live')]:
        broker = client()
        broker._ib.managedAccounts = lambda: accounts
        broker._connected_mode = mode
        with pytest.raises(TradingValidationError):
            await broker.paper_margin_preview(query())
        assert broker._ib.client.sent == []


async def test_managed_account_change_before_wire_rejects_without_request():
    broker = client()
    calls = 0
    def accounts():
        nonlocal calls
        calls += 1
        return ['DU123'] if calls < 3 else ['DU123', 'DU999']
    broker._ib.managedAccounts = accounts

    with pytest.raises(TradingValidationError, match='configured sole managed account'):
        await broker.paper_margin_preview(query())

    assert broker._ib.client.sent == []


async def test_managed_account_change_after_wire_discards_whatif_result():
    broker = client()
    calls = 0
    def accounts():
        nonlocal calls
        calls += 1
        return ['DU123'] if calls < 4 else ['DU123', 'DU999']
    broker._ib.managedAccounts = accounts

    with pytest.raises(TradingValidationError, match='configured sole managed account'):
        await broker.paper_margin_preview(query())

    assert len(broker._ib.client.sent) == 1
    assert broker._ib.client.sent[0][2].whatIf is True


@pytest.mark.parametrize(('security','venue','price','count'), [
    ('BAG','SMART',1,1), ('CONTFUT','SMART',1,1), ('NEWS','SMART',1,1),
    ('STK','NYSE',1,2), ('STK','OTHER',1,1),
    ('STK','SMART',0,1), ('STK','SMART',-1,1), ('STK','SMART',1,0),
])
async def test_unsupported_ambiguous_or_unverified_contracts_never_reach_wire(security, venue, price, count):
    broker = client()
    async def discover(_):
        return [SimpleNamespace(contract=Contract(conId=42, secType=security, symbol='ABC'),
                                validExchanges='SMART,NYSE', orderTypes='LMT,MKT') for _ in range(count)]
    broker.discover_contracts = discover
    with pytest.raises(TradingValidationError):
        await broker.paper_margin_preview(query(exchange=venue, limit_price=price))
    assert broker._ib.client.sent == []


async def test_broker_must_advertise_limit_order_type_before_whatif():
    broker = client()
    async def discover(_):
        return [SimpleNamespace(contract=Contract(conId=42, secType='IND', symbol='ABC'),
                                validExchanges='SMART', orderTypes='MKT,STP')]
    broker.discover_contracts = discover
    with pytest.raises(TradingValidationError, match='do not confirm LMT'):
        await broker.paper_margin_preview(query())
    assert broker._ib.client.sent == []


async def test_futures_signed_price_is_preserved():
    broker = client()
    async def discover(_):
        return [SimpleNamespace(contract=Contract(conId=42, secType='FUT', symbol='ABC'), validExchanges='SMART', orderTypes='LMT,MKT')]
    broker.discover_contracts = discover
    await broker.paper_margin_preview(query(limit_price=-5))
    assert broker._ib.client.sent[0][2].whatIf is True and broker._ib.client.sent[0][2].lmtPrice == -5


async def test_reconnect_before_send_and_missing_whatif_flag_fail_closed(monkeypatch):
    broker = client()
    async def discover(_):
        broker._session_generation += 1
        return [SimpleNamespace(contract=Contract(conId=42, secType='STK'), validExchanges='SMART', orderTypes='LMT,MKT')]
    broker.discover_contracts = discover
    with pytest.raises(TradingValidationError, match='session changed'):
        await broker.paper_margin_preview(query())
    assert broker._ib.client.sent == []
    broker = client()
    def bad_order(**kwargs):
        kwargs['whatIf'] = False
        return Order(**kwargs)
    monkeypatch.setattr('app.services.ib_client.Order', bad_order)
    with pytest.raises(TradingValidationError, match='what-if order changed'):
        await broker.paper_margin_preview(query())
    assert broker._ib.client.sent == []


async def test_correlated_error_and_timeout_do_not_return_estimates():
    broker = client('error')
    with pytest.raises(TradingConnectionError) as error:
        await broker.paper_margin_preview(query())
    assert 'sensitive broker error' not in str(error.value)
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await broker.paper_margin_preview(query())
    broker = client('timeout')
    with pytest.raises(asyncio.TimeoutError):
        await broker.paper_margin_preview(query())
    with pytest.raises(TradingConnectionError, match='reconnect'):
        await broker.paper_margin_preview(query())


async def test_service_preserves_estimate_and_does_not_claim_approval():
    service = TradingService(Settings(env='test'))
    service._client = client()
    result = await service.paper_margin_preview(query())
    assert result.initial_margin_change == '12.5' and result.commission == '1.25'
    assert result.warning == 'estimate' and 'not an executable order' in result.notice


async def test_mutated_query_is_revalidated_before_any_wire_call():
    from pydantic import ValidationError
    broker = client()
    invalid = query()
    invalid.limit_price = float('nan')
    with pytest.raises(ValidationError):
        await broker.paper_margin_preview(invalid)
    assert broker._ib.client.sent == []


async def test_session_change_after_wire_does_not_return_estimate():
    broker = client()
    original_send = broker._ib.client.placeOrder
    def send(req_id, contract, order):
        original_send(req_id, contract, order)
        broker._session_generation += 1
    broker._ib.client.placeOrder = send
    with pytest.raises(TradingValidationError, match='session changed'):
        await broker.paper_margin_preview(query())
    assert broker._ib.client.sent[0][2].whatIf is True


async def test_missing_values_and_long_warning_are_explicit():
    broker = client()
    def send(req_id, contract, order):
        broker._ib.client.sent.append((req_id, contract, order))
        broker._ib.wrapper.requests.set_result(WhatIfKey(req_id), OrderState(initMarginChange='NaN', maintMarginChange='1e308',
            equityWithLoanChange='', commissionAndFees=-1, warningText='x' * 2100))
    broker._ib.client.placeOrder = send
    service = TradingService(Settings(env='test'))
    service._client = broker
    response = await service.paper_margin_preview(query())
    assert response.initial_margin_change is None and response.maintenance_margin_change is None
    assert response.equity_with_loan_change is None and response.commission is None
    assert response.warning_truncated and len(response.warning) == 2048


def test_preview_configuration_participates_in_mcp_security_consistency():
    from app import mcp_server
    settings = mcp_server.settings.model_copy(deep=True)
    altered = settings.model_copy(update={'enable_paper_margin_preview': not settings.enable_paper_margin_preview})
    with pytest.raises(ValueError, match='security settings differ'):
        mcp_server._verify_mcp_security_settings(altered)


def test_http_preview_requires_preview_scope():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.deps import get_trading_service
    from app.api.routes.trading import router
    from app.core.config import get_settings
    from app.models.trading import PaperMarginPreviewResponse

    class FakeService:
        async def paper_margin_preview(self, request):
            return PaperMarginPreviewResponse(account=request.account, con_id=request.con_id,
                                              security_type='STK', exchange=request.exchange)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_trading_service] = lambda: FakeService()
    app.dependency_overrides[get_settings] = lambda: Settings(env='test', auth_enabled=True,
        auth_agent_token='agent-test-token', auth_execute_token='execution-test-token')
    body = query().model_dump(mode='json')
    with TestClient(app) as http:
        assert http.post('/trading/contracts/paper-margin-preview', json=body).status_code == 401
        assert http.post('/trading/contracts/paper-margin-preview', json=body,
                         headers={'Authorization':'Bearer agent-test-token'}).status_code == 200


async def test_pinned_ib_encoder_preserves_whatif_flag_without_network():
    import copy
    from ib_async import IB

    broker = client()
    encoder = IB().client
    encoder._serverVersion = 180
    encoder.isConnected = lambda: True
    messages, sent_orders = [], []
    def capture(*fields):
        messages.append(fields)
    encoder.sendMsg = capture
    def encode(req_id, contract, order):
        sent_orders.append((req_id, contract, order))
        broker._ib.wrapper.requests.set_result(WhatIfKey(req_id), OrderState(initMarginChange='12.5'))
    broker._ib.client.placeOrder = encode
    await broker.paper_margin_preview(query())
    req_id, contract, safe_order = sent_orders[0]
    assert safe_order.whatIf is True
    encoder.placeOrder(req_id, contract, safe_order)
    comparison = copy.copy(safe_order)
    comparison.whatIf = False
    encoder.placeOrder(req_id, contract, comparison)
    assert messages[0] != messages[1]


@pytest.mark.parametrize('security', ['STK', 'CASH', 'OPT', 'FUT', 'FOP', 'CFD', 'BOND', 'CMDTY', 'FUND', 'WAR', 'IOPT', 'CRYPTO', 'IND', 'EVENT', 'EC', 'NEWTYPE'])
async def test_supported_product_preview_is_still_whatif_only(security):
    broker = client()
    async def discover(_):
        return [SimpleNamespace(contract=Contract(conId=42, secType=security, symbol='ABC'), validExchanges='SMART', orderTypes='LMT,MKT')]
    broker.discover_contracts = discover
    await broker.paper_margin_preview(query())
    assert len(broker._ib.client.sent) == 1 and broker._ib.client.sent[0][2].whatIf is True


async def test_repeat_preview_is_rate_limited_per_client():
    broker = client()
    await broker.paper_margin_preview(query())
    with pytest.raises(TradingValidationError, match='rate limited'):
        await broker.paper_margin_preview(query())
    assert len(broker._ib.client.sent) == 1


def test_request_rejects_boolean_numeric_values():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        query(quantity=True)
    with pytest.raises(ValidationError):
        query(limit_price=True)


@pytest.mark.parametrize('field,value', [('account','DU999'), ('transmit',False), ('orderType','MKT')])
async def test_mutated_wire_order_is_rejected(monkeypatch, field, value):
    broker = client()
    def bad_order(**kwargs):
        kwargs[field] = value
        return Order(**kwargs)
    monkeypatch.setattr('app.services.ib_client.Order', bad_order)
    with pytest.raises(TradingValidationError, match='what-if order changed'):
        await broker.paper_margin_preview(query())
    assert broker._ib.client.sent == []


async def test_broker_replaced_during_discovery_blocks_preview_before_wire():
    broker = client()
    original = broker._ib
    replacement = client()._ib
    async def discover(_):
        broker._ib = replacement
        return [SimpleNamespace(contract=Contract(conId=42, secType='STK'), validExchanges='SMART', orderTypes='LMT,MKT')]
    broker.discover_contracts = discover
    with pytest.raises(TradingValidationError, match='session changed'):
        await broker.paper_margin_preview(query())
    assert original.client.sent == [] and replacement.client.sent == []


async def test_broker_replaced_before_wire_keeps_request_owned_by_original(monkeypatch):
    broker = client()
    original = broker._ib
    replacement = client()._ib
    open_request = RequestRegistry.open
    def swapped(registry, *args, **kwargs):
        result = open_request(registry, *args, **kwargs)
        broker._ib = replacement
        return result
    monkeypatch.setattr(RequestRegistry, 'open', swapped)
    with pytest.raises(TradingValidationError, match='binding, contract or what-if order changed'):
        await broker.paper_margin_preview(query())
    assert original.client.sent == [] and replacement.client.sent == []
    assert len(original.errorEvent) == len(replacement.errorEvent) == 0


async def test_broker_replaced_after_wire_discards_estimate_and_detaches_listener():
    broker = client()
    original = broker._ib
    replacement = client()._ib
    send = original.client.placeOrder
    def swapped(*args):
        send(*args)
        broker._ib = replacement
    original.client.placeOrder = swapped
    with pytest.raises(TradingValidationError, match='session changed'):
        await broker.paper_margin_preview(query())
    assert len(original.client.sent) == 1 and original.client.sent[0][2].whatIf is True
    assert replacement.client.sent == [] and len(original.errorEvent) == len(replacement.errorEvent) == 0
    assert broker._paper_whatif_poisoned_generation == 1


async def test_cancellation_after_broker_replacement_cleans_original_listener():
    broker = client('timeout')
    broker._settings.ib_request_timeout_seconds = 1
    original = broker._ib
    task = asyncio.create_task(broker.paper_margin_preview(query()))
    await asyncio.sleep(0)
    assert len(original.errorEvent) == 1
    broker._ib = client()._ib
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(original.errorEvent) == len(broker._ib.errorEvent) == 0
    assert broker._paper_whatif_poisoned_generation == 1


@pytest.mark.parametrize('bad_id', [True, 1.0])
async def test_preview_rejects_coerced_broker_contract_id(bad_id):
    broker = client()
    async def discover(_):
        return [SimpleNamespace(contract=Contract(conId=bad_id, secType='STK'), validExchanges='SMART', orderTypes='LMT,MKT')]
    broker.discover_contracts = discover
    with pytest.raises(TradingValidationError, match='exactly one'):
        await broker.paper_margin_preview(query(con_id=1))
    assert broker._ib.client.sent == []
