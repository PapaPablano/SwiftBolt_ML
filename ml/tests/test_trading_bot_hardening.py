"""Unit tests for Track 5 trading bot hardening: persistence, idempotency, and DB kill switch."""

from datetime import datetime, timezone

from src.trading.fallback_broker import FallbackBroker
from src.trading.state_store import BotStateStore, make_client_order_id
from src.trading.trading_bot import BotConfig, ForecastSignal, TradingBot
from tests.test_trading_bot import FakeBroker


def test_position_broker_ownership_survives_restart(tmp_path):
    db_file = str(tmp_path / "bot_state.db")
    store1 = BotStateStore(db_file)

    primary1 = FakeBroker("alpaca", fail_on={"submit_bracket_order"})
    fallback1 = FakeBroker("tradestation")
    fb1 = FallbackBroker(primary=primary1, fallback=fallback1, state_store=store1)

    # Open on fallback (TradeStation) while Alpaca is failing
    res = fb1.submit_bracket_order("AAPL", 10, client_order_id="cid-1")
    assert res.broker == "tradestation"
    store1.close()

    # Simulate full process restart with fresh broker & state store instances
    store2 = BotStateStore(db_file)
    primary2 = FakeBroker("alpaca")  # Alpaca is healthy again!
    fallback2 = FakeBroker("tradestation")
    fallback2.positions["AAPL"] = 10
    fb2 = FallbackBroker(primary=primary2, fallback=fallback2, state_store=store2)

    assert fb2.position_broker_map["AAPL"] == "tradestation"
    close_res = fb2.close_position("AAPL")
    assert close_res is not None
    assert close_res.broker == "tradestation"
    assert "AAPL" in fallback2.closed_symbols
    assert store2.load_position_owners() == {}
    store2.close()


def test_client_order_id_deduplicates_retries(tmp_path):
    store = BotStateStore(str(tmp_path / "bot_state.db"))
    primary = FakeBroker("alpaca")
    fallback = FakeBroker("tradestation")
    fb = FallbackBroker(primary=primary, fallback=fallback, state_store=store)

    cid = make_client_order_id("NVDA", "buy", "1D", "2026-12-06")
    r1 = fb.submit_bracket_order("NVDA", 5, client_order_id=cid)
    r2 = fb.submit_bracket_order("NVDA", 5, client_order_id=cid)

    assert r1.order_id == r2.order_id
    assert r2.status == "deduplicated"
    assert len(primary.submitted_orders) == 1  # Broker only called ONCE!
    store.close()


def test_persistent_sqlite_kill_switch_halts_bot(tmp_path):
    store = BotStateStore(str(tmp_path / "bot_state.db"))
    store.set_kill_switch(True)

    now = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
    broker = FakeBroker("alpaca")
    sig = ForecastSignal(
        symbol="AAPL", direction="BULLISH", confidence=0.90, horizon="1D", created_at=now
    )
    bot = TradingBot(
        broker=broker,
        config=BotConfig(symbols=["AAPL"]),
        signal_provider=lambda s, h: sig,
        now_fn=lambda: now,
        state_store=store,
    )

    actions = bot.run_cycle()
    assert actions[0].action == "skip"
    assert actions[0].reason == "kill_switch_active"
    assert len(broker.submitted_orders) == 0
    store.close()
