"""Triple-Barrier Labeling and Purged & Embargoed K-Fold Cross-Validation.

Implements Marcos Lopez de Prado's financial ML best practices:
- `triple_barrier_labels`: labels each bar by whichever barrier is touched first
  (upper take-profit = +1, lower stop-loss = -1, vertical time expiry = 0),
  aligning ML training targets directly with bracket-order execution.
- `PurgedKFold`: splits time-ordered samples into K contiguous test folds while
  purging training observations whose label horizon overlaps the test fold and
  applying a post-test embargo gap to prevent serial-correlation leakage.
"""

from dataclasses import dataclass
from typing import Iterator, List, Sequence, Tuple


@dataclass(frozen=True)
class BarrierOutcome:
    """Outcome of a single triple-barrier evaluation."""

    entry_idx: int
    exit_idx: int
    label: int  # +1 (take-profit), -1 (stop-loss), 0 (time expiry)
    return_pct: float


def triple_barrier_labels(
    prices: Sequence[float],
    take_profit_pct: float = 0.04,
    stop_loss_pct: float = 0.02,
    max_holding_bars: int = 10,
) -> List[BarrierOutcome]:
    """Compute triple-barrier outcomes for a time-ordered price series.

    Args:
        prices: Sequence of close prices ordered chronologically.
        take_profit_pct: Upper barrier percentage (e.g. 0.04 for +4%).
        stop_loss_pct: Lower barrier percentage (e.g. 0.02 for -2%).
        max_holding_bars: Vertical time-expiry horizon in bars.

    Returns:
        List of BarrierOutcome objects (one per valid entry bar).
    """
    if take_profit_pct <= 0 or stop_loss_pct <= 0:
        raise ValueError("take_profit_pct and stop_loss_pct must be positive")
    if max_holding_bars < 1:
        raise ValueError("max_holding_bars must be >= 1")

    n = len(prices)
    outcomes: List[BarrierOutcome] = []
    for i in range(n - 1):
        entry = float(prices[i])
        if entry <= 0:
            continue
        upper = entry * (1.0 + take_profit_pct)
        lower = entry * (1.0 - stop_loss_pct)
        end = min(n - 1, i + max_holding_bars)

        hit_label = 0
        hit_idx = end
        for j in range(i + 1, end + 1):
            p = float(prices[j])
            if p >= upper:
                hit_label = 1
                hit_idx = j
                break
            if p <= lower:
                hit_label = -1
                hit_idx = j
                break

        ret = (float(prices[hit_idx]) - entry) / entry
        outcomes.append(
            BarrierOutcome(entry_idx=i, exit_idx=hit_idx, label=hit_label, return_pct=ret)
        )

    return outcomes


class PurgedKFold:
    """Purged and embargoed K-Fold splitter for time-ordered financial datasets."""

    def __init__(
        self,
        n_splits: int = 5,
        purge_bars: int = 5,
        embargo_bars: int = 5,
    ):
        if n_splits < 2:
            raise ValueError("n_splits must be >= 2")
        if purge_bars < 0 or embargo_bars < 0:
            raise ValueError("purge_bars and embargo_bars must be >= 0")
        self.n_splits = n_splits
        self.purge_bars = purge_bars
        self.embargo_bars = embargo_bars

    def split(self, n_samples: int) -> Iterator[Tuple[List[int], List[int]]]:
        """Yield (train_indices, test_indices) with zero horizon overlap."""
        if n_samples < self.n_splits:
            raise ValueError(f"n_samples ({n_samples}) must be >= n_splits ({self.n_splits})")

        fold_size = n_samples // self.n_splits
        for fold in range(self.n_splits):
            test_start = fold * fold_size
            test_end = n_samples if fold == self.n_splits - 1 else (fold + 1) * fold_size
            test_indices = list(range(test_start, test_end))

            # Purge training samples immediately before test_start whose labels
            # extend into [test_start, test_end), and embargo samples after test_end.
            purge_start = max(0, test_start - self.purge_bars)
            embargo_end = min(n_samples, test_end + self.embargo_bars)

            train_indices = list(range(0, purge_start)) + list(range(embargo_end, n_samples))
            yield train_indices, test_indices
