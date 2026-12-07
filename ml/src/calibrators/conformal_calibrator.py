"""Distribution-free Split Conformal Prediction Calibrator.

Provides finite-sample coverage guarantees (1 - alpha) for point or quantile
price/return forecasts without assuming Gaussian residuals.
"""

import math
from dataclasses import dataclass
from typing import Sequence, Tuple


@dataclass(frozen=True)
class ConformalInterval:
    """Calibrated prediction interval."""

    point: float
    lower: float
    upper: float
    alpha: float
    half_width: float


class SplitConformalCalibrator:
    """Split conformal calibrator for regression forecasts."""

    def __init__(self, alpha: float = 0.10):
        if not (0.0 < alpha < 1.0):
            raise ValueError("alpha must be strictly between 0 and 1")
        self.alpha = alpha
        self.q_hat: float = 0.0
        self.is_calibrated: bool = False

    def calibrate(self, y_true: Sequence[float], y_pred: Sequence[float]) -> float:
        """Fit conformal quantile q_hat on held-out calibration residuals."""
        if len(y_true) != len(y_pred):
            raise ValueError("y_true and y_pred must have identical length")
        n = len(y_true)
        if n == 0:
            raise ValueError("Calibration set cannot be empty")

        residuals = sorted(abs(float(t) - float(p)) for t, p in zip(y_true, y_pred))
        # Finite-sample conformal quantile: ceil((n + 1) * (1 - alpha)) / n
        rank = math.ceil((n + 1) * (1.0 - self.alpha))
        idx = min(max(rank - 1, 0), n - 1)
        self.q_hat = residuals[idx]
        self.is_calibrated = True
        return self.q_hat

    def predict_interval(self, y_pred: float) -> ConformalInterval:
        """Return calibrated [lower, upper] interval for a single forecast."""
        if not self.is_calibrated:
            raise RuntimeError("Calibrator must be fitted via calibrate() first")
        pt = float(y_pred)
        return ConformalInterval(
            point=pt,
            lower=pt - self.q_hat,
            upper=pt + self.q_hat,
            alpha=self.alpha,
            half_width=self.q_hat,
        )

    def empirical_coverage(
        self, y_true: Sequence[float], y_pred: Sequence[float]
    ) -> Tuple[float, int]:
        """Evaluate empirical coverage rate on a test set."""
        if len(y_true) != len(y_pred) or len(y_true) == 0:
            raise ValueError("y_true and y_pred must be non-empty and equal length")
        hits = 0
        for t, p in zip(y_true, y_pred):
            interval = self.predict_interval(p)
            if interval.lower <= float(t) <= interval.upper:
                hits += 1
        return hits / len(y_true), hits
