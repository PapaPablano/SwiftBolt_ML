"""Dual-broker failover wrapper (Alpaca primary -> TradeStation fallback).

Key safety invariants:
- New entries fail over automatically from primary to fallback when the primary
  errors or trips its circuit breaker.
- Position closes are ALWAYS routed to the specific broker that holds the open
  position, persisted via `BotStateStore` across restarts.
- Duplicate retries with the same `client_order_id` are deduplicated idempotently.
"""

import logging
import time
from typing import Callable, Dict, Optional, TypeVar

from src.trading.broker_interface import BrokerError, BrokerInterface, OrderResult, Quote
from src.trading.state_store import BotStateStore

logger = logging.getLogger(__name__)

T = TypeVar("T")


class FallbackBroker(BrokerInterface):
    """Routes orders and market data across primary + fallback brokers with circuit breaker."""

    name = "fallback"

    def __init__(
        self,
        primary: BrokerInterface,
        fallback: BrokerInterface,
        failover_threshold: int = 3,
        cooldown_seconds: float = 300.0,
        clock: Optional[Callable[[], float]] = None,
        state_store: Optional[BotStateStore] = None,
    ):
        self.primary = primary
        self.fallback = fallback
        self.failover_threshold = max(1, failover_threshold)
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self._clock = clock or time.monotonic
        self.state_store = state_store

        self._primary_failures = 0
        self._primary_open_until: float = 0.0
        self.position_broker_map: Dict[str, str] = (
            state_store.load_position_owners() if state_store is not None else {}
        )

    @property
    def primary_circuit_open(self) -> bool:
        """True when primary has tripped its failure threshold and is in cooldown."""
        return self._clock() < self._primary_open_until

    @property
    def active_broker_name(self) -> str:
        """Name of the currently preferred broker for new requests."""
        return self.fallback.name if self.primary_circuit_open else self.primary.name

    def _record_primary_success(self) -> None:
        if self._primary_failures > 0 or self._primary_open_until > 0:
            logger.info("[FallbackBroker] Primary broker (%s) recovered", self.primary.name)
        self._primary_failures = 0
        self._primary_open_until = 0.0

    def _record_primary_failure(self, exc: Exception) -> None:
        self._primary_failures += 1
        logger.warning(
            "[FallbackBroker] Primary (%s) failure %d/%d: %s",
            self.primary.name,
            self._primary_failures,
            self.failover_threshold,
            exc,
        )
        if self._primary_failures >= self.failover_threshold:
            self._primary_open_until = self._clock() + self.cooldown_seconds
            logger.error(
                "[FallbackBroker] Circuit OPEN for %s for %.0fs — routing to %s",
                self.primary.name,
                self.cooldown_seconds,
                self.fallback.name,
            )

    def _execute_with_failover(self, op_name: str, fn: Callable[[BrokerInterface], T]) -> T:
        if not self.primary_circuit_open:
            try:
                result = fn(self.primary)
                self._record_primary_success()
                return result
            except Exception as primary_exc:
                self._record_primary_failure(primary_exc)
                logger.warning(
                    "[FallbackBroker] %s failed on %s; failing over to %s",
                    op_name,
                    self.primary.name,
                    self.fallback.name,
                )
                try:
                    return fn(self.fallback)
                except Exception as fallback_exc:
                    raise BrokerError(
                        f"{op_name} failed on both {self.primary.name} ({primary_exc}) "
                        f"and {self.fallback.name} ({fallback_exc})"
                    ) from fallback_exc

        try:
            return fn(self.fallback)
        except Exception as fallback_exc:
            raise BrokerError(
                f"{op_name} failed on fallback {self.fallback.name} while primary circuit open: "
                f"{fallback_exc}"
            ) from fallback_exc

    def connect(self) -> bool:
        """Connect to primary and/or fallback; succeeds if at least one broker connects."""
        primary_ok = False
        fallback_ok = False
        try:
            primary_ok = self.primary.connect()
            if primary_ok:
                self._record_primary_success()
        except Exception as exc:
            self._record_primary_failure(exc)

        try:
            fallback_ok = self.fallback.connect()
        except Exception as exc:
            logger.warning(
                "[FallbackBroker] Fallback (%s) connect failed: %s", self.fallback.name, exc
            )

        if not primary_ok and not fallback_ok:
            raise BrokerError(f"Neither {self.primary.name} nor {self.fallback.name} could connect")
        return True

    def is_market_open(self) -> bool:
        return self._execute_with_failover("is_market_open", lambda b: b.is_market_open())

    def get_quote(self, symbol: str) -> Quote:
        return self._execute_with_failover(f"get_quote({symbol})", lambda b: b.get_quote(symbol))

    def submit_order(self, symbol: str, quantity: float, order_type: str = "market") -> str:
        res = self.submit_bracket_order(symbol=symbol, quantity=quantity, order_type=order_type)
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
        sym = symbol.upper()

        if client_order_id and self.state_store is not None:
            existing = self.state_store.get_order_by_client_id(client_order_id)
            if existing is not None:
                logger.info(
                    "[FallbackBroker] Deduplicated order client_order_id=%s -> %s",
                    client_order_id,
                    existing["broker_order_id"],
                )
                return OrderResult(
                    order_id=existing["broker_order_id"],
                    symbol=sym,
                    quantity=abs(quantity),
                    side=existing["side"],
                    order_type=order_type,
                    status="deduplicated",
                    broker=existing["broker"],
                    stop_loss=stop_loss,
                    take_profit=take_profit,
                )

        result = self._execute_with_failover(
            f"submit_bracket_order({sym})",
            lambda b: b.submit_bracket_order(
                symbol=sym,
                quantity=quantity,
                stop_loss=stop_loss,
                take_profit=take_profit,
                order_type=order_type,
                client_order_id=client_order_id,
                limit_price=limit_price,
            ),
        )
        self.position_broker_map[sym] = result.broker
        if self.state_store is not None:
            self.state_store.set_position_owner(sym, result.broker, quantity)
            if client_order_id:
                self.state_store.record_order(
                    client_order_id=client_order_id,
                    broker_order_id=result.order_id,
                    broker=result.broker,
                    symbol=sym,
                    side=result.side,
                    quantity=result.quantity,
                    status=result.status,
                )
        return result

    def get_positions(self) -> Dict[str, float]:
        """Aggregate open positions across both brokers and refresh position_broker_map."""
        merged: Dict[str, float] = {}
        for broker in (self.primary, self.fallback):
            try:
                pos_map = broker.get_positions()
                for sym, qty in pos_map.items():
                    key = sym.upper()
                    merged[key] = merged.get(key, 0.0) + qty
                    if qty != 0.0:
                        self.position_broker_map[key] = broker.name
                        if self.state_store is not None:
                            self.state_store.set_position_owner(key, broker.name, qty)
            except Exception as exc:
                logger.warning(
                    "[FallbackBroker] Failed fetching positions from %s: %s", broker.name, exc
                )
        return merged

    def close_position(self, symbol: str) -> Optional[OrderResult]:
        """Close position strictly on the broker that owns it (never cross-broker)."""
        sym = symbol.upper()
        owner = self.position_broker_map.get(sym)

        if owner is None:
            self.get_positions()
            owner = self.position_broker_map.get(sym)

        if owner == self.primary.name:
            res = self.primary.close_position(sym)
            self.position_broker_map.pop(sym, None)
            if self.state_store is not None:
                self.state_store.clear_position_owner(sym)
            return res
        if owner == self.fallback.name:
            res = self.fallback.close_position(sym)
            self.position_broker_map.pop(sym, None)
            if self.state_store is not None:
                self.state_store.clear_position_owner(sym)
            return res

        logger.info("[FallbackBroker] No open position recorded for %s on either broker", sym)
        return None

    def get_account_balance(self) -> float:
        return self._execute_with_failover("get_account_balance", lambda b: b.get_account_balance())
