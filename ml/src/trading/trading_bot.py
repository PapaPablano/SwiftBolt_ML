"""Autonomous dual-broker trading bot (Alpaca primary + TradeStation fallback).

Defaults strictly to paper/simulated trading (`paper=True`).
Reads ML forecasts from the SwiftBolt Edge Function (`get-multi-horizon-forecasts`),
applies freshness, confidence, position-limit, and daily drawdown risk guardrails,
and routes bracket orders through `FallbackBroker`.

Usage:
    # Single dry-run cycle (paper mode, logs decisions without submitting orders)
    python -m src.trading.trading_bot --symbols AAPL,NVDA,TSLA --once --dry-run

    # Single paper-trading cycle (Alpaca primary -> TradeStation SIM fallback)
    python -m src.trading.trading_bot --symbols AAPL,NVDA,TSLA --once

    # Continuous daemon polling every 60 seconds during market hours
    python -m src.trading.trading_bot --symbols AAPL,NVDA,TSLA --loop --interval 60
"""

import argparse
import logging
import math
import os
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from src.trading.broker_interface import (
    AlpacaBroker,
    BrokerError,
    BrokerInterface,
    OrderResult,
    TradeStationBroker,
    _default_http_request,
)
from src.trading.fallback_broker import FallbackBroker
from src.trading.state_store import BotStateStore, make_client_order_id

logger = logging.getLogger(__name__)


@dataclass
class BotConfig:
    """Configuration and risk guardrails for the autonomous trading bot."""

    symbols: List[str] = field(default_factory=lambda: ["AAPL", "NVDA", "TSLA"])
    horizon: str = "1D"
    min_confidence: float = 0.65
    max_forecast_age_hours: float = 24.0
    max_positions: int = 5
    risk_per_trade_pct: float = 0.01  # 1% account equity risked per trade
    max_position_pct: float = 0.10  # 10% max notional per position
    stop_loss_pct: float = 0.02  # 2% default stop-loss distance
    take_profit_pct: float = 0.04  # 4% default take-profit distance
    max_daily_loss_pct: float = 0.03  # 3% daily drawdown circuit breaker
    allow_short: bool = False
    paper: bool = True
    dry_run: bool = False
    ignore_market_hours: bool = False
    primary_broker: str = "alpaca"
    use_marketable_limit: bool = False
    limit_slippage_bps: float = 15.0


@dataclass
class ForecastSignal:
    """Normalized ML forecast signal for a single symbol."""

    symbol: str
    direction: str  # "BULLISH", "BEARISH", "NEUTRAL"
    confidence: float  # 0.0 .. 1.0
    horizon: str
    target_price: Optional[float] = None
    lower_band: Optional[float] = None
    upper_band: Optional[float] = None
    created_at: Optional[datetime] = None


@dataclass
class CycleAction:
    """Audit record of a single symbol decision during a bot cycle."""

    symbol: str
    action: str  # "enter_long", "enter_short", "close_position", "skip", "dry_run", "error"
    reason: str
    broker: Optional[str] = None
    order_id: Optional[str] = None
    quantity: float = 0.0
    price: Optional[float] = None


SignalProvider = Callable[[str, str], Optional[ForecastSignal]]


def _parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_edge_forecast(symbol: str, horizon: str = "1D") -> Optional[ForecastSignal]:
    """Fetch consensus ML forecast from the Supabase `get-multi-horizon-forecasts` Edge Function."""
    supabase_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    anon_key = os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_SERVICE_KEY") or ""
    if not supabase_url:
        raise BrokerError("SUPABASE_URL must be set to fetch ML forecasts")

    url = (
        f"{supabase_url}/functions/v1/get-multi-horizon-forecasts"
        f"?symbol={urllib.parse.quote(symbol.upper())}&mode=consensus"
    )
    headers: Dict[str, str] = {"Accept": "application/json"}
    if anon_key:
        headers["apikey"] = anon_key
        headers["Authorization"] = f"Bearer {anon_key}"

    data = _default_http_request("GET", url, headers, None, 15.0)
    consensus_list: List[Dict[str, Any]] = data.get("consensus", []) or []
    target_horizon = horizon.upper()

    match = next(
        (c for c in consensus_list if str(c.get("horizon", "")).upper() == target_horizon),
        consensus_list[0] if consensus_list else None,
    )
    if not match:
        return None

    raw_conf = float(match.get("confidence", 0.0) or 0.0)
    confidence = raw_conf / 100.0 if raw_conf > 1.0 else raw_conf
    return ForecastSignal(
        symbol=symbol.upper(),
        direction=str(match.get("direction", "NEUTRAL")).upper(),
        confidence=confidence,
        horizon=str(match.get("horizon", target_horizon)).upper(),
        target_price=float(match["target"]) if match.get("target") is not None else None,
        lower_band=float(match["lower"]) if match.get("lower") is not None else None,
        upper_band=float(match["upper"]) if match.get("upper") is not None else None,
        created_at=_parse_iso_dt(match.get("createdAt") or data.get("asOf")),
    )


def build_dual_broker(
    paper: bool = True,
    primary_broker: str = "alpaca",
    failover_threshold: int = 3,
    cooldown_seconds: float = 300.0,
) -> FallbackBroker:
    """Construct Alpaca + TradeStation FallbackBroker pair."""
    alpaca = AlpacaBroker(paper=paper)
    tradestation = TradeStationBroker(paper=paper)
    if primary_broker.lower() == "tradestation":
        return FallbackBroker(
            primary=tradestation,
            fallback=alpaca,
            failover_threshold=failover_threshold,
            cooldown_seconds=cooldown_seconds,
        )
    return FallbackBroker(
        primary=alpaca,
        fallback=tradestation,
        failover_threshold=failover_threshold,
        cooldown_seconds=cooldown_seconds,
    )


class TradingBot:
    """Autonomous signal-to-execution trading bot with risk guardrails and broker failover."""

    def __init__(
        self,
        broker: BrokerInterface,
        config: Optional[BotConfig] = None,
        signal_provider: Optional[SignalProvider] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
        state_store: Optional[BotStateStore] = None,
    ):
        self.broker = broker
        self.config = config or BotConfig()
        self.signal_provider = signal_provider or fetch_edge_forecast
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.state_store = state_store
        self.start_of_day_equity: Optional[float] = None
        self._sod_date: Optional[str] = None

    def is_kill_switch_active(self) -> bool:
        """Check global emergency kill switch via env var or persistent state store."""
        if os.getenv("BOT_KILL_SWITCH", "").lower() in ("1", "true", "yes"):
            return True
        if self.state_store is not None and self.state_store.is_kill_switch_active():
            return True
        return False

    def _check_daily_drawdown(self, current_equity: float) -> bool:
        """Return True if daily drawdown circuit breaker has tripped."""
        today = self._now().strftime("%Y-%m-%d")
        if self._sod_date != today or self.start_of_day_equity is None:
            self._sod_date = today
            self.start_of_day_equity = current_equity
            return False
        if self.start_of_day_equity <= 0:
            return False
        drawdown = (self.start_of_day_equity - current_equity) / self.start_of_day_equity
        return drawdown >= self.config.max_daily_loss_pct

    def _is_signal_fresh(self, signal: ForecastSignal) -> bool:
        if signal.created_at is None:
            return True
        age_hours = (self._now() - signal.created_at).total_seconds() / 3600.0
        return age_hours <= self.config.max_forecast_age_hours

    def _compute_order_params(
        self,
        price: float,
        equity: float,
        direction: str,
        signal: ForecastSignal,
    ) -> tuple[int, float, float]:
        """Compute share quantity, stop-loss, and take-profit prices."""
        is_long = direction == "BULLISH"
        if is_long:
            default_sl = price * (1.0 - self.config.stop_loss_pct)
            default_tp = price * (1.0 + self.config.take_profit_pct)
            stop_loss = (
                signal.lower_band
                if signal.lower_band is not None and 0 < signal.lower_band < price
                else default_sl
            )
            take_profit = (
                signal.upper_band
                if signal.upper_band is not None and signal.upper_band > price
                else default_tp
            )
        else:
            default_sl = price * (1.0 + self.config.stop_loss_pct)
            default_tp = price * (1.0 - self.config.take_profit_pct)
            stop_loss = (
                signal.upper_band
                if signal.upper_band is not None and signal.upper_band > price
                else default_sl
            )
            take_profit = (
                signal.lower_band
                if signal.lower_band is not None and 0 < signal.lower_band < price
                else default_tp
            )

        stop_distance = max(abs(price - stop_loss), price * 0.005)
        risk_dollars = equity * self.config.risk_per_trade_pct
        max_notional = equity * self.config.max_position_pct

        qty_by_risk = risk_dollars / stop_distance
        qty_by_notional = max_notional / price
        qty = int(math.floor(min(qty_by_risk, qty_by_notional)))
        return max(0, qty), round(stop_loss, 2), round(take_profit, 2)

    def run_cycle(self) -> List[CycleAction]:
        """Execute one full evaluation + order routing cycle across configured symbols."""
        actions: List[CycleAction] = []

        if self.is_kill_switch_active():
            logger.warning("[TradingBot] BOT_KILL_SWITCH is active — skipping cycle")
            return [CycleAction(symbol="*", action="skip", reason="kill_switch_active")]

        if not self.config.ignore_market_hours:
            try:
                if not self.broker.is_market_open():
                    logger.info("[TradingBot] Market is closed — skipping cycle")
                    return [CycleAction(symbol="*", action="skip", reason="market_closed")]
            except Exception as exc:
                logger.error("[TradingBot] Failed checking market clock: %s", exc)
                return [CycleAction(symbol="*", action="error", reason=f"clock_error: {exc}")]

        try:
            equity = self.broker.get_account_balance()
            positions = self.broker.get_positions()
        except Exception as exc:
            logger.error("[TradingBot] Failed fetching account/positions: %s", exc)
            return [CycleAction(symbol="*", action="error", reason=f"broker_state_error: {exc}")]

        if self._check_daily_drawdown(equity):
            logger.error(
                "[TradingBot] Daily loss circuit breaker tripped (equity=%.2f, sod=%.2f)",
                equity,
                self.start_of_day_equity or 0.0,
            )
            return [CycleAction(symbol="*", action="skip", reason="daily_loss_limit_tripped")]

        open_count = sum(1 for q in positions.values() if q != 0.0)

        for raw_symbol in self.config.symbols:
            symbol = raw_symbol.upper()
            try:
                signal = self.signal_provider(symbol, self.config.horizon)
            except Exception as exc:
                logger.error("[TradingBot] Signal fetch error for %s: %s", symbol, exc)
                actions.append(CycleAction(symbol=symbol, action="error", reason=str(exc)))
                continue

            if signal is None:
                actions.append(CycleAction(symbol=symbol, action="skip", reason="no_signal"))
                continue

            if not self._is_signal_fresh(signal):
                actions.append(CycleAction(symbol=symbol, action="skip", reason="stale_forecast"))
                continue

            current_qty = positions.get(symbol, 0.0)

            # Exit logic if open position conflicts with a high-confidence opposite signal
            if (
                current_qty > 0
                and signal.direction == "BEARISH"
                and signal.confidence >= self.config.min_confidence
            ):
                if self.config.dry_run:
                    actions.append(
                        CycleAction(
                            symbol=symbol,
                            action="dry_run",
                            reason="would_close_long_on_bearish_reversal",
                            quantity=current_qty,
                        )
                    )
                else:
                    res: Optional[OrderResult] = self.broker.close_position(symbol)
                    open_count = max(0, open_count - 1)
                    actions.append(
                        CycleAction(
                            symbol=symbol,
                            action="close_position",
                            reason="bearish_reversal",
                            broker=res.broker if res else None,
                            order_id=res.order_id if res else None,
                            quantity=current_qty,
                        )
                    )
                continue

            if (
                current_qty < 0
                and signal.direction == "BULLISH"
                and signal.confidence >= self.config.min_confidence
            ):
                if self.config.dry_run:
                    actions.append(
                        CycleAction(
                            symbol=symbol,
                            action="dry_run",
                            reason="would_close_short_on_bullish_reversal",
                            quantity=abs(current_qty),
                        )
                    )
                else:
                    res = self.broker.close_position(symbol)
                    open_count = max(0, open_count - 1)
                    actions.append(
                        CycleAction(
                            symbol=symbol,
                            action="close_position",
                            reason="bullish_reversal",
                            broker=res.broker if res else None,
                            order_id=res.order_id if res else None,
                            quantity=abs(current_qty),
                        )
                    )
                continue

            # Skip if already holding a position
            if current_qty != 0.0:
                actions.append(
                    CycleAction(symbol=symbol, action="skip", reason="position_already_open")
                )
                continue

            # Confidence & direction gates
            if signal.confidence < self.config.min_confidence:
                actions.append(
                    CycleAction(
                        symbol=symbol,
                        action="skip",
                        reason=f"low_confidence ({signal.confidence:.2f} < {self.config.min_confidence:.2f})",
                    )
                )
                continue

            if signal.direction == "NEUTRAL":
                actions.append(CycleAction(symbol=symbol, action="skip", reason="neutral_signal"))
                continue

            if signal.direction == "BEARISH" and not self.config.allow_short:
                actions.append(
                    CycleAction(symbol=symbol, action="skip", reason="shorting_disabled")
                )
                continue

            if open_count >= self.config.max_positions:
                actions.append(
                    CycleAction(symbol=symbol, action="skip", reason="max_positions_reached")
                )
                continue

            # Quote + position sizing
            quote = self.broker.get_quote(symbol)
            price = quote.last if quote.last > 0 else quote.ask
            if price <= 0:
                actions.append(
                    CycleAction(symbol=symbol, action="skip", reason="invalid_quote_price")
                )
                continue

            qty, stop_loss, take_profit = self._compute_order_params(
                price=price,
                equity=equity,
                direction=signal.direction,
                signal=signal,
            )
            if qty <= 0:
                actions.append(
                    CycleAction(symbol=symbol, action="skip", reason="computed_qty_zero")
                )
                continue

            signed_qty = float(qty) if signal.direction == "BULLISH" else -float(qty)
            action_name = "enter_long" if signed_qty > 0 else "enter_short"

            if self.config.dry_run:
                actions.append(
                    CycleAction(
                        symbol=symbol,
                        action="dry_run",
                        reason=f"would_{action_name} sl={stop_loss} tp={take_profit}",
                        quantity=signed_qty,
                        price=price,
                    )
                )
                continue

            try:
                bucket = self._now().strftime("%Y-%m-%d-%H")
                client_order_id = make_client_order_id(
                    symbol=symbol,
                    side="buy" if signed_qty > 0 else "sell",
                    horizon=self.config.horizon,
                    bucket=bucket,
                )
                order_type = "market"
                limit_price: Optional[float] = None
                if self.config.use_marketable_limit:
                    order_type = "limit"
                    slip = self.config.limit_slippage_bps / 10_000.0
                    if signed_qty > 0:
                        ref = quote.ask if quote.ask > 0 else price
                        limit_price = round(ref * (1.0 + slip), 2)
                    else:
                        ref = quote.bid if quote.bid > 0 else price
                        limit_price = round(ref * (1.0 - slip), 2)

                order = self.broker.submit_bracket_order(
                    symbol=symbol,
                    quantity=signed_qty,
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                    order_type=order_type,
                    client_order_id=client_order_id,
                    limit_price=limit_price,
                )
                open_count += 1
                positions[symbol] = signed_qty
                actions.append(
                    CycleAction(
                        symbol=symbol,
                        action=action_name,
                        reason=f"conf={signal.confidence:.2f} sl={stop_loss} tp={take_profit}",
                        broker=order.broker,
                        order_id=order.order_id,
                        quantity=signed_qty,
                        price=price,
                    )
                )
            except Exception as exc:
                logger.error("[TradingBot] Order failed for %s: %s", symbol, exc)
                actions.append(CycleAction(symbol=symbol, action="error", reason=str(exc)))

        return actions


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="SwiftBolt Dual-Broker Paper Trading Bot")
    parser.add_argument(
        "--symbols",
        default="AAPL,NVDA,TSLA,AMD,MSFT",
        help="Comma-separated list of tickers to monitor",
    )
    parser.add_argument("--horizon", default="1D", help="ML forecast horizon (default: 1D)")
    parser.add_argument(
        "--min-confidence", type=float, default=0.65, help="Minimum forecast confidence (0-1)"
    )
    parser.add_argument(
        "--primary",
        choices=["alpaca", "tradestation"],
        default="alpaca",
        help="Primary broker (other is used as automatic fallback)",
    )
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    parser.add_argument("--loop", action="store_true", help="Run continuously on an interval")
    parser.add_argument("--interval", type=int, default=60, help="Seconds between cycles in --loop")
    parser.add_argument(
        "--dry-run", action="store_true", help="Log decisions without placing orders"
    )
    parser.add_argument(
        "--ignore-market-hours",
        action="store_true",
        help="Evaluate even when market clock reports closed (useful for testing)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable LIVE trading (requires ALLOW_LIVE_TRADING=true env var)",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    args = _parse_args()
    paper = not args.live
    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    broker = build_dual_broker(paper=paper, primary_broker=args.primary)
    broker.connect()

    config = BotConfig(
        symbols=symbols,
        horizon=args.horizon,
        min_confidence=args.min_confidence,
        paper=paper,
        dry_run=args.dry_run,
        ignore_market_hours=args.ignore_market_hours,
        primary_broker=args.primary,
    )
    bot = TradingBot(broker=broker, config=config)

    logger.info(
        "Starting TradingBot: mode=%s primary=%s symbols=%s dry_run=%s",
        "PAPER" if paper else "LIVE",
        args.primary,
        symbols,
        args.dry_run,
    )

    if args.loop and not args.once:
        while True:
            results = bot.run_cycle()
            for r in results:
                logger.info("CycleAction: %s", r)
            time.sleep(max(10, args.interval))
    else:
        results = bot.run_cycle()
        for r in results:
            logger.info("CycleAction: %s", r)


if __name__ == "__main__":
    main()
