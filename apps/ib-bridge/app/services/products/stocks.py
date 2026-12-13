from __future__ import annotations

from datetime import datetime

from uuid import uuid4

from ib_async import Contract, Order, Stock

from app.models.trading import InstrumentContractSpec
from app.services.products.base import ProductAdapter
from app.services.products.qualification_session import (capture_qualification_session, require_qualification_session,
                                                         require_qualified_identity)


class StockProductAdapter(ProductAdapter):
    instrument_type = "stock"

    @staticmethod
    def _candidate_specs(spec: InstrumentContractSpec) -> list[dict[str, str | None]]:
        candidate_specs: list[dict[str, str | None]] = []

        def add_candidate(*, exch: str, primary: str | None) -> None:
            candidate = {"exchange": exch, "primaryExchange": primary}
            if candidate not in candidate_specs:
                candidate_specs.append(candidate)

        # For US equities, bare SMART requests are noisy and often rejected by IB
        # without a primary exchange. Prefer qualified SMART/direct venue variants
        # first so market data calls fail with the real entitlement error instead of
        # spending cycles on invalid-contract retries.
        should_try_explicit_first = (
            spec.currency.upper() == "USD"
            and (spec.exchange.upper() == "SMART" or not spec.exchange)
            and not spec.primary_exchange
        )

        if not should_try_explicit_first:
            add_candidate(exch=spec.exchange, primary=spec.primary_exchange)

        if spec.currency.upper() == "USD":
            for primary in [spec.primary_exchange, "NASDAQ", "ISLAND", "NYSE", "ARCA"]:
                if primary:
                    add_candidate(exch="SMART", primary=primary)
            for exch in ["NASDAQ", "ISLAND", "NYSE", "ARCA"]:
                add_candidate(exch=exch, primary=None)

        if should_try_explicit_first:
            add_candidate(exch=spec.exchange, primary=spec.primary_exchange)

        return candidate_specs

    async def qualify_contract(
        self,
        client,
        spec: InstrumentContractSpec,
    ) -> Contract:
        await client.ensure_connected()
        broker, generation = capture_qualification_session(client)
        candidate_specs = self._candidate_specs(spec)

        errors: list[str] = []
        for candidate in candidate_specs:
            contract = Stock(
                symbol=spec.symbol,
                exchange=candidate["exchange"] or spec.exchange,
                currency=spec.currency,
                primaryExchange=candidate["primaryExchange"],
            )
            require_qualification_session(client, broker, generation)
            try:
                qualified = await broker.qualifyContractsAsync(contract)
            except Exception:
                require_qualification_session(client, broker, generation)
                # Broker exception text can contain account or other private data.
                errors.append(
                    f"{contract.exchange}/{getattr(contract, 'primaryExchange', None) or '-'} -> "
                    "broker request failed; details withheld"
                )
                continue

            require_qualification_session(client, broker, generation)
            if qualified == []:
                continue
            return require_qualified_identity(qualified, security_type="STK", symbol=spec.symbol, currency=spec.currency)

        raise ValueError(
            f"Unable to qualify contract for symbol={spec.symbol}; tried "
            + ", ".join(
                f"{candidate['exchange']}/{candidate['primaryExchange'] or '-'}"
                for candidate in candidate_specs
            )
            + (f"; errors: {' ; '.join(errors)}" if errors else "")
        )

    async def market_quote(
        self,
        client,
        spec: InstrumentContractSpec,
    ):
        qualified_contract = await self.qualify_contract(client, spec)
        live_ticker = await client.request_market_data(qualified_contract, market_data_type=1)
        live_errors = getattr(live_ticker, "_etrader_market_data_errors", [])
        if client.ticker_has_value(live_ticker):
            live_data_mode = client.ticker_data_mode(live_ticker)
            if live_data_mode == "live":
                return {"ticker": live_ticker, "data_mode": "live"}
            if live_data_mode == "delayed":
                return {"ticker": live_ticker, "data_mode": "delayed"}

        # When the initial live request returns without prices and without any IB
        # entitlement/error details, a second delayed reqMktData request can hang
        # inside the underlying client call. Fail fast with a concrete unavailable
        # state instead of letting higher layers hit long tool timeouts.
        if not live_errors:
            raise ValueError(
                f"Live market data request returned no prices or entitlement details for "
                f"symbol={spec.symbol} (exchange={qualified_contract.exchange}, "
                f"primaryExchange={getattr(qualified_contract, 'primaryExchange', None)})"
            )

        delayed_ticker = await client.request_delayed_market_data_with_retry(
            qualified_contract,
            symbol=spec.symbol,
        )
        return {"ticker": delayed_ticker, "data_mode": "delayed"}

    async def historical_bars(
        self,
        client,
        spec: InstrumentContractSpec,
        *,
        timeframe: str,
        duration: str,
        what_to_show: str,
        use_rth: bool,
    ) -> list[object]:
        qualified_contract = await self.qualify_contract(client, spec)
        return await client.request_historical_bars(
            qualified_contract,
            symbol=spec.symbol,
            timeframe=timeframe,
            duration=duration,
            what_to_show=what_to_show,
            use_rth=use_rth,
        )

    async def place_order(
        self,
        client,
        spec: InstrumentContractSpec,
        *,
        action: str,
        quantity: float,
        order_type: str,
        limit_price: float | None,
        stop_price: float | None,
        time_in_force: str,
        binding: tuple[int, str],
        expected_con_id: int,
        broker_reference: str,
        market_quote_times: tuple[datetime | None, datetime | None] | None = None,
        account_observed_at: datetime | None = None,
        fx_quote_times: tuple[tuple[int, datetime | None, datetime | None], ...] | None = None,
    ):
        qualified_contract = await self.qualify_contract(client, spec)
        client._assert_expected_contract(qualified_contract, expected_con_id, "STK")
        order = Order()
        order.action = action
        order.totalQuantity = quantity
        order.orderType = order_type
        order.tif = time_in_force
        if order_type == "LMT":
            order.lmtPrice = limit_price
        if order_type == "STP":
            order.auxPrice = stop_price
        if order_type == "STP LMT":
            order.lmtPrice = limit_price
            order.auxPrice = stop_price
        return client._place_bound_paper_order(qualified_contract, order, binding, f"{broker_reference}-0", market_quote_times=market_quote_times,
            account_observed_at=account_observed_at, fx_quote_times=fx_quote_times, require_account_observation=True)

    async def place_bracket_order(
        self,
        client,
        spec: InstrumentContractSpec,
        *,
        action: str,
        quantity: float,
        entry_limit_price: float,
        take_profit_price: float,
        stop_loss_price: float,
        time_in_force: str,
        binding: tuple[int, str],
        expected_con_id: int,
        broker_reference: str,
        account_observed_at: datetime | None = None,
        fx_quote_times: tuple[tuple[int, datetime | None, datetime | None], ...] | None = None,
    ):
        qualified_contract = await self.qualify_contract(client, spec)
        client._assert_expected_contract(qualified_contract, expected_con_id, "STK")
        orders = client.ib.bracketOrder(
            action=action,
            quantity=quantity,
            limitPrice=entry_limit_price,
            takeProfitPrice=take_profit_price,
            stopLossPrice=stop_loss_price,
        )
        # Reject any OCA-labelled bracket before sending its first leg.
        if any(getattr(order, "ocaGroup", "") for order in orders):
            from app.services.oca_safety import require_verified_oca_controls
            require_verified_oca_controls()
        trades: list = []
        for index, order in enumerate(orders):
            order.tif = time_in_force
            trades.append(client._place_bound_paper_order(qualified_contract, order, binding, f"{broker_reference}-{index}",
                account_observed_at=account_observed_at, fx_quote_times=fx_quote_times if index == 0 else None,
                require_account_observation=(index == 0)))
        return trades

    async def place_position_exit_oca(
        self,
        client,
        spec: InstrumentContractSpec,
        *,
        quantity: float,
        take_profit_price: float,
        stop_loss_price: float,
        time_in_force: str,
        binding: tuple[int, str],
        expected_con_id: int,
        broker_reference: str,
    ):
        from app.services.oca_safety import require_verified_oca_controls
        require_verified_oca_controls(broker_reference, binding)
        qualified_contract = await self.qualify_contract(client, spec)
        client._assert_expected_contract(qualified_contract, expected_con_id, "STK")
        oca_group = f"etrader-exit-{spec.symbol}-{uuid4()}"

        take_profit = Order()
        take_profit.action = "SELL"
        take_profit.totalQuantity = quantity
        take_profit.orderType = "LMT"
        take_profit.lmtPrice = take_profit_price
        take_profit.tif = time_in_force
        take_profit.ocaGroup = oca_group
        take_profit.ocaType = 1

        stop_loss = Order()
        stop_loss.action = "SELL"
        stop_loss.totalQuantity = quantity
        stop_loss.orderType = "STP"
        stop_loss.auxPrice = stop_loss_price
        stop_loss.tif = time_in_force
        stop_loss.ocaGroup = oca_group
        stop_loss.ocaType = 1

        tp_trade = client._place_bound_paper_order(qualified_contract, take_profit, binding, f"{broker_reference}-0")
        sl_trade = client._place_bound_paper_order(qualified_contract, stop_loss, binding, f"{broker_reference}-1")
        return oca_group, tp_trade, sl_trade
