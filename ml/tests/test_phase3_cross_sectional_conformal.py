"""Unit tests for Phase 3 cross-sectional features, conformal calibration, and conviction gating."""

import numpy as np
import pandas as pd

from src.evaluation.conformal_calibrator import PlattConvictionGate, SplitConformalCalibrator
from src.features.cross_sectional_features import (
    CROSS_SECTIONAL_FEATURE_COLS,
    add_cross_sectional_features,
)


def _make_series(n: int = 250, seed: int = 1, drift: float = 0.0004) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2025-01-01", periods=n, freq="B", tz="UTC")
    close = 100.0 * np.exp(np.cumsum(rng.normal(drift, 0.015, size=n)))
    return pd.DataFrame(
        {
            "ts": dates,
            "open": close * 0.999,
            "high": close * 1.01,
            "low": close * 0.99,
            "close": close,
            "volume": rng.integers(1_000_000, 3_000_000, size=n),
        }
    )


def test_cross_sectional_features_are_strictly_causal() -> None:
    """Modifying future benchmark bars must never alter earlier cross-sectional feature rows."""
    stock = _make_series(260, seed=10)
    spy = _make_series(260, seed=20)
    qqq = _make_series(260, seed=30)

    spy_future_shock = spy.copy()
    spy_future_shock.iloc[-1, spy_future_shock.columns.get_loc("close")] *= 1.50

    f_base = add_cross_sectional_features(stock, spy_df=spy, qqq_df=qqq)
    f_shock = add_cross_sectional_features(stock, spy_df=spy_future_shock, qqq_df=qqq)

    for col in CROSS_SECTIONAL_FEATURE_COLS:
        assert col in f_base.columns
        assert np.all(np.isfinite(f_base[col].to_numpy()))

    # Every row strictly before the last bar must be bit-for-bit identical
    pd.testing.assert_frame_equal(
        f_base[CROSS_SECTIONAL_FEATURE_COLS].iloc[:-1],
        f_shock[CROSS_SECTIONAL_FEATURE_COLS].iloc[:-1],
    )
    # The final bar MUST react to the SPY shock
    assert f_base["rel_ret_spy_5d"].iloc[-1] != f_shock["rel_ret_spy_5d"].iloc[-1]


def test_split_conformal_calibrator_achieves_target_coverage() -> None:
    """Split-conformal 80% intervals must cover ~80% of out-of-sample fat-tailed residuals."""
    rng = np.random.default_rng(7)
    n = 1000
    scale = rng.uniform(0.01, 0.04, size=n)
    # Heavy-tailed Student-t(3) noise where naive normal z=1.2816 under-covers
    y_pred = rng.normal(0.0, 0.005, size=n)
    y_true = y_pred + rng.standard_t(df=3, size=n) * scale

    cal = SplitConformalCalibrator().fit(y_true[:500], y_pred[:500], scale[:500])
    lo, hi = cal.predict_interval(y_pred[500:], scale[500:], alpha=0.20)
    cov = float(np.mean((y_true[500:] >= lo) & (y_true[500:] <= hi)))
    assert 0.75 <= cov <= 0.85
    assert cal.quantile(alpha=0.20) > 1.2816


def test_platt_conviction_gate_calibrates_and_filters() -> None:
    """PlattConvictionGate should produce valid probabilities and filter low-conviction rows."""
    rng = np.random.default_rng(99)
    z = rng.normal(0.0, 1.5, size=400)
    p_true = 1.0 / (1.0 + np.exp(-0.8 * z))
    y = (rng.uniform(size=400) < p_true).astype(int)

    gate = PlattConvictionGate(min_edge=0.08).fit(z[:200], y[:200])
    proba = gate.predict_proba_up(z[200:])
    mask = gate.high_conviction_mask(proba)

    assert np.all((proba >= 0.0) & (proba <= 1.0))
    assert 0 < int(np.sum(mask)) < len(proba)
    # High-conviction subset should outperform overall accuracy
    acc_all = float(np.mean((proba > 0.5) == (y[200:] == 1)))
    acc_hc = float(np.mean((proba[mask] > 0.5) == (y[200:][mask] == 1)))
    assert acc_hc >= acc_all
