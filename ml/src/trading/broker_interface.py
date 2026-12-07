"""Broker interface and REST implementations for Alpaca and TradeStation.

Both brokers default strictly to paper/simulated trading (`paper=True`).
Live trading (`paper=False`) is blocked unless the environment variable
`ALLOW_LIVE_TRADING=true` is explicitly set.
"""

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


class BrokerError(RuntimeError):
    """Raised when a broker API call fails or is unavailable."""


@dataclass
class Quote:
    """Real-time quote."""

    symbol: str
    bid: float
    ask: float
    last: float
    volume: int = 0
    timestamp: Optional[str] = None


@dataclass
class OrderResult:
    """Normalized order submission result."""

    order_id: str
    symbol: str
    quantity: float
    side: str
    order_type: str
    status: str
    broker: str
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    filled_avg_price: Optional[float] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class BrokerPosition:
    """Normalized open position from a broker."""

    symbol: str
    quantity: float
    avg_entry_price: float
    market_value: float
    unrealized_pnl: float
    broker: str


HttpRequester = Callable[
    [str, str, Dict[str, str], Optional[Dict[str, Any]], float],
    Dict[str, Any],
]


def _default_http_request(
    method: str,
    url: str,
    headers: Dict[str, str],
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Execute a JSON HTTP request using Python stdlib urllib."""
    data: Optional[bytes] = None
    req_headers = dict(headers)
    if payload is not None:
        if req_headers.get("Content-Type") == "application/x-www-form-urlencoded":
            data = urllib.parse.urlencode(payload).encode("utf-8")
        else:
            req_headers.setdefault("Content-Type", "application/json")
            data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url=url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            if not body:
                return {}
            parsed = json.loads(body)
            return parsed if isinstance(parsed, dict) else {"items": parsed}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        raise BrokerError(f"HTTP {exc.code} from {url}: {err_body[:300]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise BrokerError(f"Network error calling {url}: {exc}") from exc


def _assert_live_allowed(paper: bool, broker_name: str) -> None:
    """Guard against accidental live-money execution."""
    if not paper and os.getenv("ALLOW_LIVE_TRADING", "").lower() != "true":
        raise BrokerError(
            f"Refusing to initialize {broker_name} in LIVE mode without ALLOW_LIVE_TRADING=true"
        )


class BrokerInterface(ABC):
    """Abstract broker interface."""

    name: str = "abstract"

    @abstractmethod
    def connect(self) -> bool:
        """Verify credentials and connectivity with the broker."""

    @abstractmethod
    def get_quote(self, symbol: str) -> Quote:
        """Get real-time quote for a symbol."""

    @abstractmethod
    def submit_order(self, symbol: str, quantity: float, order_type: str = "market") -> str:
        """Submit a simple order and return its order_id."""

    @abstractmethod
    def get_positions(self) -> Dict[str, float]:
        """Get current open positions as {symbol: signed_quantity}."""

    @abstractmethod
    def get_account_balance(self) -> float:
        """Get current account equity / cash balance in USD."""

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
        """Submit an order with optional stop-loss, take-profit, and idempotency key."""
        order_id = self.submit_order(symbol=symbol, quantity=quantity, order_type=order_type)
        return OrderResult(
            order_id=order_id,
            symbol=symbol.upper(),
            quantity=abs(quantity),
            side="buy" if quantity > 0 else "sell",
            order_type=order_type,
            status="submitted",
            broker=self.name,
            stop_loss=stop_loss,
            take_profit=take_profit,
        )

    def close_position(self, symbol: str) -> Optional[OrderResult]:
        """Close any open position for a symbol."""
        positions = self.get_positions()
        qty = positions.get(symbol.upper(), 0.0)
        if qty == 0.0:
            return None
        return self.submit_bracket_order(symbol=symbol.upper(), quantity=-qty)

    def is_market_open(self) -> bool:
        """Return True if the broker reports the market is currently open."""
        return True

    def health_check(self) -> bool:
        """Lightweight connectivity check used by FallbackBroker."""
        try:
            return self.connect()
        except Exception as exc:
            logger.warning("[%s] Health check failed: %s", self.name, exc)
            return False


class AlpacaBroker(BrokerInterface):
    """Alpaca REST trading broker (paper by default, live requires ALLOW_LIVE_TRADING=true)."""

    name = "alpaca"

    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        paper: bool = True,
        http_request: Optional[HttpRequester] = None,
        timeout: float = 15.0,
    ):
        _assert_live_allowed(paper, "AlpacaBroker")
        self.api_key = api_key if api_key is not None else os.getenv("ALPACA_API_KEY")
        self.secret_key = secret_key if secret_key is not None else os.getenv("ALPACA_API_SECRET")
        self.paper = paper
        self.timeout = timeout
        self._http = http_request or _default_http_request
        self.trading_base_url = (
            "https://paper-api.alpaca.markets" if paper else "https://api.alpaca.markets"
        )
        self.data_base_url = "https://data.alpaca.markets"
        self.connected = False
        logger.info("AlpacaBroker initialized: paper=%s", paper)

    def _headers(self) -> Dict[str, str]:
        if not self.api_key or not self.secret_key:
            raise BrokerError("ALPACA_API_KEY and ALPACA_API_SECRET are required")
        return {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.secret_key,
            "Accept": "application/json",
        }

    def connect(self) -> bool:
        """Verify Alpaca account access."""
        account = self._http(
            "GET",
            f"{self.trading_base_url}/v2/account",
            self._headers(),
            None,
            self.timeout,
        )
        status = account.get("status", "")
        if status and status.upper() != "ACTIVE":
            raise BrokerError(f"Alpaca account status is not ACTIVE: {status}")
        self.connected = True
        return True

    def is_market_open(self) -> bool:
        """Query Alpaca /v2/clock."""
        clock = self._http(
            "GET",
            f"{self.trading_base_url}/v2/clock",
            self._headers(),
            None,
            self.timeout,
        )
        return bool(clock.get("is_open", False))

    def get_quote(self, symbol: str) -> Quote:
        """Fetch latest quote from Alpaca market data API."""
        sym = symbol.upper()
        resp = self._http(
            "GET",
            f"{self.data_base_url}/v2/stocks/{urllib.parse.quote(sym)}/quotes/latest",
            self._headers(),
            None,
            self.timeout,
        )
        q = resp.get("quote", resp)
        bid = float(q.get("bp", 0.0) or 0.0)
        ask = float(q.get("ap", 0.0) or 0.0)
        last = (bid + ask) / 2.0 if bid > 0 and ask > 0 else max(bid, ask)
        return Quote(
            symbol=sym,
            bid=bid,
            ask=ask,
            last=last,
            volume=int(q.get("bs", 0) or 0) + int(q.get("as", 0) or 0),
            timestamp=q.get("t"),
        )

    def submit_order(self, symbol: str, quantity: float, order_type: str = "market") -> str:
        """Submit a simple market order via Alpaca."""
        result = self.submit_bracket_order(symbol=symbol, quantity=quantity, order_type=order_type)
        return result.order_id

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
        """Submit a market or bracket order via Alpaca /v2/orders."""
        sym = symbol.upper()
        if quantity == 0:
            raise ValueError("Order quantity cannot be zero")

        side = "buy" if quantity > 0 else "sell"
        qty_abs = abs(quantity)
        payload: Dict[str, Any] = {
            "symbol": sym,
            "qty": str(int(qty_abs) if float(qty_abs).is_integer() else round(qty_abs, 4)),
            "side": side,
            "type": order_type,
            "time_in_force": "day",
        }
        if order_type.lower() == "limit" and limit_price is not None:
            payload["limit_price"] = str(round(limit_price, 2))
        if client_order_id:
            payload["client_order_id"] = client_order_id[:48]
        if stop_loss is not None and take_profit is not None:
            payload["order_class"] = "bracket"
            payload["take_profit"] = {"limit_price": str(round(take_profit, 2))}
            payload["stop_loss"] = {"stop_price": str(round(stop_loss, 2))}

        resp = self._http(
            "POST",
            f"{self.trading_base_url}/v2/orders",
            self._headers(),
            payload,
            self.timeout,
        )
        order_id = str(resp.get("id", ""))
        if not order_id:
            raise BrokerError(f"Alpaca order response missing id: {resp}")

        filled_price = resp.get("filled_avg_price")
        return OrderResult(
            order_id=order_id,
            symbol=sym,
            quantity=qty_abs,
            side=side,
            order_type=order_type,
            status=str(resp.get("status", "accepted")),
            broker=self.name,
            stop_loss=stop_loss,
            take_profit=take_profit,
            filled_avg_price=float(filled_price) if filled_price is not None else None,
            raw=resp,
        )

    def get_positions(self) -> Dict[str, float]:
        """Get open Alpaca positions as {symbol: signed_quantity}."""
        resp = self._http(
            "GET",
            f"{self.trading_base_url}/v2/positions",
            self._headers(),
            None,
            self.timeout,
        )
        items = resp.get("items", []) if isinstance(resp, dict) else resp
        positions: Dict[str, float] = {}
        for pos in items:
            sym = str(pos.get("symbol", "")).upper()
            qty = float(pos.get("qty", 0.0) or 0.0)
            if str(pos.get("side", "")).lower() == "short" and qty > 0:
                qty = -qty
            if sym and qty != 0.0:
                positions[sym] = qty
        return positions

    def close_position(self, symbol: str) -> Optional[OrderResult]:
        """Close an open Alpaca position via DELETE /v2/positions/{symbol}."""
        sym = symbol.upper()
        resp = self._http(
            "DELETE",
            f"{self.trading_base_url}/v2/positions/{urllib.parse.quote(sym)}",
            self._headers(),
            None,
            self.timeout,
        )
        return OrderResult(
            order_id=str(resp.get("id", f"alpaca-close-{sym}")),
            symbol=sym,
            quantity=abs(float(resp.get("qty", 0.0) or 0.0)),
            side=str(resp.get("side", "sell")),
            order_type="market",
            status=str(resp.get("status", "accepted")),
            broker=self.name,
            raw=resp,
        )

    def get_account_balance(self) -> float:
        """Return Alpaca account equity in USD."""
        account = self._http(
            "GET",
            f"{self.trading_base_url}/v2/account",
            self._headers(),
            None,
            self.timeout,
        )
        equity = account.get("equity") or account.get("cash") or 0.0
        return float(equity)


class TradeStationBroker(BrokerInterface):
    """TradeStation v3 REST broker (SIM by default, live requires ALLOW_LIVE_TRADING=true)."""

    name = "tradestation"

    def __init__(
        self,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        account_id: Optional[str] = None,
        paper: bool = True,
        http_request: Optional[HttpRequester] = None,
        timeout: float = 15.0,
    ):
        _assert_live_allowed(paper, "TradeStationBroker")
        self.access_token = access_token or os.getenv("TRADESTATION_ACCESS_TOKEN")
        self.refresh_token = refresh_token or os.getenv("TRADESTATION_REFRESH_TOKEN")
        self.client_id = client_id or os.getenv("TRADESTATION_CLIENT_ID")
        self.client_secret = client_secret or os.getenv("TRADESTATION_CLIENT_SECRET")
        self.account_id = account_id or os.getenv("TRADESTATION_ACCOUNT_ID")
        self.paper = paper
        self.timeout = timeout
        self._http = http_request or _default_http_request
        self._token_expires_at: float = 0.0
        self.base_url = (
            "https://sim-api.tradestation.com/v3" if paper else "https://api.tradestation.com/v3"
        )
        self.token_url = "https://signin.tradestation.com/oauth/token"
        self.connected = False
        logger.info("TradeStationBroker initialized: paper=%s", paper)

    def _ensure_token(self) -> str:
        if self.access_token and (
            self._token_expires_at == 0.0 or time.time() < self._token_expires_at - 60
        ):
            return self.access_token

        if not (self.refresh_token and self.client_id and self.client_secret):
            if self.access_token:
                return self.access_token
            raise BrokerError(
                "TradeStation requires TRADESTATION_ACCESS_TOKEN or refresh credentials"
            )

        resp = self._http(
            "POST",
            self.token_url,
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            {
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "refresh_token": self.refresh_token,
            },
            self.timeout,
        )
        token = resp.get("access_token")
        if not token:
            raise BrokerError("TradeStation token refresh response missing access_token")
        self.access_token = str(token)
        expires_in = int(resp.get("expires_in", 1200) or 1200)
        self._token_expires_at = time.time() + expires_in
        return self.access_token

    def _headers(self) -> Dict[str, str]:
        token = self._ensure_token()
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    def connect(self) -> bool:
        """Verify TradeStation connectivity and resolve default account_id if unset."""
        resp = self._http(
            "GET",
            f"{self.base_url}/brokerage/accounts",
            self._headers(),
            None,
            self.timeout,
        )
        accounts = resp.get("Accounts", [])
        if not accounts:
            raise BrokerError("No TradeStation accounts returned")
        if not self.account_id:
            self.account_id = str(accounts[0].get("AccountID", ""))
        if not self.account_id:
            raise BrokerError("Unable to resolve TradeStation AccountID")
        self.connected = True
        return True

    def _require_account_id(self) -> str:
        if not self.account_id:
            self.connect()
        if not self.account_id:
            raise BrokerError("TRADESTATION_ACCOUNT_ID is not set")
        return self.account_id

    def get_quote(self, symbol: str) -> Quote:
        """Fetch latest quote from TradeStation /marketdata/quotes/{symbol}."""
        sym = symbol.upper()
        resp = self._http(
            "GET",
            f"{self.base_url}/marketdata/quotes/{urllib.parse.quote(sym)}",
            self._headers(),
            None,
            self.timeout,
        )
        quotes: List[Dict[str, Any]] = resp.get("Quotes", [])
        if not quotes:
            raise BrokerError(f"No TradeStation quote returned for {sym}")
        q = quotes[0]
        bid = float(q.get("Bid", 0.0) or 0.0)
        ask = float(q.get("Ask", 0.0) or 0.0)
        last = float(q.get("Last", 0.0) or 0.0) or ((bid + ask) / 2.0)
        return Quote(
            symbol=sym,
            bid=bid,
            ask=ask,
            last=last,
            volume=int(float(q.get("Volume", 0) or 0)),
            timestamp=q.get("TradeTime") or datetime.now(timezone.utc).isoformat(),
        )

    def submit_order(self, symbol: str, quantity: float, order_type: str = "market") -> str:
        """Submit a simple TradeStation order."""
        result = self.submit_bracket_order(symbol=symbol, quantity=quantity, order_type=order_type)
        return result.order_id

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
        """Submit a TradeStation market/limit order with optional OSO bracket orders."""
        sym = symbol.upper()
        if quantity == 0:
            raise ValueError("Order quantity cannot be zero")

        account_id = self._require_account_id()
        is_buy = quantity > 0
        qty_abs = abs(quantity)
        qty_str = str(int(qty_abs) if float(qty_abs).is_integer() else round(qty_abs, 4))
        ts_order_type = "Market" if order_type.lower() == "market" else "Limit"

        payload: Dict[str, Any] = {
            "AccountID": account_id,
            "Symbol": sym,
            "Quantity": qty_str,
            "OrderType": ts_order_type,
            "TradeAction": "BUY" if is_buy else "SELLSHORT",
            "TimeInForce": {"Duration": "DAY"},
            "Route": "Intelligent",
        }
        if ts_order_type == "Limit" and limit_price is not None:
            payload["LimitPrice"] = str(round(limit_price, 2))

        if stop_loss is not None and take_profit is not None:
            exit_action = "SELL" if is_buy else "BUYTOCOVER"
            payload["OSOs"] = [
                {
                    "Type": "BRK",
                    "Orders": [
                        {
                            "AccountID": account_id,
                            "Symbol": sym,
                            "Quantity": qty_str,
                            "OrderType": "Limit",
                            "LimitPrice": str(round(take_profit, 2)),
                            "TradeAction": exit_action,
                            "TimeInForce": {"Duration": "GTC"},
                            "Route": "Intelligent",
                        },
                        {
                            "AccountID": account_id,
                            "Symbol": sym,
                            "Quantity": qty_str,
                            "OrderType": "StopMarket",
                            "StopPrice": str(round(stop_loss, 2)),
                            "TradeAction": exit_action,
                            "TimeInForce": {"Duration": "GTC"},
                            "Route": "Intelligent",
                        },
                    ],
                }
            ]

        resp = self._http(
            "POST",
            f"{self.base_url}/orderexecution/orders",
            self._headers(),
            payload,
            self.timeout,
        )
        orders = resp.get("Orders", [])
        if not orders or not orders[0].get("OrderID"):
            raise BrokerError(f"TradeStation order submission failed: {resp}")

        order_id = str(orders[0]["OrderID"])
        return OrderResult(
            order_id=order_id,
            symbol=sym,
            quantity=qty_abs,
            side="buy" if is_buy else "sell",
            order_type=order_type,
            status=str(orders[0].get("Message", "submitted")),
            broker=self.name,
            stop_loss=stop_loss,
            take_profit=take_profit,
            raw=resp,
        )

    def get_positions(self) -> Dict[str, float]:
        """Get open TradeStation positions as {symbol: signed_quantity}."""
        account_id = self._require_account_id()
        resp = self._http(
            "GET",
            f"{self.base_url}/brokerage/accounts/{urllib.parse.quote(account_id)}/positions",
            self._headers(),
            None,
            self.timeout,
        )
        positions: Dict[str, float] = {}
        for pos in resp.get("Positions", []):
            sym = str(pos.get("Symbol", "")).upper()
            qty = float(pos.get("Quantity", 0.0) or 0.0)
            if str(pos.get("LongShort", "")).lower() == "short" and qty > 0:
                qty = -qty
            if sym and qty != 0.0:
                positions[sym] = qty
        return positions

    def get_account_balance(self) -> float:
        """Return TradeStation account equity in USD."""
        account_id = self._require_account_id()
        resp = self._http(
            "GET",
            f"{self.base_url}/brokerage/accounts/{urllib.parse.quote(account_id)}/balances",
            self._headers(),
            None,
            self.timeout,
        )
        balances = resp.get("Balances", [])
        if not balances:
            raise BrokerError(f"No TradeStation balances returned for {account_id}")
        equity = balances[0].get("Equity") or balances[0].get("CashBalance") or 0.0
        return float(equity)
