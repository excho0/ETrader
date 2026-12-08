from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from ib_async import Contract, Order
from eventkit import Event

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.core.instrument_types import InstrumentType
from app.models.trading import ClosePositionRequest, OrderPreviewRequest, PositionExitOcaRequest, ReducePositionRequest
from app.services.ib_client import IBGatewayClient
from app.services.products.forex import ForexProductAdapter
from app.services.products.stocks import StockProductAdapter
from app.services.trading import TradingService


@pytest.fixture(autouse=True)
def journal_database(tmp_path):
    from app.db import database, initialize_database
    initialize_database(str(tmp_path / "journal.sqlite"))
    yield
    if not database.is_closed():
        database.close()


class FakeIB:
    def __init__(self, accounts=("DU123",)):
        self.accounts = list(accounts)
        self.connected = True
        self.sent = []
        self.trades = []
        self.orderStatusEvent = Event()

    def isConnected(self): return self.connected
    def managedAccounts(self): return self.accounts
    def openTrades(self): return self.trades
    def placeOrder(self, contract, order):
        self.sent.append((contract, order))
        return SimpleNamespace(contract=contract, order=order)


def make_client(**overrides):
    settings = dict(env="test", ib_target_mode="paper", ib_paper_account="DU123", ib_read_only=False, allow_paper_orders=True)
    settings.update(overrides)
    client = IBGatewayClient(Settings(**settings))
    client._ib = FakeIB()
    client._connected_mode = "paper"
    client._session_generation = 1
    return client


def test_requires_connected_explicit_single_account():
    client = make_client()
    binding = client._paper_order_binding()
    for accounts in ([], ["DU999"], ["DU123", "DU999"]):
        client._ib.accounts = accounts
        with pytest.raises(TradingValidationError):
            client._place_bound_paper_order(Contract(), Order(), binding)
    client._ib.accounts = ["DU123"]
    client._ib.connected = False
    with pytest.raises(TradingValidationError):
        client._place_bound_paper_order(Contract(), Order(), binding)
    assert client._ib.sent == []


def test_reconnect_and_wrong_account_fail_before_submission():
    client = make_client()
    binding = client._paper_order_binding()
    client._session_generation += 1
    with pytest.raises(TradingValidationError):
        client._place_bound_paper_order(Contract(), Order(), binding)
    binding = client._paper_order_binding()
    with pytest.raises(TradingValidationError):
        client._place_bound_paper_order(Contract(), Order(account="DU999"), binding)
    assert client._ib.sent == []


@pytest.mark.parametrize("settings", [dict(ib_paper_account=None), dict(ib_target_mode="auto"), dict(ib_target_mode="live"),
                                      dict(ib_read_only=True), dict(allow_paper_orders=False)])
def test_unsupported_settings_fail_closed(settings):
    with pytest.raises(TradingValidationError):
        make_client(**settings)._paper_order_binding()


async def test_reconnect_during_contract_qualification_is_blocked(monkeypatch):
    client = make_client()
    async def qualification(adapter, bound_client, spec):
        bound_client._session_generation += 1
        return Contract(conId=1, secType="STK", symbol="AAPL")
    monkeypatch.setattr(StockProductAdapter, "qualify_contract", qualification)
    with pytest.raises(TradingValidationError):
        await client.place_order(instrument_type=InstrumentType.STOCK, symbol="AAPL", action="BUY", quantity=1,
                                 exchange="SMART", currency="USD", primary_exchange=None, order_type="LMT",
                                 limit_price=1, stop_price=None, time_in_force="DAY", expected_binding=(1, "DU123"), expected_con_id=1, broker_reference="ETtest", account_observed_at=datetime.now(UTC))
    assert client._ib.sent == []


async def test_changed_contract_during_qualification_is_blocked(monkeypatch):
    client = make_client()
    async def qualification(adapter, bound_client, spec):
        return Contract(conId=2, secType="STK", symbol="AAPL")
    monkeypatch.setattr(StockProductAdapter, "qualify_contract", qualification)
    with pytest.raises(TradingValidationError, match="differs from the risk-checked contract"):
        await client.place_order(instrument_type=InstrumentType.STOCK, symbol="AAPL", action="BUY", quantity=1,
                                 exchange="SMART", currency="USD", primary_exchange=None, order_type="LMT",
                                 limit_price=1, stop_price=None, time_in_force="DAY", expected_binding=(1, "DU123"),
                                 expected_con_id=1, broker_reference="ETtest", account_observed_at=datetime.now(UTC))
    assert client._ib.sent == []


@pytest.mark.parametrize("instrument,adapter", [(InstrumentType.STOCK, StockProductAdapter),
                                                 (InstrumentType.FOREX, ForexProductAdapter)])
async def test_order_bound_to_exact_account(monkeypatch, instrument, adapter):
    client = make_client()
    async def qualification(adapter, bound_client, spec):
        return Contract(conId=1, secType="STK" if instrument == InstrumentType.STOCK else "CASH", symbol="AAPL")
    monkeypatch.setattr(adapter, "qualify_contract", qualification)
    await client.place_order(instrument_type=instrument, symbol="AAPL", action="BUY", quantity=1,
                             exchange="SMART", currency="USD", primary_exchange=None, order_type="LMT",
                             limit_price=1, stop_price=None, time_in_force="DAY", expected_binding=(1, "DU123"), expected_con_id=1, broker_reference="ETtest", account_observed_at=datetime.now(UTC))
    assert len(client._ib.sent) == 1 and client._ib.sent[0][1].account == "DU123"
    assert client._ib.sent[0][1].orderRef == "ETtest-0"


async def test_replace_rejects_different_account_without_mutating_cached_order():
    client = make_client()
    order = Order(orderId=42, account="DU999", totalQuantity=1)
    client._ib.trades = [SimpleNamespace(order=order, contract=Contract(conId=1))]
    with pytest.raises(TradingValidationError):
        await client.replace_order(order_id=42, quantity=2, limit_price=None, stop_price=None, time_in_force=None, expected_binding=(1, "DU123"))
    assert order.totalQuantity == 1 and client._ib.sent == []


async def test_bracket_binds_every_leg_and_oca_is_blocked(monkeypatch):
    client = make_client()
    client._ib.bracketOrder = lambda **kwargs: [Order(), Order(), Order()]
    async def qualification(adapter, bound_client, spec):
        return Contract(conId=1, secType="STK", symbol="AAPL")
    monkeypatch.setattr(StockProductAdapter, "qualify_contract", qualification)
    await client.place_bracket_order(instrument_type=InstrumentType.STOCK, symbol="AAPL", action="BUY", quantity=1,
        exchange="SMART", currency="USD", primary_exchange=None, entry_limit_price=1, take_profit_price=2,
        stop_loss_price=0.5, time_in_force="DAY", expected_binding=(1, "DU123"), expected_con_id=1, broker_reference="ETtest", account_observed_at=datetime.now(UTC))
    with pytest.raises(TradingValidationError, match="OCA submission is blocked"):
        await client.place_position_exit_oca(instrument_type=InstrumentType.STOCK, symbol="AAPL", quantity=1,
            exchange="SMART", currency="USD", primary_exchange=None, take_profit_price=2, stop_loss_price=0.5,
            time_in_force="DAY", expected_binding=(1, "DU123"), expected_con_id=1, broker_reference="ETtest")
    assert len(client._ib.sent) == 3
    assert all(order.account == "DU123" for _, order in client._ib.sent)
    assert [order.orderRef for _, order in client._ib.sent] == ["ETtest-0", "ETtest-1", "ETtest-2"]


async def test_replacement_is_blocked_even_for_matching_paper_account():
    client = make_client()
    order = Order(orderId=42, account="DU123", totalQuantity=1, orderRef="original-ref")
    client._ib.trades = [SimpleNamespace(order=order, contract=Contract(conId=1))]
    with pytest.raises(TradingValidationError, match="replacement is blocked"):
        await client.replace_order(order_id=42, quantity=2, limit_price=None, stop_price=None, time_in_force=None, expected_binding=(1, "DU123"))
    assert client._ib.sent == []
    assert order.totalQuantity == 1 and order.orderRef == "original-ref"


async def test_reconnect_during_risk_check_blocks_ordinary_order():
    client = make_client()
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._client = client
    async def guardrails(_, *, expected_account):
        assert expected_account == "DU123"
        client._session_generation += 1
        return SimpleNamespace(policy_decision="allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    service.get_execution_guardrails = guardrails
    with pytest.raises(TradingValidationError, match="changed since the risk evaluation"):
        await service.submit_order(OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1,
                                                        order_type="LMT", limit_price=1, client_request_id="req-identity"))
    assert client._ib.sent == []


async def test_oca_blocks_before_position_check():
    client = make_client()
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._client = client
    async def exposure(**kwargs):
        client._session_generation += 1
        return SimpleNamespace(current_position=1, open_sell_quantity=0, con_id=1)
    service.get_symbol_exposure = exposure
    with pytest.raises(TradingValidationError, match="OCA submission is blocked"):
        await service.submit_position_exit_oca(PositionExitOcaRequest(symbol="AAPL", quantity=1,
                                                                      take_profit_price=2, stop_loss_price=1, client_request_id="oca-identity"))
    assert client._ib.sent == []


async def test_reconnect_during_reduce_normalization_blocks_order():
    client = make_client()
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._client = client
    async def normalize(_):
        client._session_generation += 1
        return OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, position_intent="reduce", order_type="LMT", limit_price=1), 1
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision="allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    service._normalize_reduce_position_request = normalize
    service.get_execution_guardrails = guardrails
    with pytest.raises(TradingValidationError, match="changed since the risk evaluation"):
        await service.submit_reduce_position(ReducePositionRequest(symbol="AAPL", quantity=1, client_request_id="reduce-identity"))
    assert client._ib.sent == []


async def test_reduce_rejects_changed_contract_between_position_and_risk():
    client = make_client()
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._client = client
    async def normalize(_):
        return OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, position_intent="reduce", order_type="LMT", limit_price=1), 1
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision="allowed", con_id=2, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    service._normalize_reduce_position_request = normalize
    service.get_execution_guardrails = guardrails
    with pytest.raises(TradingValidationError, match="does not match the position contract"):
        await service.submit_reduce_position(ReducePositionRequest(symbol="AAPL", quantity=1, client_request_id="reduce-identity"))
    assert client._ib.sent == []


async def test_reconnect_during_close_normalization_blocks_order():
    client = make_client()
    service = TradingService(Settings(env="test", ib_target_mode="paper", allow_paper_orders=True, ib_read_only=False))
    service._client = client
    async def exposure(**kwargs):
        return SimpleNamespace(current_position=-1, has_open_orders=False, con_id=1)
    async def snapshot(_):
        client._session_generation += 1
        return SimpleNamespace(has_two_sided_market=True, bid=1, ask=2, con_id=1)
    async def guardrails(_, *, expected_account):
        return SimpleNamespace(policy_decision="allowed", con_id=1, account_summary_source="request_scoped", account_summary_observed_at=datetime.now(UTC))
    service.get_symbol_exposure = exposure
    service.get_instrument_snapshot = snapshot
    service.get_execution_guardrails = guardrails
    with pytest.raises(TradingValidationError, match="changed since the risk evaluation"):
        await service.close_symbol_position(ClosePositionRequest(symbol="AAPL", client_request_id="close-identity"))
    assert client._ib.sent == []


@pytest.fixture(autouse=True)
def isolated_guard_boundary(monkeypatch):
    # These tests exercise broker binding independently; guard enforcement is
    # covered by dedicated process and service integration tests.
    from app.services import execution_guard
    monkeypatch.setattr(execution_guard, "assert_owned", lambda: None)
    monkeypatch.setattr(execution_guard, "mark_effect_possible", lambda: None)


@pytest.mark.parametrize('adapter,instrument', [(StockProductAdapter, InstrumentType.STOCK),
                                                (ForexProductAdapter, InstrumentType.FOREX)])
async def test_direct_oca_adapter_is_blocked_before_contract_qualification(adapter, instrument):
    from app.models.trading import InstrumentContractSpec
    client = make_client()
    spec = InstrumentContractSpec(instrument_type=instrument, symbol='AAPL', exchange='SMART', currency='USD')
    with pytest.raises(TradingValidationError, match='OCA submission is blocked'):
        await adapter().place_position_exit_oca(client, spec, quantity=1, take_profit_price=2,
            stop_loss_price=1, time_in_force='DAY', binding=(1, 'DU123'), expected_con_id=1, broker_reference='ETtest')
    assert client._ib.sent == []


def test_raw_oca_leg_is_blocked_at_broker_boundary():
    client = make_client()
    order = Order(action='SELL', totalQuantity=1, orderType='LMT', ocaGroup='unsafe')
    with pytest.raises(TradingValidationError, match='OCA submission is blocked'):
        client._place_bound_paper_order(Contract(conId=1), order, (1, 'DU123'), 'ETtest')
    assert client._ib.sent == []


@pytest.mark.parametrize('adapter,instrument', [(StockProductAdapter, InstrumentType.STOCK),
                                                (ForexProductAdapter, InstrumentType.FOREX)])
async def test_bracket_with_oca_label_is_blocked_before_any_leg(monkeypatch, adapter, instrument):
    client = make_client()
    client._ib.bracketOrder = lambda **kwargs: [Order(), Order(ocaGroup='unsafe'), Order()]
    async def qualification(adapter, bound_client, spec):
        return Contract(conId=1, secType='STK' if instrument == InstrumentType.STOCK else 'CASH', symbol='AAPL')
    monkeypatch.setattr(adapter, 'qualify_contract', qualification)
    with pytest.raises(TradingValidationError, match='OCA submission is blocked'):
        await client.place_bracket_order(instrument_type=instrument, symbol='AAPL', action='BUY', quantity=1,
            exchange='SMART', currency='USD', primary_exchange=None, entry_limit_price=1, take_profit_price=2,
            stop_loss_price=.5, time_in_force='DAY', expected_binding=(1, 'DU123'), expected_con_id=1,
            broker_reference='ETtest', account_observed_at=datetime.now(UTC))
    assert client._ib.sent == []


@pytest.fixture(autouse=True)
def isolate_other_controls_from_temporary_account_gate(monkeypatch):
    """Exercise existing controls independently; the real gate has dedicated tests."""
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)


@pytest.mark.parametrize(('instrument', 'adapter', 'correct_type'), [
    (InstrumentType.STOCK, StockProductAdapter, 'STK'),
    (InstrumentType.FOREX, ForexProductAdapter, 'CASH'),
])
@pytest.mark.parametrize('path', ['ordinary', 'bracket'])
@pytest.mark.parametrize(('expected_id', 'qualified_id', 'type_override'), [
    (1, True, None), (True, 1, None), (1, 1.0, None), (1.0, 1, None),
    (1, 0, None), (1, 2147483647, None), (2147483647, 2147483647, None),
    (1, 2, None), (1, 1, 'WRONG'),
])
async def test_order_paths_reject_ambiguous_contracts_before_broker_call(
        monkeypatch, instrument, adapter, correct_type, path, expected_id, qualified_id, type_override):
    broker = make_client()
    async def qualification(adapter, bound_client, spec):
        return Contract(conId=qualified_id, secType=type_override or correct_type, symbol='ABC')
    monkeypatch.setattr(adapter, 'qualify_contract', qualification)
    common = dict(instrument_type=instrument, symbol='ABC', action='BUY', quantity=1,
                  exchange='SMART', currency='USD', primary_exchange=None, time_in_force='DAY',
                  expected_binding=(1, 'DU123'), expected_con_id=expected_id, broker_reference='ETtest',
                  account_observed_at=datetime.now(UTC))
    with pytest.raises(TradingValidationError, match='differs from the risk-checked contract'):
        if path == 'ordinary':
            await broker.place_order(**common, order_type='LMT', limit_price=1, stop_price=None)
        else:
            await broker.place_bracket_order(**common, entry_limit_price=1, take_profit_price=2, stop_loss_price=0.5)
    assert broker._ib.sent == []
