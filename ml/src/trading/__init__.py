"""Trading engine, dual-broker adapters, and autonomous paper-trading bot."""

from src.trading.broker_interface import (
    AlpacaBroker,
    BrokerError,
    BrokerInterface,
    BrokerPosition,
    OrderResult,
    Quote,
    TradeStationBroker,
)
from src.trading.fallback_broker import FallbackBroker
from src.trading.realtime_stream import BarEvent, EventDrivenTradingLoop, FillEvent
from src.trading.reconciler import BrokerReconciler, ReconciliationReport
from src.trading.state_store import BotStateStore, make_client_order_id

__all__ = [
    "AlpacaBroker",
    "BarEvent",
    "BotStateStore",
    "BrokerError",
    "BrokerInterface",
    "BrokerPosition",
    "BrokerReconciler",
    "EventDrivenTradingLoop",
    "FallbackBroker",
    "FillEvent",
    "OrderResult",
    "Quote",
    "ReconciliationReport",
    "TradeStationBroker",
    "make_client_order_id",
]
