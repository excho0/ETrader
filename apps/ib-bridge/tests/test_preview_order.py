from datetime import UTC, datetime
import pytest
from pydantic import ValidationError
from types import SimpleNamespace

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.core.instrument_types import InstrumentType
from app.models.trading import (
    AccountRiskSnapshotResponse,
    CashSizingRequest,
    ApprovalDecisionRequest,
    ApprovalMandateRequest,
    InstrumentContractSpec,
    MarketSnapshotResponse,
    OrderPreviewRequest,
    OrderReplaceRequest,
    OrderSubmissionResponse,
    PositionExitOcaRequest,
    SymbolConflictResponse,
    SymbolExposureResponse,
)
from app.services.trading import TradingService


@pytest.fixture(autouse=True)
def journal_database(tmp_path):
    from app.db import database, initialize_database
    initialize_database(str(tmp_path / "journal.sqlite"))
    yield
    if not database.is_closed():
        database.close()


class StubTradingService(TradingService):
    async def get_instrument_snapshot(
        self,
        spec,
    ) -> MarketSnapshotResponse:
        return MarketSnapshotResponse(
            instrument_type=spec.instrument_type,
            symbol=spec.symbol,
            con_id=123,
            exchange=spec.exchange,
            currency=spec.currency,
            primary_exchange=spec.primary_exchange,
            data_mode="live",
            bid=100.0,
            ask=100.1,
            last=100.05,
            close=99.0,
            mid_price=100.05,
            spread=0.1,
            spread_bps=9.995002498750624,
            day_change=1.05,
            day_change_percent=1.0606060606,
            has_two_sided_market=True,
            quote_quality="good",
        )

    async def get_market_snapshot(
        self,
        *,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> MarketSnapshotResponse:
        return MarketSnapshotResponse(
            symbol=symbol,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
            data_mode="live",
            bid=100.0,
            ask=100.1,
            last=100.05,
            close=99.0,
            mid_price=100.05,
            spread=0.1,
            spread_bps=9.995002498750624,
            day_change=1.05,
            day_change_percent=1.0606060606,
            has_two_sided_market=True,
            quote_quality="good",
        )

    async def get_symbol_exposure(
        self,
        *,
        instrument_type: InstrumentType = InstrumentType.STOCK,
        symbol: str,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> SymbolExposureResponse:
        return SymbolExposureResponse(
            symbol=symbol,
            con_id=123,
            exchange=exchange,
            currency=currency,
            primary_exchange=primary_exchange,
            current_position=0.0,
            average_cost=None,
            open_buy_quantity=0.0,
            open_sell_quantity=0.0,
            net_open_order_quantity=0.0,
            has_position=False,
            has_open_orders=False,
            directional_exposure="flat",
        )

    async def get_order_conflicts(
        self,
        *,
        instrument_type: InstrumentType = InstrumentType.STOCK,
        symbol: str,
        action: str,
        quantity: float,
        exchange: str,
        currency: str,
        primary_exchange: str | None,
    ) -> SymbolConflictResponse:
        return SymbolConflictResponse(
            symbol=symbol,
            con_id=123,
            conflict_detected=False,
            severity="ok",
            reasons=[],
            current_position=0.0,
            open_buy_quantity=0.0,
            open_sell_quantity=0.0,
        )

    async def get_account_risk_snapshot(self) -> AccountRiskSnapshotResponse:
        return AccountRiskSnapshotResponse(
            account="DU123",
            summary_source="request_scoped",
            summary_observed_at=datetime.now(UTC),
            base_currency="USD",
            net_liquidation=1_000_000.0,
            available_funds=1_000_000.0,
            buying_power=4_000_000.0,
            total_cash_value=1_000_000.0,
            gross_position_value=0.0,
            cushion=1.0,
            position_count=0,
            open_order_count=0,
            connected_mode="paper",
            max_order_quantity=1000.0,
            paper_order_submission_enabled=False,
            policy_mode="paper",
        )

    async def _capture_paper_order_binding(self) -> tuple[int, str]:
        return (1, "DU123")

    async def _submit_normalized_order(self, request: OrderPreviewRequest, binding: tuple[int, str], con_id: int, broker_reference: str, *, market_quote_times=None, account_observed_at=None) -> OrderSubmissionResponse:
        return OrderSubmissionResponse(
            instrument_type=request.instrument_type,
            order_id="stub-1",
            status="Submitted",
            symbol=request.symbol,
            action=request.action,
            quantity=request.quantity,
            order_type=request.order_type,
            limit_price=request.limit_price,
            stop_price=request.stop_price,
            time_in_force=request.time_in_force,
            client_request_id=request.client_request_id,
            broker_account=binding[1],
        )


@pytest.mark.parametrize("make_value", [
    lambda: OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=float("inf")),
    lambda: OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=float("inf")),
    lambda: PositionExitOcaRequest(symbol="AAPL", quantity=1, take_profit_price=float("inf"), stop_loss_price=1),
    lambda: OrderReplaceRequest(order_id="1", quantity=float("inf")),
    lambda: ApprovalMandateRequest(max_order_notional=float("inf")),
    lambda: Settings(env="test", risk_max_trade_notional=float("inf")),
])
def test_nonfinite_risk_inputs_are_rejected(make_value) -> None:
    with pytest.raises(ValidationError):
        make_value()


@pytest.mark.asyncio
async def test_preview_requires_limit_price_for_limit_orders() -> None:
    service = StubTradingService(Settings(env="test"))

    preview = await service.preview_order(
        OrderPreviewRequest(
            symbol="AAPL",
            action="BUY",
            quantity=1,
            order_type="LMT",
        )
    )

    assert preview.eligible_for_submission is False
    assert any("limit_price" in warning for warning in preview.warnings)

@pytest.mark.asyncio
async def test_preview_market_order_reports_submission_disabled() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=False))

    preview = await service.preview_order(
        OrderPreviewRequest(
            symbol="AAPL",
            action="BUY",
            quantity=1,
        )
    )

    assert preview.eligible_for_submission is False


@pytest.mark.asyncio
async def test_guardrails_block_read_only_submission() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=True))

    guardrails = await service.get_execution_guardrails(
        OrderPreviewRequest(
            symbol="AAPL",
            action="BUY",
            quantity=10,
            order_type="LMT",
            limit_price=100,
        )
    )

    assert guardrails.allowed is False
    assert guardrails.policy_decision == "blocked"
    assert any("read-only" in blocker for blocker in guardrails.blockers)


@pytest.mark.asyncio
async def test_guardrails_require_approval_for_large_paper_order() -> None:
    service = StubTradingService(
        Settings(
            env="test",
            allow_paper_orders=True,
            ib_read_only=False,
            risk_paper_approval_trade_notional=500,
        )
    )

    guardrails = await service.get_execution_guardrails(
        OrderPreviewRequest(
            symbol="AAPL",
            action="BUY",
            quantity=10,
            order_type="LMT",
            limit_price=100,
        )
    )

    assert guardrails.allowed is True
    assert guardrails.policy_decision == "allowed_with_approval"
    assert guardrails.approval_required is True


@pytest.mark.asyncio
async def test_account_risk_uses_currency_from_broker_net_liquidation() -> None:
    service = TradingService(Settings(env="test"))

    async def summary():
        return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="ILS", value="3379233.53"),
                SimpleNamespace(account="All", tag="RealCurrency", currency="BASE", value="BASE")]

    async def empty():
        return []

    from datetime import UTC, datetime
    async def observe(*, account): return await summary(), datetime.now(UTC)
    service._client.account_summary = summary
    service._client.observe_account_summary = observe
    service._client.positions = empty
    service._client.open_trades = empty
    async def accounts(): return ['DU123']
    service._client.managed_accounts = accounts
    service._client.is_connected = lambda: True
    service._client._session_generation = 1
    snapshot = await service.get_account_risk_snapshot()
    assert snapshot.base_currency == "ILS"
    assert snapshot.net_liquidation == pytest.approx(3379233.53)


@pytest.mark.asyncio
@pytest.mark.parametrize("position,open_buys,quantity,allowed", [(-10, 2, 8, True), (-10, 2, 9, False),
                                                                  (0, 0, 1, False), (5, 0, 1, False)])
async def test_short_reduction_never_flips_position(position, open_buys, quantity, allowed) -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        result = await original(**kwargs)
        result.current_position = position
        result.open_buy_quantity = open_buys
        return result
    service.get_symbol_exposure = exposure
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=quantity, position_intent="reduce",
                            order_type="LMT", limit_price=100))
    assert result.allowed is allowed


@pytest.mark.asyncio
async def test_guardrails_reject_conflict_check_from_different_contract() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    original = service.get_order_conflicts
    async def conflicts(**kwargs):
        result = await original(**kwargs)
        result.con_id = 999
        return result
    service.get_order_conflicts = conflicts
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100),
        expected_account="DU123")
    assert not result.allowed
    assert any("Order conflict check contract does not match" in blocker for blocker in result.blockers)


@pytest.mark.asyncio
async def test_guardrails_reject_quote_from_different_contract() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    original = service.get_instrument_snapshot
    async def snapshot(spec):
        result = await original(spec)
        result.con_id = 999
        return result
    service.get_instrument_snapshot = snapshot
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100),
        expected_account="DU123")
    assert not result.allowed
    assert any("Market quote contract does not match" in blocker for blocker in result.blockers)


@pytest.mark.asyncio
async def test_guardrails_reject_mismatched_risk_account() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100),
        expected_account="DU999",
    )
    assert not result.allowed
    assert any("Risk account does not match" in blocker for blocker in result.blockers)


@pytest.mark.asyncio
async def test_crossed_market_blocks_execution() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    original = service.get_instrument_snapshot
    async def snapshot(spec):
        result = await original(spec)
        result.bid = 101
        result.ask = 100
        result.has_two_sided_market = False
        return result
    service.get_instrument_snapshot = snapshot
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100))
    assert not result.allowed
    assert any("Crossed bid/ask" in blocker for blocker in result.blockers)


@pytest.mark.asyncio
async def test_reference_price_ignores_unset_values_and_low_sell_limit() -> None:
    service = StubTradingService(Settings(env="test"))
    snapshot = await service.get_instrument_snapshot(InstrumentContractSpec(symbol="AAPL"))
    snapshot.last = -1
    snapshot.bid = 100
    snapshot.ask = 101
    snapshot.mid_price = 100.5
    snapshot.close = 99
    request = OrderPreviewRequest(symbol="AAPL", action="SELL", quantity=1, order_type="LMT", limit_price=1)
    assert service._reference_price_for_order(snapshot=snapshot, request=request) == 101
    snapshot.bid = snapshot.ask = snapshot.last = snapshot.mid_price = snapshot.close = -1
    no_limit = OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="MKT")
    assert service._reference_price_for_order(snapshot=snapshot, request=no_limit) is None


@pytest.mark.asyncio
async def test_policy_limits_do_not_compare_foreign_notional_as_base() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False,
                                          risk_max_trade_notional=2000, risk_max_position_notional=5000,
                                          risk_paper_approval_trade_notional=2500))
    async def summary():
        return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="USD", value="1000000"),
                SimpleNamespace(account="All", tag="ExchangeRate", currency="ILS", value="0.3")]
    service._client.account_summary = summary
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="XYZ", currency="ILS", action="BUY", quantity=30, order_type="LMT", limit_price=100))
    assert result.estimated_notional == pytest.approx(3003)
    assert result.estimated_notional_base is None and not result.allowed
    assert any("available live Paper FX quote" in blocker for blocker in result.blockers)


@pytest.mark.asyncio
async def test_policy_limits_and_approval_use_account_base_currency() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False,
                                          risk_max_trade_notional=3000, risk_max_position_notional=5000,
                                          risk_paper_approval_trade_notional=2500))
    original = service.get_account_risk_snapshot
    async def account():
        result = await original()
        result.base_currency = "ILS"
        return result
    async def summary():
        return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="ILS", value="1000000"),
                SimpleNamespace(account="All", tag="ExchangeRate", currency="USD", value="3.3")]
    service.get_account_risk_snapshot = account
    service._client.account_summary = summary
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=10, order_type="LMT", limit_price=100))
    assert result.estimated_notional == pytest.approx(1001)
    assert result.notional_currency == "USD" and result.base_currency == "ILS"
    assert result.estimated_notional_base is None
    assert result.estimated_resulting_position_notional_base is None
    assert not result.allowed and any("available live Paper FX quote" in item for item in result.blockers)


@pytest.mark.asyncio
async def test_missing_conversion_never_claims_notional_checks_passed() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    original = service.get_account_risk_snapshot
    async def account():
        result = await original()
        result.base_currency = "ILS"
        return result
    async def summary(): return []
    service.get_account_risk_snapshot = account
    service._client.account_summary = summary
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100))
    assert not result.allowed and result.estimated_notional_base is None
    assert not any("notional is within policy limit" in item for item in result.checks)
    assert any("base-currency valuation" in item for item in result.blockers)

    async def wrong_account_summary():
        return [SimpleNamespace(account="DU999", tag="NetLiquidation", currency="ILS", value="1000000"),
                SimpleNamespace(account="All", tag="ExchangeRate", currency="USD", value="3.3")]
    service._client.account_summary = wrong_account_summary
    mismatched = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100))
    assert not mismatched.allowed and mismatched.exchange_rate_to_base is None


@pytest.mark.asyncio
async def test_guardrails_convert_exposure_and_fail_closed_without_fx() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))
    original = service.get_account_risk_snapshot

    async def account():
        result = await original()
        result.base_currency = "ILS"
        return result

    async def summary():
        return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="ILS", value="1000000"),
                SimpleNamespace(account="All", tag="ExchangeRate", currency="USD", value="3.3")]

    service.get_account_risk_snapshot = account
    service._client.account_summary = summary
    request = OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=10, order_type="LMT", limit_price=100)
    guardrails = await service.get_execution_guardrails(request)
    assert guardrails.concentration_after_trade_percent is None
    assert not guardrails.allowed and any("available live Paper FX quote" in item for item in guardrails.blockers)

    async def missing_summary():
        return []

    service._client.account_summary = missing_summary
    missing = await service.get_execution_guardrails(request)
    assert not missing.allowed
    assert missing.concentration_after_trade_percent is None
    assert any("exchange rate" in blocker for blocker in missing.blockers)


@pytest.mark.asyncio
async def test_live_guardrails_block_unimplemented_daily_limit() -> None:
    service = StubTradingService(Settings(env="test", ib_target_mode="live", allow_paper_orders=True,
                                          allow_live_orders=True, ib_read_only=False))
    result = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=1, order_type="LMT", limit_price=100)
    )
    assert not result.allowed
    assert any("cumulative daily exposure" in blocker for blocker in result.blockers)


@pytest.mark.asyncio
async def test_percentage_sizing_uses_live_quote_instead_of_cached_exchange_rate(monkeypatch) -> None:
    service = StubTradingService(Settings(env="test"))

    observed = []
    async def fx_quote(client, *, account, from_currency, to_currency):
        observed.append((account, from_currency, to_currency))
        return SimpleNamespace(session_generation=1, estimated_conversion_rate=3.3, con_id=12345,
            bid_received_at=datetime.now(UTC), ask_received_at=datetime.now(UTC), inverse=False)

    async def accounts(): return ["DU123"]
    async def observe(*, account):
        return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="ILS", value="3300")], None
    service._client.account_summary = lambda: pytest.fail("must not use cached ExchangeRate rows")
    service._client.observe_account_summary = observe
    service._client.managed_accounts = accounts
    service._client._session_generation = 1
    service._client.is_connected = lambda: True
    monkeypatch.setattr("app.services.trading.observe_fx_quote", fx_quote)
    result = await service.get_cash_sizing(CashSizingRequest(symbol="AAPL", currency="USD", reference_price=10,
        budget_type="net_liquidation_percent", budget_value=10))
    assert result.notional_budget == pytest.approx(100)
    assert result.max_whole_shares == 10
    assert observed == [("DU123", "USD", "ILS")]
    assert result.fx_conversion_source == "live_paper_quote"
    assert result.fx_conversion_rate == pytest.approx(3.3)
    assert result.fx_conversion_contract_id == 12345 and result.fx_conversion_inverse is False
    assert any("account-wide cash valuation is unverified" in warning for warning in result.warnings)


@pytest.mark.asyncio
async def test_percentage_sizing_rejects_reconnect_during_initial_account_read() -> None:
    service = StubTradingService(Settings(env='test'))
    service._client._session_generation = 1
    service._client.is_connected = lambda: True
    async def accounts():
        service._client._session_generation += 1
        return ['DU123']
    service._client.managed_accounts = accounts
    observations = 0
    async def observe_account_summary(*, account):
        nonlocal observations
        observations += 1
        return [], None
    service._client.observe_account_summary = observe_account_summary
    with pytest.raises(TradingValidationError, match='changed during managed-account verification'):
        await service.get_cash_sizing(CashSizingRequest(symbol='AAPL', currency='USD', reference_price=10,
            budget_type='net_liquidation_percent', budget_value=10))
    assert observations == 0


@pytest.mark.asyncio
async def test_forex_pair_sizing_uses_pair_quote_currency_and_live_fx_quote(monkeypatch) -> None:
    service = StubTradingService(Settings(env="test"))

    observed = []
    async def fx_quote(client, *, account, from_currency, to_currency):
        observed.append((account, from_currency, to_currency))
        return SimpleNamespace(session_generation=1, estimated_conversion_rate=0.02, con_id=54321,
            bid_received_at=datetime.now(UTC), ask_received_at=datetime.now(UTC), inverse=False)

    async def accounts(): return ["DU123"]
    async def observe(*, account):
        return [SimpleNamespace(account="DU123", tag="NetLiquidation", currency="ILS", value="3000")], None
    service._client.account_summary = lambda: pytest.fail("must not use cached ExchangeRate rows")
    service._client.observe_account_summary = observe
    service._client.managed_accounts = accounts
    service._client._session_generation = 1
    service._client.is_connected = lambda: True
    monkeypatch.setattr("app.services.trading.observe_fx_quote", fx_quote)
    result = await service.get_cash_sizing(CashSizingRequest(instrument_type="forex", symbol="GBPJPY",
        currency="USD", reference_price=200, budget_type="net_liquidation_percent", budget_value=10))
    assert result.notional_budget == pytest.approx(15000)
    assert result.max_whole_shares == 75
    assert observed == [("DU123", "JPY", "ILS")]


@pytest.mark.asyncio
async def test_offsetting_orders_remain_visible_and_count_each_order() -> None:
    service = TradingService(Settings(env="test"))
    contract = SimpleNamespace(conId=123, symbol="AAPL", currency="USD")
    trades = [SimpleNamespace(contract=contract, order=SimpleNamespace(account="DU123", action=side, totalQuantity=10),
                              orderStatus=SimpleNamespace(remaining=remaining))
              for side, remaining in [("BUY", 5), ("BUY", 5), ("SELL", 10)]]

    async def positions(): return []
    async def open_trades(): return trades
    async def managed_accounts(): return ["DU123"]
    async def qualify_contract(spec): return contract
    service._client.positions = positions
    service._client.risk_open_trades = open_trades
    service._client._session_generation = 1
    service._client.is_connected = lambda: True
    service._client.managed_accounts = managed_accounts
    service._client.qualify_contract = qualify_contract
    exposure = await service.get_symbol_exposure(symbol="AAPL", exchange="SMART", currency="USD", primary_exchange=None)
    assert exposure.has_open_orders
    assert exposure.net_open_order_quantity == 0
    assert exposure.open_order_count == 3
    assert exposure.open_buy_quantity == 10


@pytest.mark.asyncio
async def test_exposure_uses_qualified_forex_contract_and_rejects_multiple_accounts() -> None:
    service = TradingService(Settings(env="test"))
    contract = SimpleNamespace(conId=444, symbol="EUR", currency="USD")

    async def positions():
        return [SimpleNamespace(account="DU123", contract=contract, position=100, avgCost=1.1),
                SimpleNamespace(account="DU999", contract=contract, position=999, avgCost=1.2)]
    async def open_trades(): return []
    async def managed_accounts(): return ["DU123"]
    async def qualify_contract(spec): return contract
    service._client.positions = positions
    service._client.risk_open_trades = open_trades
    service._client._session_generation = 1
    service._client.is_connected = lambda: True
    service._client.managed_accounts = managed_accounts
    service._client.qualify_contract = qualify_contract
    exposure = await service.get_symbol_exposure(instrument_type="forex", symbol="EURUSD", exchange="IDEALPRO",
                                                 currency="USD", primary_exchange=None)
    assert exposure.current_position == 100

    async def multiple_accounts(): return ["DU123", "DU999"]
    service._client.managed_accounts = multiple_accounts
    with pytest.raises(TradingValidationError, match="exactly one managed account"):
        await service.get_symbol_exposure(symbol="AAPL", exchange="SMART", currency="USD", primary_exchange=None)


@pytest.mark.asyncio
async def test_guardrails_block_attached_exits_on_plain_limit_order() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))

    guardrails = await service.get_execution_guardrails(
        OrderPreviewRequest(
            symbol="AAPL",
            action="BUY",
            quantity=1,
            order_type="LMT",
            limit_price=100,
            take_profit_price=102,
            stop_price=99,
        )
    )

    assert guardrails.allowed is False
    assert any("take_profit_price" in blocker for blocker in guardrails.blockers)
    assert any("stop_price" in blocker for blocker in guardrails.blockers)


@pytest.mark.asyncio
async def test_position_exit_oca_is_blocked_pending_pair_risk() -> None:
    service = StubTradingService(Settings(env="test", allow_paper_orders=True, ib_read_only=False))

    with pytest.raises(TradingValidationError, match="OCA submission is blocked"):
        await service.submit_position_exit_oca(
            PositionExitOcaRequest(
                symbol="AAPL",
                quantity=1,
                take_profit_price=102,
                stop_loss_price=99, client_request_id="oca-test",
            )
        )


@pytest.mark.asyncio
async def test_live_oca_exit_is_blocked_even_if_live_submission_enabled() -> None:
    service = StubTradingService(Settings(env="test", ib_target_mode="live", allow_paper_orders=True,
                                          allow_live_orders=True, ib_read_only=False))
    with pytest.raises(TradingValidationError, match="OCA submission requires an explicit paper target"):
        await service.submit_position_exit_oca(PositionExitOcaRequest(
            symbol="AAPL", quantity=1, take_profit_price=102, stop_loss_price=99, client_request_id="oca-live"))


@pytest.mark.asyncio
async def test_replace_order_respects_disabled_and_read_only_settings() -> None:
    for settings in (Settings(env="test", allow_paper_orders=False, ib_read_only=False),
                     Settings(env="test", allow_paper_orders=True, ib_read_only=True)):
        service = StubTradingService(settings)
        with pytest.raises(TradingValidationError, match="replacement is blocked"):
            await service.replace_order(OrderReplaceRequest(order_id="1", quantity=2, client_request_id="replace-test"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["paper", "live"])
async def test_replace_order_stays_blocked_for_writable_trading_modes(mode):
    service = StubTradingService(Settings(env="test", ib_target_mode=mode, allow_paper_orders=True,
                                          allow_live_orders=True, ib_read_only=False))
    async def forbidden(**kwargs):
        pytest.fail("Unverified replacement reached the broker")
    service._client.replace_order = forbidden
    with pytest.raises(TradingValidationError, match="replacement is blocked"):
        await service.replace_order(OrderReplaceRequest(order_id="1", quantity=2))


def test_live_order_flag_does_not_override_unverified_risk():
    service = StubTradingService(Settings(env="test", ib_target_mode="live", allow_live_orders=True))
    with pytest.raises(TradingValidationError, match="cumulative daily exposure"):
        service._assert_live_order_submission_allowed()


@pytest.mark.asyncio
async def test_submit_order_blocks_live_when_live_orders_disabled() -> None:
    service = StubTradingService(
        Settings(
            env="test",
            ib_target_mode="live",
            allow_paper_orders=True,
            allow_live_orders=False,
            ib_read_only=False,
        )
    )

    with pytest.raises(TradingValidationError, match="cumulative daily exposure"):
        await service.submit_order(
            OrderPreviewRequest(
                symbol="AAPL",
                action="BUY",
                quantity=1,
                order_type="LMT",
                limit_price=100, client_request_id="live-test",
            )
        )


@pytest.mark.asyncio
async def test_mandate_creation_rejects_ambiguous_account_or_mode() -> None:
    service = StubTradingService(Settings(env="test", ib_target_mode="paper"))
    async def accounts(): return ["DU123", "DU456"]
    service._client.managed_accounts = accounts
    service._client.is_connected = lambda: True
    service._client.connected_mode = "paper"
    service._client._session_generation = 1
    with pytest.raises(TradingValidationError, match="one account"):
        await service.create_approval_mandate(ApprovalMandateRequest(max_order_notional=100, target_mode="paper", contract_ids=[123]))
    with pytest.raises(TradingValidationError, match="explicit target"):
        await service.create_approval_mandate(ApprovalMandateRequest(max_order_notional=100, target_mode="auto", contract_ids=[123]))


@pytest.mark.asyncio
async def test_submit_order_consumes_approved_mandate(tmp_path) -> None:
    service = StubTradingService(
        Settings(
            env="test",
            allow_paper_orders=True,
            ib_read_only=False,
            risk_paper_approval_trade_notional=500,
            data_dir=str(tmp_path / "ib-bridge"),
            database_path_paper=str(tmp_path / "paper.sqlite3"),
        )
    )
    async def accounts(): return ["DU123"]
    service._client.managed_accounts = accounts
    service._client.is_connected = lambda: True
    service._client.connected_mode = "paper"
    service._client._session_generation = 1
    await service.startup()
    try:
        mandate = await service.create_approval_mandate(
            ApprovalMandateRequest(
                max_order_notional=2_000,
                contract_ids=[123],
                max_uses=2,
                target_mode="paper",
                symbols=["AAPL"],
                actions=["BUY"],
                requester="test-agent",
            )
        )
        approved = await service.approve_mandate(
            mandate.mandate_id,
            ApprovalDecisionRequest(actor="tester", note="session approval"),
        )
        assert approved.status == "approved"
        assert approved.account == "DU123" and approved.base_currency == "USD"
        assert approved.contract_ids == [123]
        service._runtime.approval_mandates.clear()
        service._load_persistent_state()
        restored = await service.get_approval_mandate(mandate.mandate_id)
        assert restored.account == "DU123" and restored.base_currency == "USD"
        assert restored.contract_ids == [123]
        request = OrderPreviewRequest(symbol="AAPL", action="BUY", quantity=10, order_type="LMT", limit_price=100)
        guards = await service.get_execution_guardrails(request)
        assert await service._consume_matching_approval_mandate(request, guards.model_copy(update={"account": "DU999"})) is None
        assert await service._consume_matching_approval_mandate(request, guards.model_copy(update={"base_currency": "ILS"})) is None
        assert await service._consume_matching_approval_mandate(request, guards.model_copy(update={"con_id": 456})) is None
        assert await service._consume_matching_approval_mandate(request, guards.model_copy(update={"con_id": None})) is None
        record = service._runtime.approval_mandates[mandate.mandate_id]
        stored_scope = record.request_context.copy()
        record.request_context.pop("risk_currency")
        service._persist_approval_mandate(record)
        assert await service._consume_matching_approval_mandate(request, guards) is None
        record.request_context = stored_scope.copy()
        record.request_context.pop("contract_ids")
        service._persist_approval_mandate(record)
        assert await service._consume_matching_approval_mandate(request, guards) is None
        for invalid_scope in ([True], [123, "456"], [123, 123], []):
            record.request_context["contract_ids"] = invalid_scope
            service._persist_approval_mandate(record)
            assert await service._consume_matching_approval_mandate(request, guards) is None
        record.request_context = stored_scope.copy()
        service._persist_approval_mandate(record)

        submission = await service.submit_order(
            OrderPreviewRequest(
                symbol="AAPL",
                action="BUY",
                quantity=10,
                order_type="LMT",
                limit_price=100,
                client_request_id="req-1",
            )
        )

        assert submission.order_id == "stub-1"
        mandate_after = await service.get_approval_mandate(mandate.mandate_id)
        assert mandate_after.uses_consumed == 1
        assert mandate_after.status == "approved"
    finally:
        await service.shutdown()


@pytest.mark.parametrize('ids', [[], [0], [-1], [True], ['123'], [123, 123], list(range(1, 102))])
def test_approval_mandate_rejects_unbounded_or_invalid_contract_scope(ids):
    with pytest.raises(ValidationError):
        ApprovalMandateRequest(max_order_notional=100, contract_ids=ids)


def test_approval_mandate_requires_explicit_contract_ids():
    with pytest.raises(ValidationError):
        ApprovalMandateRequest(max_order_notional=100)


@pytest.mark.parametrize(('bid', 'ask'), [(None, None), (100, None), (None, 100),
                                           (-1, 100), (100, 0), (float('nan'), 100),
                                           (100, float('inf')), (101, 100)])
async def test_market_order_requires_valid_two_sided_market_even_if_close_exists(bid, ask):
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True,
                                          ib_read_only=False, risk_allow_orders_without_quote=True))
    original = service.get_instrument_snapshot
    async def snapshot(spec):
        result = await original(spec)
        result.bid, result.ask = bid, ask
        result.close, result.last = 100, 100
        result.has_two_sided_market = True  # Do not trust a stale derived flag.
        result.spread_bps = 0
        return result
    service.get_instrument_snapshot = snapshot
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT'))
    assert guard.policy_decision == 'blocked'
    assert any('two-sided' in blocker for blocker in guard.blockers)


async def test_market_spread_uses_actual_sides_not_derived_field():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    original = service.get_instrument_snapshot
    async def snapshot(spec):
        result = await original(spec)
        result.bid, result.ask, result.spread_bps = 100, 105, None
        return result
    service.get_instrument_snapshot = snapshot
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT'))
    assert guard.policy_decision == 'blocked'
    assert any('spread' in blocker for blocker in guard.blockers)


async def test_limit_order_can_still_be_previewed_with_only_last_and_close():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    original = service.get_instrument_snapshot
    async def snapshot(spec):
        result = await original(spec)
        result.bid, result.ask, result.has_two_sided_market = None, None, False
        return result
    service.get_instrument_snapshot = snapshot
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert not any('Market orders require' in blocker for blocker in guard.blockers)


async def test_valid_narrow_market_has_no_two_sided_or_spread_blocker():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT'))
    assert not any('two-sided' in blocker or 'spread' in blocker for blocker in guard.blockers)


@pytest.mark.parametrize(('bid_offset', 'ask_offset', 'mode', 'expected'), [
    (-1, -1, 'live', True),
    (None, -1, 'live', False),
    (-6, -1, 'live', False),
    (-1, -6, 'live', False),
    (1, -1, 'live', False),
    (-1, -1, 'delayed', False),
])
async def test_market_order_requires_recent_independent_live_side_receipts(bid_offset, ask_offset, mode, expected):
    from datetime import UTC, datetime, timedelta
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True,
                                          ib_read_only=False, risk_block_delayed_market_orders=False))
    original = service.get_instrument_snapshot
    async def snapshot(spec):
        result = await original(spec)
        now = datetime.now(UTC)
        result.bid_received_at = now + timedelta(seconds=bid_offset) if bid_offset is not None else None
        result.ask_received_at = now + timedelta(seconds=ask_offset) if ask_offset is not None else None
        result.data_mode = mode
        return result
    service.get_instrument_snapshot = snapshot
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='MKT'))
    freshness_blockers = [b for b in guard.blockers if 'receipt time' in b or 'independently timed' in b]
    assert not freshness_blockers if expected else freshness_blockers


@pytest.mark.parametrize(('position', 'open_buy', 'open_sell', 'action', 'qty', 'expected_units'), [
    (0, 80, 0, 'BUY', 80, 160),
    (0, 80, 80, 'BUY', 10, 90),
    (20, 0, 35, 'SELL', 10, 25),
    (-20, 35, 0, 'BUY', 10, 25),
])
async def test_pending_orders_do_not_net_away_worst_case_position(position, open_buy, open_sell, action, qty, expected_units):
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False,
                                          risk_max_position_notional=1_000_000, risk_max_daily_new_exposure=1_000_000))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        result = await original(**kwargs)
        return result.model_copy(update={'current_position': position, 'open_buy_quantity': open_buy,
            'open_sell_quantity': open_sell, 'open_order_count': int(bool(open_buy or open_sell))})
    service.get_symbol_exposure = exposure
    request = OrderPreviewRequest(symbol='AAPL', action=action, quantity=qty, order_type='LMT',
                                  limit_price=100, position_intent='open_short' if action == 'SELL' else 'auto')
    guard = await service.get_execution_guardrails(request)
    assert guard.estimated_resulting_position_notional == pytest.approx(expected_units * 100.1)


async def test_pending_buy_orders_can_breach_position_or_gross_limits():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False,
                                          risk_max_position_notional=8500, risk_max_daily_new_exposure=8500))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        return (await original(**kwargs)).model_copy(update={'open_buy_quantity': 80, 'open_order_count': 1})
    service.get_symbol_exposure = exposure
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=10,
                                                                        order_type='LMT', limit_price=100))
    assert any('max_position_notional' in b for b in guard.blockers)
    assert any('max_daily_new_exposure' in b and 'gross exposure' in b for b in guard.blockers)
    assert any('not a daily exposure calculation' in warning for warning in guard.warnings)


async def test_high_pending_limit_increases_position_and_gross_estimates_without_inflating_new_trade():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False,
                                          risk_max_position_notional=5000, risk_max_daily_new_exposure=5000))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        result = await original(**kwargs)
        return result.model_copy(update={'open_buy_quantity': 10, 'open_order_count': 2,
            'highest_known_open_order_price': 1000, 'open_orders_without_known_price': 1})
    service.get_symbol_exposure = exposure
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert guard.estimated_notional == pytest.approx(100.1)
    assert guard.estimated_resulting_position_notional == pytest.approx(11000)
    assert any('max_position_notional' in b for b in guard.blockers)
    assert any('max_daily_new_exposure' in b for b in guard.blockers)
    assert any('no usable limit or stop price' in b for b in guard.blockers)


async def test_unpriced_pending_order_blocks_even_below_policy_limits():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        return (await original(**kwargs)).model_copy(update={'open_buy_quantity': 1, 'open_order_count': 1,
                                                              'open_orders_without_known_price': 1})
    service.get_symbol_exposure = exposure
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert any('pending exposure' in blocker and 'no usable' in blocker for blocker in guard.blockers)


async def test_unmodeled_existing_position_blocks_new_order():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        return (await original(**kwargs)).model_copy(update={'unmodeled_position_count': 1})
    service.get_symbol_exposure = exposure
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert guard.policy_decision == 'blocked'
    assert any('existing positions' in blocker and 'exposure model' in blocker for blocker in guard.blockers)


async def test_pending_limit_uses_account_base_exchange_rate():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False,
                                          risk_max_position_notional=50000, risk_max_daily_new_exposure=50000))
    original_exposure = service.get_symbol_exposure
    original_account = service.get_account_risk_snapshot
    async def exposure(**kwargs):
        return (await original_exposure(**kwargs)).model_copy(update={'open_buy_quantity': 10,
            'open_order_count': 1, 'highest_known_open_order_price': 1000})
    async def account(): return (await original_account()).model_copy(update={'base_currency': 'ILS'})
    async def summary():
        return [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='ILS', value='1000000'),
                SimpleNamespace(account='All', tag='ExchangeRate', currency='USD', value='3.3')]
    service.get_symbol_exposure = exposure
    service.get_account_risk_snapshot = account
    service._client.account_summary = summary
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert guard.estimated_resulting_position_notional == pytest.approx(11000)
    assert guard.estimated_resulting_position_notional_base is None
    assert guard.estimated_notional_base is None and not guard.allowed


async def test_other_contract_pending_notional_contributes_to_gross_limit():
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False,
                                          risk_max_daily_new_exposure=5000))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        return (await original(**kwargs)).model_copy(update={'other_open_order_count': 1,
            'other_open_order_base_currency': 'USD', 'other_open_order_estimated_base_notional': 4900})
    service.get_symbol_exposure = exposure
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=2,
                                                                        order_type='LMT', limit_price=100))
    assert any('max_daily_new_exposure' in b for b in guard.blockers)


@pytest.mark.parametrize('changes', [
    {'other_open_order_count': 1, 'other_open_orders_unvalued': 1},
    {'other_open_order_count': 1, 'other_open_order_base_currency': 'ILS', 'other_open_order_estimated_base_notional': 10},
])
async def test_other_contract_unknown_or_mismatched_currency_blocks_gross_risk(changes):
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True, ib_read_only=False))
    original = service.get_symbol_exposure
    async def exposure(**kwargs): return (await original(**kwargs)).model_copy(update=changes)
    service.get_symbol_exposure = exposure
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert any('other' in b and 'gross exposure' in b for b in guard.blockers)


@pytest.mark.parametrize('value', [-1000.0, float('nan'), float('inf'), float('-inf')])
async def test_invalid_gross_position_value_blocks_risk_guard(value):
    service = StubTradingService(Settings(env='test', ib_target_mode='paper', allow_paper_orders=True,
                                          ib_read_only=False, risk_max_daily_new_exposure=5000))
    original = service.get_account_risk_snapshot

    async def account_snapshot():
        return (await original()).model_copy(update={'gross_position_value': value})

    service.get_account_risk_snapshot = account_snapshot
    guard = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                        order_type='LMT', limit_price=100))
    assert any('Cannot calculate gross exposure' in blocker for blocker in guard.blockers)


async def test_blocked_oca_does_not_create_submission_intent_or_query_position():
    from app.services import submission_journal
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    async def unexpected_exposure(**kwargs):
        pytest.fail('OCA must be blocked before checking or submitting positions')
    service.get_symbol_exposure = unexpected_exposure
    with pytest.raises(TradingValidationError, match='OCA submission is blocked'):
        await service.submit_position_exit_oca(PositionExitOcaRequest(
            symbol='AAPL', quantity=1, take_profit_price=102, stop_loss_price=99, client_request_id='blocked-oca'))
    assert submission_journal.unresolved().intents == []


@pytest.mark.parametrize(('source', 'timestamp'), [
    ('unavailable', datetime.now(UTC)), ('request_scoped', None),
    ('request_scoped', datetime(2000, 1, 1, tzinfo=UTC)),
    ('request_scoped', datetime(2999, 1, 1, tzinfo=UTC)),
])
async def test_guardrails_show_invalid_account_receipt_as_blocked(source, timestamp):
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    original = service.get_account_risk_snapshot
    async def snapshot():
        return (await original()).model_copy(update={'summary_source': source, 'summary_observed_at': timestamp})
    service.get_account_risk_snapshot = snapshot
    guardrails = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='LMT', limit_price=100))
    assert guardrails.policy_decision == 'blocked'
    assert any('account observation' in message.lower() for message in guardrails.blockers)
    assert guardrails.account_summary_source == source and guardrails.account_summary_observed_at == timestamp


async def test_cross_currency_guardrails_use_live_fx_quote_without_authorizing_order(monkeypatch):
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    service._client._session_generation = 1
    original_exposure = service.get_symbol_exposure
    from app.models.trading import PendingOrderFxQuoteEvidence
    async def exposure_with_pending_fx(**kwargs):
        result = await original_exposure(**kwargs)
        now = datetime.now(UTC)
        return result.model_copy(update={'other_open_order_count': 1,
            'other_open_order_base_currency': 'USD', 'other_open_order_estimated_base_notional': 10,
            'other_open_order_fx_quotes': [PendingOrderFxQuoteEvidence(currency='ILS', conversion_rate=3.5,
                contract_id=84002, bid_received_at=now, ask_received_at=now, session_generation=1, inverse=True)]})
    service.get_symbol_exposure = exposure_with_pending_fx
    async def forbidden():
        raise AssertionError('execution risk must not read the uncorrelated FX cache')
    service._client.account_summary = forbidden
    async def fx_quote(client, *, account, from_currency, to_currency):
        assert (account, from_currency, to_currency) == ('DU123', 'EUR', 'USD')
        now = datetime.now(UTC)
        return SimpleNamespace(session_generation=client._session_generation, estimated_conversion_rate=1.2,
                               con_id=84001, bid_received_at=now, ask_received_at=now, inverse=False)
    async def verify(*_args, **_kwargs): return None
    monkeypatch.setattr('app.services.trading.observe_fx_quote', fx_quote)
    monkeypatch.setattr(service, '_verify_risk_session', verify)
    guard = await service.get_execution_guardrails(
        OrderPreviewRequest(symbol='ABC', currency='EUR', action='BUY', quantity=1, order_type='LMT', limit_price=100))
    assert not guard.allowed and guard.exchange_rate_to_base == pytest.approx(1.2)
    assert guard.estimated_notional_base == pytest.approx(120.12)
    assert guard.fx_conversion_source == 'live_paper_quote' and guard.fx_conversion_contract_id == 84001
    assert guard.fx_conversion_session_generation == 1
    assert guard.fx_conversion_inverse is False
    assert guard.other_open_order_fx_quotes[0].currency == 'ILS'
    assert guard.other_open_order_fx_quotes[0].contract_id == 84002
    assert any('revalidation at send time' in blocker for blocker in guard.blockers)


async def test_cross_currency_order_never_reaches_submission_without_live_quote(monkeypatch):
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    service._client._session_generation = 1
    sent = []
    async def submit(*args, **kwargs): sent.append(True)
    service._submit_normalized_order = submit
    async def summary():
        return [SimpleNamespace(account='DU123', tag='NetLiquidation', currency='USD', value='10000'),
                SimpleNamespace(account='DU123', tag='ExchangeRate', currency='EUR', value='0.01')]
    service._client.account_summary = summary
    async def no_quote(*_args, **_kwargs):
        raise TradingValidationError('FX quote unavailable')
    async def verify(*_args, **_kwargs): return None
    monkeypatch.setattr('app.services.trading.observe_fx_quote', no_quote)
    monkeypatch.setattr(service, '_verify_risk_session', verify)
    with pytest.raises(TradingValidationError, match='live Paper FX quote'):
        await service.submit_order(OrderPreviewRequest(symbol='ABC', currency='EUR', action='BUY', quantity=1,
                                                       order_type='LMT', limit_price=100, client_request_id='fx-risk'))
    from app.db import SubmissionIntent
    assert sent == [] and SubmissionIntent.select().count() == 0


@pytest.fixture(autouse=True)
def isolate_other_controls_from_temporary_account_gate(monkeypatch):
    """Exercise existing controls independently; the real gate has dedicated tests."""
    from app.services.risk import account_value_execution_gate
    monkeypatch.setattr(account_value_execution_gate, "require_verified_account_values", lambda: None)


@pytest.mark.asyncio
async def test_unpriced_pending_orders_block_guardrails(monkeypatch):
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    original = service.get_symbol_exposure
    async def exposure(**kwargs):
        result = await original(**kwargs)
        return result.model_copy(update={'open_order_count': 1, 'open_orders_without_known_price': 1,
                                         'other_open_order_count': 1, 'other_open_orders_unvalued': 1})
    monkeypatch.setattr(service, 'get_symbol_exposure', exposure)
    result = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                         order_type='LMT', limit_price=100))
    assert result.allowed is False
    assert any('no usable limit or stop price' in blocker for blocker in result.blockers)
    assert any('other contracts' in blocker for blocker in result.blockers)
    assert any('not a daily exposure calculation or a bound on execution price' in warning for warning in result.warnings)
    assert not any('concentration is within' in check or 'gross exposure is within' in check
                   or 'position notional is within' in check for check in result.checks)


@pytest.mark.asyncio
async def test_unmodeled_positions_and_missing_account_values_block_guardrails(monkeypatch):
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    original_exposure = service.get_symbol_exposure
    original_risk = service.get_account_risk_snapshot
    async def exposure(**kwargs):
        return (await original_exposure(**kwargs)).model_copy(update={'unmodeled_position_count': 1})
    async def risk():
        return (await original_risk()).model_copy(update={'gross_position_value': None, 'net_liquidation': None})
    monkeypatch.setattr(service, 'get_symbol_exposure', exposure)
    monkeypatch.setattr(service, 'get_account_risk_snapshot', risk)
    result = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                         order_type='LMT', limit_price=100))
    assert any('without a verified exposure model' in blocker for blocker in result.blockers)
    assert any('Cannot calculate gross exposure' in blocker for blocker in result.blockers)
    assert any('Cannot calculate concentration' in blocker for blocker in result.blockers)
    assert not any('concentration is within' in check for check in result.checks)


@pytest.mark.asyncio
async def test_currency_mismatch_does_not_claim_notional_checks_pass(monkeypatch):
    service = StubTradingService(Settings(env='test', allow_paper_orders=True, ib_read_only=False))
    original_risk = service.get_account_risk_snapshot
    async def risk():
        return (await original_risk()).model_copy(update={'base_currency': 'EUR'})
    monkeypatch.setattr(service, 'get_account_risk_snapshot', risk)
    async def no_quote(*_args, **_kwargs):
        raise TradingValidationError('FX quote unavailable')
    monkeypatch.setattr('app.services.trading.observe_fx_quote', no_quote)
    result = await service.get_execution_guardrails(OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1,
                                                                         order_type='LMT', limit_price=100))
    assert any('available live Paper FX quote' in blocker for blocker in result.blockers)
    assert not any('notional is within' in check for check in result.checks)
