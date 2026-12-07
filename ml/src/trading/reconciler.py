"""Broker-to-BotStateStore position reconciler.

Periodically compares actual open positions on Alpaca and TradeStation against
`BotStateStore` so manual closes, bracket stop-outs, or partial outages never
leave stale broker ownership mappings.
"""

import logging
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from src.trading.broker_interface import BrokerInterface
from src.trading.fallback_broker import FallbackBroker
from src.trading.state_store import BotStateStore

logger = logging.getLogger(__name__)


@dataclass
class ReconciliationReport:
    """Summary of discrepancies detected and healed during a reconciliation pass."""

    orphaned_in_store: List[str] = field(default_factory=list)
    untracked_at_broker: Dict[str, str] = field(default_factory=dict)
    owner_mismatches: Dict[str, str] = field(default_factory=dict)
    broker_errors: Dict[str, str] = field(default_factory=dict)
    total_open_positions: int = 0

    @property
    def has_discrepancies(self) -> bool:
        return bool(self.orphaned_in_store or self.untracked_at_broker or self.owner_mismatches)


class BrokerReconciler:
    """Reconciles actual broker positions with `BotStateStore` and `FallbackBroker`."""

    def __init__(
        self,
        fallback_broker: FallbackBroker,
        state_store: BotStateStore,
        alert_fn: Optional[Callable[[str], bool]] = None,
    ):
        self.fallback_broker = fallback_broker
        self.state_store = state_store
        self._alert = alert_fn

    def reconcile(self) -> ReconciliationReport:
        """Fetch live positions from both brokers and heal BotStateStore drift."""
        report = ReconciliationReport()
        actual_owners: Dict[str, tuple[str, float]] = {}
        queried_brokers: set[str] = set()

        for broker in (self.fallback_broker.primary, self.fallback_broker.fallback):
            self._collect_broker_positions(broker, actual_owners, queried_brokers, report)

        report.total_open_positions = len(actual_owners)
        stored_owners = self.state_store.load_position_owners()

        # 1. Detect orphaned entries in store (only if that broker was successfully queried)
        for sym, stored_broker in stored_owners.items():
            if sym not in actual_owners and stored_broker in queried_brokers:
                report.orphaned_in_store.append(sym)
                self.state_store.clear_position_owner(sym)
                self.fallback_broker.position_broker_map.pop(sym, None)
                logger.info(
                    "[Reconciler] Cleared orphaned store position %s (was %s)",
                    sym,
                    stored_broker,
                )

        # 2. Detect untracked broker positions and owner mismatches
        for sym, (actual_broker, qty) in actual_owners.items():
            existing_owner = stored_owners.get(sym)
            if existing_owner is None:
                report.untracked_at_broker[sym] = actual_broker
                self.state_store.set_position_owner(sym, actual_broker, qty)
                self.fallback_broker.position_broker_map[sym] = actual_broker
                logger.warning(
                    "[Reconciler] Registered untracked broker position %s on %s (qty=%.4f)",
                    sym,
                    actual_broker,
                    qty,
                )
            elif existing_owner != actual_broker:
                report.owner_mismatches[sym] = f"{existing_owner} -> {actual_broker}"
                self.state_store.set_position_owner(sym, actual_broker, qty)
                self.fallback_broker.position_broker_map[sym] = actual_broker
                logger.warning(
                    "[Reconciler] Corrected owner mismatch for %s: %s -> %s",
                    sym,
                    existing_owner,
                    actual_broker,
                )

        if report.has_discrepancies and self._alert is not None:
            self._alert(
                f"[SwiftBolt Reconciler] Discrepancies healed: "
                f"orphaned={report.orphaned_in_store}, "
                f"untracked={report.untracked_at_broker}, "
                f"mismatches={report.owner_mismatches}"
            )

        return report

    @staticmethod
    def _collect_broker_positions(
        broker: BrokerInterface,
        actual_owners: Dict[str, tuple[str, float]],
        queried_brokers: set[str],
        report: ReconciliationReport,
    ) -> None:
        try:
            pos_map = broker.get_positions()
            queried_brokers.add(broker.name)
            for sym, qty in pos_map.items():
                if qty != 0.0:
                    actual_owners[sym.upper()] = (broker.name, float(qty))
        except Exception as exc:
            report.broker_errors[broker.name] = str(exc)
            logger.warning("[Reconciler] Could not query %s positions: %s", broker.name, exc)
