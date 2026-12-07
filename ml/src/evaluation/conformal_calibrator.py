"""Split-Conformal Residual Calibration & Causal Platt Conviction Gating (Phase 3).

Provides distribution-free finite-sample prediction intervals (calibrated on
out-of-fold normalized residuals) and causal Platt probability calibration with
low-conviction suppression.
"""

from __future__ import annotations

import math

import numpy as np
from sklearn.linear_model import LogisticRegression


class SplitConformalCalibrator:
    """Finite-sample split-conformal calibrator for volatility-scaled residuals.

    Given calibration residuals ``s_i = |y_i - y_hat_i| / scale_i``, the
    conformal multiplier for coverage ``1 - alpha`` is the
    ``ceil((n + 1) * (1 - alpha)) / n`` empirical quantile of ``s``.
    """

    def __init__(self, default_z80: float = 1.2816, default_z50: float = 0.6745) -> None:
        self.default_z80 = default_z80
        self.default_z50 = default_z50
        self._scores: np.ndarray | None = None

    def fit(
        self,
        y_true: np.ndarray,
        y_pred: np.ndarray,
        scale: np.ndarray,
    ) -> "SplitConformalCalibrator":
        """Fit normalized nonconformity scores on a strictly causal calibration set."""
        y_t = np.asarray(y_true, dtype=np.float64)
        y_p = np.asarray(y_pred, dtype=np.float64)
        sc = np.maximum(np.asarray(scale, dtype=np.float64), 1e-6)
        mask = np.isfinite(y_t) & np.isfinite(y_p) & np.isfinite(sc)
        if int(np.sum(mask)) >= 20:
            self._scores = np.sort(np.abs(y_t[mask] - y_p[mask]) / sc[mask])
        else:
            self._scores = None
        return self

    def quantile(self, alpha: float = 0.20) -> float:
        """Return finite-sample conformal multiplier for target coverage ``1 - alpha``."""
        if self._scores is None or len(self._scores) == 0:
            return self.default_z80 if alpha <= 0.25 else self.default_z50
        n = len(self._scores)
        rank = math.ceil((n + 1) * (1.0 - alpha))
        idx = min(max(rank - 1, 0), n - 1)
        return float(self._scores[idx])

    def predict_interval(
        self,
        y_pred: np.ndarray,
        scale: np.ndarray,
        alpha: float = 0.20,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return conformalized ``(lower, upper)`` prediction bounds."""
        q = self.quantile(alpha=alpha)
        yp = np.asarray(y_pred, dtype=np.float64)
        sc = np.maximum(np.asarray(scale, dtype=np.float64), 1e-6)
        return yp - q * sc, yp + q * sc


class PlattConvictionGate:
    """Causal Platt probability calibrator with low-conviction suppression."""

    def __init__(self, min_edge: float = 0.04) -> None:
        self.min_edge = min_edge
        self._model: LogisticRegression | None = None

    def fit(self, z_scores: np.ndarray, y_binary: np.ndarray) -> "PlattConvictionGate":
        """Fit 1D logistic calibration on out-of-fold standardized predictions."""
        z = np.clip(np.asarray(z_scores, dtype=np.float64), -4.0, 4.0)
        y = np.asarray(y_binary, dtype=int)
        mask = np.isfinite(z)
        if int(np.sum(mask)) >= 30 and len(np.unique(y[mask])) == 2:
            lr = LogisticRegression(C=1.0)
            lr.fit(z[mask].reshape(-1, 1), y[mask])
            self._model = lr
        else:
            self._model = None
        return self

    def predict_proba_up(self, z_scores: np.ndarray) -> np.ndarray:
        """Return calibrated P(return > 0)."""
        z = np.clip(np.asarray(z_scores, dtype=np.float64), -4.0, 4.0)
        if self._model is None:
            return np.full(len(z), 0.5, dtype=np.float64)
        return self._model.predict_proba(z.reshape(-1, 1))[:, 1]

    def high_conviction_mask(self, proba_up: np.ndarray) -> np.ndarray:
        """Return boolean mask of predictions exceeding ``min_edge`` from 0.50."""
        return np.abs(np.asarray(proba_up, dtype=np.float64) - 0.5) >= self.min_edge
