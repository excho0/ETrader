from datetime import UTC, datetime

import pytest

from app.core.config import Settings
from app.core.errors import TradingValidationError
from app.models.trading import OrderPreviewRequest
from app.services.risk.account_value_execution_gate import BLOCKER, require_verified_account_values
from test_preview_order import StubTradingService


def test_gate_has_no_runtime_override():
    with pytest.raises(TradingValidationError, match='independently verified'):
        require_verified_account_values()


@pytest.mark.asyncio
async def test_fresh_local_receipt_cannot_authorize_paper_order(monkeypatch):
    service = StubTradingService(Settings(env='test', ib_target_mode='paper',
                                           allow_paper_orders=True, ib_read_only=False))
    request = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='LMT',
                                  limit_price=100, client_request_id='gate-test')
    account = await service.get_account_risk_snapshot()
    assert account.summary_source == 'request_scoped'
    assert (datetime.now(UTC) - account.summary_observed_at).total_seconds() < 5
    assert account.broker_value_freshness_verified is False
    guardrails = await service.get_execution_guardrails(request)
    assert not guardrails.allowed and guardrails.policy_decision == 'blocked'
    assert BLOCKER in guardrails.blockers
    preview = await service.preview_order(request)
    assert not preview.eligible_for_submission and BLOCKER in preview.warnings


@pytest.mark.asyncio
async def test_order_boundary_blocks_even_if_guardrails_are_bypassed(monkeypatch):
    from types import SimpleNamespace
    service = StubTradingService(Settings(env='test', ib_target_mode='paper',
                                           allow_paper_orders=True, ib_read_only=False))
    called = []
    async def fake_guardrails(*args, **kwargs):
        called.append('guardrails')
        return SimpleNamespace(policy_decision='allowed')
    async def fake_send(*args, **kwargs): called.append('sent')
    service.get_execution_guardrails = fake_guardrails
    service._submit_normalized_order = fake_send
    request = OrderPreviewRequest(symbol='AAPL', action='BUY', quantity=1, order_type='LMT',
                                  limit_price=100, client_request_id='gate-boundary-test')
    with pytest.raises(TradingValidationError, match='independently verified'):
        await service._submit_order_locked(request, _binding=(1, 'DU123'),
                                           _journal_operation='order', _journal_request=request)
    assert called == []


@pytest.mark.asyncio
async def test_oca_path_remains_blocked_if_oca_gate_is_removed(monkeypatch):
    from types import SimpleNamespace
    from app.models.trading import PositionExitOcaRequest
    from app.services import oca_safety
    service = StubTradingService(Settings(env='test', ib_target_mode='paper',
                                           allow_paper_orders=True, ib_read_only=False))
    service._client = SimpleNamespace(connected_mode='paper')
    monkeypatch.setattr(oca_safety, 'require_verified_oca_controls', lambda: None)
    request = PositionExitOcaRequest(symbol='AAPL', quantity=1, take_profit_price=110, stop_loss_price=90,
                                     approval_mandate_id='pair-mandate')
    with pytest.raises(TradingValidationError, match='independently verified'):
        await service._submit_position_exit_oca_locked(request, _binding=(1, 'DU123'))


def test_broker_send_cannot_bypass_account_value_gate():
    from app.core.config import Settings
    from app.services.ib_client import IBGatewayClient
    from ib_async import Contract, Order

    client = IBGatewayClient(Settings(env="test"))
    with pytest.raises(TradingValidationError, match="independently verified"):
        client._place_bound_paper_order(Contract(), Order(), (1, "DU123"))
