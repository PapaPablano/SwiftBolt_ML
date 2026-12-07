"""Strictly causal cross-sectional and market-regime features (Phase 3).

Aligns each stock's daily OHLCV frame with benchmark series (SPY and QQQ) by
calendar date using backward-only alignment (zero lookahead) and computes:
  - Relative strength vs SPY (5d, 20d, 60d) and QQQ (5d, 20d)
  - Rolling 60-day market beta and beta-adjusted idiosyncratic returns (5d, 20d)
  - Short-vs-long realized volatility regime ratio (10d / 60d)
  - Market volatility regime (SPY 20d realized vol) & trend regime (SPY vs 50d/200d SMA)
"""

from __future__ import annotations

import numpy as np
import pandas as pd

CROSS_SECTIONAL_FEATURE_COLS: list[str] = [
    "rel_ret_spy_5d",
    "rel_ret_spy_20d",
    "rel_ret_spy_60d",
    "rel_ret_qqq_5d",
    "rel_ret_qqq_20d",
    "beta_spy_60d",
    "idio_ret_5d",
    "idio_ret_20d",
    "vol_regime_ratio",
    "spy_vol_20d",
    "spy_trend_50",
    "spy_trend_200",
]


def _extract_date_close(bench_df: pd.DataFrame) -> pd.Series:
    """Return a date-indexed float Series of benchmark closing prices."""
    tmp = bench_df[["ts", "close"]].copy()
    tmp["_date"] = pd.to_datetime(tmp["ts"], utc=True).dt.normalize()
    tmp["close"] = pd.to_numeric(tmp["close"], errors="coerce")
    tmp = tmp.dropna(subset=["_date", "close"]).drop_duplicates(subset=["_date"], keep="last")
    return tmp.set_index("_date")["close"].sort_index()


def add_cross_sectional_features(
    df: pd.DataFrame,
    spy_df: pd.DataFrame | None = None,
    qqq_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Append strictly causal cross-sectional and market-regime features to ``df``."""
    out = df.copy()
    close = pd.to_numeric(out["close"], errors="coerce")
    stock_ret_1d = np.log(close / close.shift(1))
    stock_ret_5d = np.log(close / close.shift(5))
    stock_ret_20d = np.log(close / close.shift(20))
    stock_ret_60d = np.log(close / close.shift(60))

    # Volatility regime ratio (stock-only, always available)
    vol_10 = stock_ret_1d.rolling(10, min_periods=5).std()
    vol_60 = stock_ret_1d.rolling(60, min_periods=20).std()
    out["vol_regime_ratio"] = (vol_10 / vol_60.replace(0.0, np.nan)).clip(0.3, 3.0).fillna(1.0)

    # Default benchmark columns to neutral values if benchmark frames are absent
    for col in CROSS_SECTIONAL_FEATURE_COLS:
        if col not in out.columns:
            out[col] = 0.0
    out["beta_spy_60d"] = 1.0

    if "ts" not in out.columns:
        return out

    dates = pd.to_datetime(out["ts"], utc=True).dt.normalize()

    if spy_df is not None and not spy_df.empty:
        spy_close_by_date = _extract_date_close(spy_df)
        spy_aligned = dates.map(spy_close_by_date).ffill()
        spy_ret_1d = np.log(spy_aligned / spy_aligned.shift(1))
        spy_ret_5d = np.log(spy_aligned / spy_aligned.shift(5))
        spy_ret_20d = np.log(spy_aligned / spy_aligned.shift(20))
        spy_ret_60d = np.log(spy_aligned / spy_aligned.shift(60))

        out["rel_ret_spy_5d"] = (stock_ret_5d - spy_ret_5d).fillna(0.0)
        out["rel_ret_spy_20d"] = (stock_ret_20d - spy_ret_20d).fillna(0.0)
        out["rel_ret_spy_60d"] = (stock_ret_60d - spy_ret_60d).fillna(0.0)

        cov_60 = stock_ret_1d.rolling(60, min_periods=20).cov(spy_ret_1d)
        var_60 = spy_ret_1d.rolling(60, min_periods=20).var().replace(0.0, np.nan)
        beta = (cov_60 / var_60).clip(-1.0, 3.5).fillna(1.0)
        out["beta_spy_60d"] = beta

        out["idio_ret_5d"] = (stock_ret_5d - beta * spy_ret_5d).fillna(0.0)
        out["idio_ret_20d"] = (stock_ret_20d - beta * spy_ret_20d).fillna(0.0)

        out["spy_vol_20d"] = spy_ret_1d.rolling(20, min_periods=10).std().fillna(0.012)
        spy_sma_50 = spy_aligned.rolling(50, min_periods=20).mean()
        spy_sma_200 = spy_aligned.rolling(200, min_periods=50).mean()
        out["spy_trend_50"] = ((spy_aligned / spy_sma_50) - 1.0).fillna(0.0)
        out["spy_trend_200"] = ((spy_aligned / spy_sma_200) - 1.0).fillna(0.0)

    if qqq_df is not None and not qqq_df.empty:
        qqq_close_by_date = _extract_date_close(qqq_df)
        qqq_aligned = dates.map(qqq_close_by_date).ffill()
        qqq_ret_5d = np.log(qqq_aligned / qqq_aligned.shift(5))
        qqq_ret_20d = np.log(qqq_aligned / qqq_aligned.shift(20))

        out["rel_ret_qqq_5d"] = (stock_ret_5d - qqq_ret_5d).fillna(0.0)
        out["rel_ret_qqq_20d"] = (stock_ret_20d - qqq_ret_20d).fillna(0.0)

    return out
