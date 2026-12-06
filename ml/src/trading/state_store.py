"""Persistent SQLite state store for autonomous trading bot durability.

Survives process restarts by persisting:
- `position_ownership`: which broker (alpaca / tradestation) owns each open symbol
- `order_ledger`: deterministic `client_order_id` idempotency table preventing duplicate orders
- `bot_flags`: persistent runtime flags such as `kill_switch`
"""

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional


def make_client_order_id(
    symbol: str,
    side: str,
    horizon: str,
    bucket: str,
) -> str:
    """Create a deterministic, broker-safe client_order_id (<= 48 chars)."""
    raw = f"{symbol.upper()}:{side.lower()}:{horizon.upper()}:{bucket}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"sb-{symbol.upper()[:8]}-{digest}"


class BotStateStore:
    """Thread-safe SQLite persistence for FallbackBroker and TradingBot."""

    def __init__(self, db_path: str = "bot_state.db"):
        self.db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS position_ownership (
                    symbol TEXT PRIMARY KEY,
                    broker TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS order_ledger (
                    client_order_id TEXT PRIMARY KEY,
                    broker_order_id TEXT NOT NULL,
                    broker TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS bot_flags (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """)

    def set_position_owner(self, symbol: str, broker: str, quantity: float) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO position_ownership (symbol, broker, quantity, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    broker = excluded.broker,
                    quantity = excluded.quantity,
                    updated_at = excluded.updated_at
                """,
                (symbol.upper(), broker, float(quantity), now),
            )

    def clear_position_owner(self, symbol: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM position_ownership WHERE symbol = ?",
                (symbol.upper(),),
            )

    def load_position_owners(self) -> Dict[str, str]:
        cur = self._conn.execute("SELECT symbol, broker FROM position_ownership")
        return {str(row[0]).upper(): str(row[1]) for row in cur.fetchall()}

    def record_order(
        self,
        client_order_id: str,
        broker_order_id: str,
        broker: str,
        symbol: str,
        side: str,
        quantity: float,
        status: str,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO order_ledger
                (client_order_id, broker_order_id, broker, symbol, side, quantity, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    client_order_id,
                    broker_order_id,
                    broker,
                    symbol.upper(),
                    side,
                    float(quantity),
                    status,
                    now,
                ),
            )

    def get_order_by_client_id(self, client_order_id: str) -> Optional[Dict[str, str]]:
        cur = self._conn.execute(
            """
            SELECT client_order_id, broker_order_id, broker, symbol, side, status
            FROM order_ledger
            WHERE client_order_id = ?
            """,
            (client_order_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "client_order_id": str(row[0]),
            "broker_order_id": str(row[1]),
            "broker": str(row[2]),
            "symbol": str(row[3]),
            "side": str(row[4]),
            "status": str(row[5]),
        }

    def set_kill_switch(self, active: bool) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO bot_flags (key, value, updated_at)
                VALUES ('kill_switch', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                ("true" if active else "false", now),
            )

    def is_kill_switch_active(self) -> bool:
        cur = self._conn.execute("SELECT value FROM bot_flags WHERE key = 'kill_switch'")
        row = cur.fetchone()
        return bool(row and str(row[0]).lower() == "true")

    def close(self) -> None:
        self._conn.close()
