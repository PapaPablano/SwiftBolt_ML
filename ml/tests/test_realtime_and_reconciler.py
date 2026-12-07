"""Unit tests for BrokerReconciler, EventDrivenTradingLoop, and marketable-limit orders."""

import json
from datetime import datetime, timezone

from src.trading.broker_interface import AlpacaBroker, Quote
from src.trading.fallback_broker import FallbackBroker
from src.trading.realtime_stream import EventDrivenTradingLoop
from src.trading.reconciler import BrokerReconciler
from src.trading.state_store import BotStateStore
from src.trading.trading_bot import BotConfig, ForecastSignal, TradingBot
from tests.test_trading_bot import FakeBroker


def test_reconciler_heals_orphaned_untracked_and_mismatched_positions(tmp_path):
    store = BotStateStore(str(tmp_path / "reconcile.db"))
    # Seed stale store state:
    # - AAPL recorded on alpaca, but already stopped out at broker (orphaned)
    # - NVDA recorded on alpaca, but actually open on tradestation (mismatch)
    # - TSLA open on tradestation, missing from store (untracked)
    store.set_position_owner("AAPL", "alpaca", 10)
    store.set_position_owner("NVDA", "alpaca", 5)

    alpaca = FakeBroker("alpaca")
    ts = FakeBroker("tradestation")
    ts.positions["NVDA"] = 5
    ts.positions["TSLA"] = 8

    fb = FallbackBroker(primary=alpaca, fallback=ts, state_store=store)
    alerts = []
    reconciler = BrokerReconciler(fb, store, alert_fn=lambda msg: (alerts.append(msg) or True))

    report = reconciler.reconcile()
    assert report.has_discrepancies is True
    assert report.orphaned_in_store == ["AAPL"]
    assert report.untracked_at_broker == {"TSLA": "tradestation"}
    assert report.owner_mismatches == {"NVDA": "alpaca -> tradestation"}
    assert len(alerts) == 1

    owners = store.load_position_owners()
    assert owners == {"NVDA": "tradestation", "TSLA": "tradestation"}
    assert fb.position_broker_map == {"NVDA": "tradestation", "TSLA": "tradestation"}
    store.close()


def test_event_driven_bar_close_and_fill_sync(tmp_path):
    store = BotStateStore(str(tmp_path / "events.db"))
    now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    primary = FakeBroker("alpaca", balance=100_000.0)
    fallback = FakeBroker("tradestation", balance=100_000.0)
    fb = FallbackBroker(primary=primary, fallback=fallback, state_store=store)

    sig = ForecastSignal(
        symbol="AAPL",
        direction="BULLISH",
        confidence=0.85,
        horizon="1D",
        created_at=now,
    )
    bot = TradingBot(
        broker=fb,
        config=BotConfig(symbols=["AAPL", "NVDA"]),
        signal_provider=lambda s, h: sig if s == "AAPL" else None,
        now_fn=lambda: now,
        state_store=store,
    )
    loop = EventDrivenTradingLoop(bot=bot, state_store=store)

    # Bar close for AAPL triggers single-symbol evaluation
    bar_frame = json.dumps(
        [
            {
                "T": "b",
                "S": "AAPL",
                "o": 199.0,
                "h": 201.0,
                "l": 198.5,
                "c": 200.0,
                "v": 15000,
                "t": "2026-12-06T15:00:00Z",
            }
        ]
    )
    actions = loop.handle_raw_message(bar_frame)
    assert len(actions) == 1
    assert actions[0].symbol == "AAPL"
    assert actions[0].action == "enter_long"

    # Fill event records filled status in ledger
    fill_frame = json.dumps(
        {
            "stream": "trade_updates",
            "data": {
                "event": "fill",
                "order": {
                    "id": "alp-ord-99",
                    "client_order_id": "cid-fill-1",
                    "symbol": "AAPL",
                    "side": "buy",
                    "filled_qty": "10",
                    "filled_avg_price": "200.05",
                },
            },
        }
    )
    loop.handle_raw_message(fill_frame)
    recorded = store.get_order_by_client_id("cid-fill-1")
    assert recorded is not None
    assert recorded["status"] == "filled"
    store.close()


def test_marketable_limit_order_caps_slippage():
    captured = {}

    def fake_http(method, url, headers, payload, timeout):
        captured.update({"payload": payload})
        return {"id": "alp-lim-1", "status": "accepted"}

    alpaca = AlpacaBroker(api_key="k", secret_key="s", paper=True, http_request=fake_http)
    res = alpaca.submit_bracket_order(
        "AAPL",
        10,
        stop_loss=195.0,
        take_profit=210.0,
        order_type="limit",
        limit_price=200.30,
    )
    assert res.order_id == "alp-lim-1"
    assert captured["payload"]["type"] == "limit"
    assert captured["payload"]["limit_price"] == "200.3"

    # Verify TradingBot computes marketable limit from ask + slippage bps
    now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    fake = FakeBroker("alpaca", balance=100_000.0)
    fake.quotes["AAPL"] = Quote("AAPL", bid=199.90, ask=200.00, last=199.95, volume=1000)
    sig = ForecastSignal(
        symbol="AAPL", direction="BULLISH", confidence=0.80, horizon="1D", created_at=now
    )
    bot = TradingBot(
        broker=fake,
        config=BotConfig(symbols=["AAPL"], use_marketable_limit=True, limit_slippage_bps=15.0),
        signal_provider=lambda s, h: sig,
        now_fn=lambda: now,
    )
    actions = bot.run_cycle()
    assert actions[0].action == "enter_long"
    assert fake.submitted_orders[0]["order_type"] == "limit"
    assert fake.submitted_orders[0]["limit_price"] == 200.30
