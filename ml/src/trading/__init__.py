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
from src.trading.state_store import BotStateStore, make_client_order_id

__all__ = [
    "AlpacaBroker",
    "BotStateStore",
    "BrokerError",
    "BrokerInterface",
    "BrokerPosition",
    "FallbackBroker",
    "OrderResult",
    "Quote",
    "TradeStationBroker",
    "make_client_order_id",
]
