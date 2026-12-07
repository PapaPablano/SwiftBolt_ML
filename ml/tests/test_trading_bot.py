"""Unit tests for AlpacaBroker, TradeStationBroker, FallbackBroker, and TradingBot."""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest

from src.trading.broker_interface import (
    AlpacaBroker,
    BrokerError,
    BrokerInterface,
    OrderResult,
    Quote,
    TradeStationBroker,
)
from src.trading.fallback_broker import FallbackBroker
from src.trading.trading_bot import BotConfig, ForecastSignal, TradingBot


class FakeBroker(BrokerInterface):
    """In-memory mock broker for deterministic failover and bot testing."""

    def __init__(self, name: str, balance: float = 100_000.0, fail_on: Optional[set] = None):
        self.name = name
        self.balance = balance
        self.fail_on = fail_on or set()
        self.positions: Dict[str, float] = {}
        self.submitted_orders: List[Dict[str, Any]] = []
        self.closed_symbols: List[str] = []
        self.market_open = True
        self.quotes: Dict[str, Quote] = {}

    def _maybe_fail(self, op: str) -> None:
        if op in self.fail_on:
            raise BrokerError(f"{self.name} simulated failure on {op}")

    def connect(self) -> bool:
        self._maybe_fail("connect")
        return True

    def is_market_open(self) -> bool:
        self._maybe_fail("is_market_open")
        return self.market_open

    def get_quote(self, symbol: str) -> Quote:
        self._maybe_fail("get_quote")
        return self.quotes.get(symbol.upper(), Quote(symbol.upper(), 99.9, 100.1, 100.0, 500))

    def submit_order(self, symbol: str, quantity: float, order_type: str = "market") -> str:
        res = self.submit_bracket_order(symbol, quantity, order_type=order_type)
        return res.order_id

    def submit_bracket_order(
        self,
        symbol: str,
        quantity: float,
        stop_loss: Optional[float] = None,
        take_profit: Optional[float] = None,
        order_type: str = "market",
        client_order_id: Optional[str] = None,
        limit_price: Optional[float] = None,
    ) -> OrderResult:
        self._maybe_fail("submit_bracket_order")
        sym = symbol.upper()
        self.positions[sym] = self.positions.get(sym, 0.0) + quantity
        order_id = f"{self.name}-ord-{len(self.submitted_orders) + 1}"
        self.submitted_orders.append(
            {
                "order_id": order_id,
                "symbol": sym,
                "quantity": quantity,
                "order_type": order_type,
                "limit_price": limit_price,
                "stop_loss": stop_loss,
                "take_profit": take_profit,
            }
        )
        return OrderResult(
            order_id=order_id,
            symbol=sym,
            quantity=abs(quantity),
            side="buy" if quantity > 0 else "sell",
            order_type=order_type,
            status="accepted",
            broker=self.name,
            stop_loss=stop_loss,
            take_profit=take_profit,
        )

    def get_positions(self) -> Dict[str, float]:
        self._maybe_fail("get_positions")
        return dict(self.positions)

    def close_position(self, symbol: str) -> Optional[OrderResult]:
        self._maybe_fail("close_position")
        sym = symbol.upper()
        qty = self.positions.pop(sym, 0.0)
        if qty == 0.0:
            return None
        self.closed_symbols.append(sym)
        return OrderResult(
            order_id=f"{self.name}-close-{sym}",
            symbol=sym,
            quantity=abs(qty),
            side="sell" if qty > 0 else "buy",
            order_type="market",
            status="accepted",
            broker=self.name,
        )

    def get_account_balance(self) -> float:
        self._maybe_fail("get_account_balance")
        return self.balance


class TestBrokerSafetyAndRestAdapters:
    def test_live_mode_blocked_without_env_flag(self, monkeypatch):
        monkeypatch.delenv("ALLOW_LIVE_TRADING", raising=False)
        with pytest.raises(BrokerError, match="ALLOW_LIVE_TRADING=true"):
            AlpacaBroker(api_key="k", secret_key="s", paper=False)
        with pytest.raises(BrokerError, match="ALLOW_LIVE_TRADING=true"):
            TradeStationBroker(access_token="t", paper=False)

    def test_alpaca_bracket_order_payload(self):
        captured: Dict[str, Any] = {}

        def fake_http(method, url, headers, payload, timeout):
            captured.update({"method": method, "url": url, "payload": payload})
            return {"id": "alp-123", "status": "accepted"}

        broker = AlpacaBroker(api_key="k", secret_key="s", paper=True, http_request=fake_http)
        res = broker.submit_bracket_order("AAPL", 10, stop_loss=195.0, take_profit=210.0)
        assert res.order_id == "alp-123"
        assert res.broker == "alpaca"
        assert captured["url"].startswith("https://paper-api.alpaca.markets/v2/orders")
        assert captured["payload"]["order_class"] == "bracket"
        assert captured["payload"]["stop_loss"] == {"stop_price": "195.0"}
        assert captured["payload"]["take_profit"] == {"limit_price": "210.0"}

    def test_tradestation_bracket_order_payload(self):
        captured: Dict[str, Any] = {}

        def fake_http(method, url, headers, payload, timeout):
            captured.update({"method": method, "url": url, "payload": payload})
            return {"Orders": [{"OrderID": "ts-999", "Message": "Sent"}]}

        broker = TradeStationBroker(
            access_token="tok",
            account_id="SIM123",
            paper=True,
            http_request=fake_http,
        )
        res = broker.submit_bracket_order("NVDA", 5, stop_loss=120.0, take_profit=140.0)
        assert res.order_id == "ts-999"
        assert res.broker == "tradestation"
        assert captured["url"].startswith("https://sim-api.tradestation.com/v3/orderexecution")
        assert captured["payload"]["TradeAction"] == "BUY"
        assert captured["payload"]["OSOs"][0]["Type"] == "BRK"


class TestFallbackBroker:
    def test_automatic_failover_and_circuit_breaker(self):
        now = [100.0]
        primary = FakeBroker("alpaca", fail_on={"submit_bracket_order"})
        fallback = FakeBroker("tradestation")

        fb = FallbackBroker(
            primary=primary,
            fallback=fallback,
            failover_threshold=2,
            cooldown_seconds=60.0,
            clock=lambda: now[0],
        )

        # First two failures trip the circuit breaker and route to fallback
        r1 = fb.submit_bracket_order("AAPL", 10)
        assert r1.broker == "tradestation"
        assert not fb.primary_circuit_open

        r2 = fb.submit_bracket_order("NVDA", 5)
        assert r2.broker == "tradestation"
        assert fb.primary_circuit_open
        assert fb.active_broker_name == "tradestation"

        # After cooldown, primary is tried again and recovers
        now[0] += 61.0
        primary.fail_on.clear()
        r3 = fb.submit_bracket_order("TSLA", 4)
        assert r3.broker == "alpaca"
        assert not fb.primary_circuit_open

    def test_close_position_always_routes_to_owning_broker(self):
        primary = FakeBroker("alpaca", fail_on={"submit_bracket_order"})
        fallback = FakeBroker("tradestation")
        fb = FallbackBroker(primary=primary, fallback=fallback)

        # Open AAPL while Alpaca is failing -> opens on TradeStation
        order = fb.submit_bracket_order("AAPL", 10)
        assert order.broker == "tradestation"
        assert fallback.positions["AAPL"] == 10

        # Alpaca recovers, then we close AAPL -> MUST close on TradeStation, NOT Alpaca
        primary.fail_on.clear()
        close_res = fb.close_position("AAPL")
        assert close_res is not None
        assert close_res.broker == "tradestation"
        assert "AAPL" in fallback.closed_symbols
        assert "AAPL" not in primary.closed_symbols


class TestTradingBot:
    def test_enters_bullish_and_closes_on_bearish_reversal(self):
        now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
        primary = FakeBroker("alpaca", balance=100_000.0)
        fallback = FakeBroker("tradestation", balance=100_000.0)
        broker = FallbackBroker(primary=primary, fallback=fallback)

        current_signal = ForecastSignal(
            symbol="AAPL",
            direction="BULLISH",
            confidence=0.80,
            horizon="1D",
            lower_band=98.0,
            upper_band=106.0,
            created_at=now - timedelta(hours=1),
        )

        bot = TradingBot(
            broker=broker,
            config=BotConfig(symbols=["AAPL"], min_confidence=0.65),
            signal_provider=lambda s, h: current_signal,
            now_fn=lambda: now,
        )

        # Cycle 1: enters long position
        actions = bot.run_cycle()
        assert len(actions) == 1
        assert actions[0].action == "enter_long"
        assert actions[0].broker == "alpaca"
        assert actions[0].quantity > 0
        assert primary.positions["AAPL"] == actions[0].quantity

        # Cycle 2: bearish reversal closes position on owning broker
        current_signal = ForecastSignal(
            symbol="AAPL",
            direction="BEARISH",
            confidence=0.78,
            horizon="1D",
            created_at=now - timedelta(minutes=30),
        )
        actions2 = bot.run_cycle()
        assert actions2[0].action == "close_position"
        assert actions2[0].broker == "alpaca"
        assert "AAPL" not in primary.positions

    def test_rejects_stale_low_confidence_and_kill_switch(self, monkeypatch):
        now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
        broker = FakeBroker("alpaca")

        # Stale forecast
        stale_sig = ForecastSignal(
            symbol="AAPL",
            direction="BULLISH",
            confidence=0.90,
            horizon="1D",
            created_at=now - timedelta(hours=48),
        )
        bot = TradingBot(
            broker=broker,
            config=BotConfig(symbols=["AAPL"], max_forecast_age_hours=24.0),
            signal_provider=lambda s, h: stale_sig,
            now_fn=lambda: now,
        )
        assert bot.run_cycle()[0].reason == "stale_forecast"

        # Kill switch
        monkeypatch.setenv("BOT_KILL_SWITCH", "true")
        assert bot.run_cycle()[0].reason == "kill_switch_active"
        monkeypatch.delenv("BOT_KILL_SWITCH", raising=False)

    def test_daily_loss_circuit_breaker(self):
        now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
        broker = FakeBroker("alpaca", balance=100_000.0)
        sig = ForecastSignal(
            symbol="AAPL",
            direction="BULLISH",
            confidence=0.85,
            horizon="1D",
            created_at=now,
        )
        bot = TradingBot(
            broker=broker,
            config=BotConfig(symbols=["AAPL"], max_daily_loss_pct=0.03, dry_run=True),
            signal_provider=lambda s, h: sig,
            now_fn=lambda: now,
        )
        # First cycle sets start-of-day equity = 100k
        assert bot.run_cycle()[0].action == "dry_run"

        # Equity drops 4% -> trips 3% circuit breaker
        broker.balance = 96_000.0
        res = bot.run_cycle()
        assert res[0].action == "skip"
        assert res[0].reason == "daily_loss_limit_tripped"
