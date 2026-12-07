"""Event-driven WebSocket bar & fill stream handler with REST polling fallback.

Parses Alpaca WebSocket bar-close (`T == "b"`) and trade-update (`stream == "trade_updates"`)
events to trigger immediate single-symbol evaluation and update `BotStateStore` on fills,
with exponential backoff reconnect and graceful fallback to polling.
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from src.trading.state_store import BotStateStore
from src.trading.trading_bot import CycleAction, TradingBot

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BarEvent:
    """Normalized bar-close event from a WebSocket feed."""

    symbol: str
    open: float
    high: float
    low: float
    close: float
    volume: float
    timestamp: str


@dataclass(frozen=True)
class FillEvent:
    """Normalized order fill/cancel event from a broker trade-updates stream."""

    event: str  # "fill", "partial_fill", "canceled", "rejected"
    symbol: str
    order_id: str
    client_order_id: Optional[str]
    side: str
    filled_qty: float
    filled_avg_price: Optional[float]
    broker: str = "alpaca"


def parse_alpaca_bar_message(raw: Dict[str, Any]) -> Optional[BarEvent]:
    """Parse an Alpaca v2 bar message (`T == 'b'`) into a BarEvent."""
    if raw.get("T") != "b" or not raw.get("S"):
        return None
    return BarEvent(
        symbol=str(raw["S"]).upper(),
        open=float(raw.get("o", 0.0)),
        high=float(raw.get("h", 0.0)),
        low=float(raw.get("l", 0.0)),
        close=float(raw.get("c", 0.0)),
        volume=float(raw.get("v", 0.0)),
        timestamp=str(raw.get("t", "")),
    )


def parse_alpaca_trade_update(raw: Dict[str, Any]) -> Optional[FillEvent]:
    """Parse an Alpaca trade_updates WebSocket payload into a FillEvent."""
    if raw.get("stream") != "trade_updates":
        return None
    data = raw.get("data") or {}
    order = data.get("order") or {}
    symbol = str(order.get("symbol", "")).upper()
    if not symbol:
        return None
    avg_price = order.get("filled_avg_price")
    return FillEvent(
        event=str(data.get("event", "")).lower(),
        symbol=symbol,
        order_id=str(order.get("id", "")),
        client_order_id=order.get("client_order_id"),
        side=str(order.get("side", "")).lower(),
        filled_qty=float(order.get("filled_qty", 0.0) or 0.0),
        filled_avg_price=float(avg_price) if avg_price is not None else None,
        broker="alpaca",
    )


class EventDrivenTradingLoop:
    """Dispatches WebSocket bar-close and fill events into TradingBot + BotStateStore."""

    def __init__(
        self,
        bot: TradingBot,
        state_store: Optional[BotStateStore] = None,
        on_action: Optional[Callable[[CycleAction], None]] = None,
    ):
        self.bot = bot
        self.state_store = state_store or bot.state_store
        self._on_action = on_action
        self.events_processed: int = 0

    def handle_raw_message(self, payload_text: str) -> List[CycleAction]:
        """Process a raw JSON WebSocket frame (single dict or list of dicts)."""
        parsed = json.loads(payload_text)
        messages = parsed if isinstance(parsed, list) else [parsed]
        all_actions: List[CycleAction] = []

        for msg in messages:
            if not isinstance(msg, dict):
                continue

            bar = parse_alpaca_bar_message(msg)
            if bar is not None:
                all_actions.extend(self.on_bar_close(bar))
                continue

            fill = parse_alpaca_trade_update(msg)
            if fill is not None:
                self.on_fill_event(fill)

        return all_actions

    def on_bar_close(self, bar: BarEvent) -> List[CycleAction]:
        """Evaluate only the symbol whose bar just closed."""
        self.events_processed += 1
        sym = bar.symbol.upper()
        configured = {s.upper() for s in self.bot.config.symbols}
        if sym not in configured:
            return []

        original_symbols = self.bot.config.symbols
        try:
            self.bot.config.symbols = [sym]
            actions = self.bot.run_cycle()
        finally:
            self.bot.config.symbols = original_symbols

        if self._on_action:
            for act in actions:
                self._on_action(act)
        return actions

    def on_fill_event(self, fill: FillEvent) -> None:
        """Sync instant broker fill notifications into BotStateStore."""
        self.events_processed += 1
        if self.state_store is None:
            return
        if fill.event == "fill":
            if fill.client_order_id:
                self.state_store.record_order(
                    client_order_id=fill.client_order_id,
                    broker_order_id=fill.order_id,
                    broker=fill.broker,
                    symbol=fill.symbol,
                    side=fill.side,
                    quantity=fill.filled_qty,
                    status="filled",
                )
            logger.info(
                "[EventLoop] Fill synced: %s %s qty=%.4f @ %s (%s)",
                fill.side.upper(),
                fill.symbol,
                fill.filled_qty,
                fill.filled_avg_price,
                fill.broker,
            )

    async def run_with_fallback(
        self,
        ws_url: str,
        api_key: str,
        secret_key: str,
        poll_interval_seconds: float = 60.0,
        max_reconnects: int = 5,
    ) -> None:
        """Connect to Alpaca WebSocket stream; fall back to REST polling if unavailable."""
        try:
            import websockets  # type: ignore
        except ImportError:
            logger.warning(
                "[EventLoop] 'websockets' package not installed — falling back to REST polling"
            )
            while True:
                self.bot.run_cycle()
                await asyncio.sleep(poll_interval_seconds)

        attempt = 0
        while attempt < max_reconnects:
            try:
                async with websockets.connect(ws_url, ping_interval=20) as ws:
                    await ws.send(
                        json.dumps({"action": "auth", "key": api_key, "secret": secret_key})
                    )
                    await ws.send(
                        json.dumps({"action": "subscribe", "bars": self.bot.config.symbols})
                    )
                    attempt = 0
                    async for raw in ws:
                        self.handle_raw_message(str(raw))
            except Exception as exc:
                attempt += 1
                backoff = min(60.0, 2.0**attempt)
                logger.warning(
                    "[EventLoop] WebSocket disconnected (%s); reconnect %d/%d in %.0fs",
                    exc,
                    attempt,
                    max_reconnects,
                    backoff,
                )
                await asyncio.sleep(backoff)

        logger.error("[EventLoop] Max WebSocket reconnects reached — falling back to REST polling")
        while True:
            self.bot.run_cycle()
            await asyncio.sleep(poll_interval_seconds)
