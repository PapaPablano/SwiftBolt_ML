"""Phase 2 & 3: Purged Walk-Forward Empirical Ensemble Benchmark.

Evaluates Phase 2 (single-stock technicals) vs Phase 3 (causal SPY/QQQ
cross-sectional & market-regime features + shrinkage + split-conformal 80%
intervals + Platt conviction gating) on live watchlist OHLCV data using strict
expanding-window Purged Walk-Forward CV with embargo.
"""

from __future__ import annotations

import argparse
import logging
import math
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy import stats
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

# Ensure ml/ is on sys.path when invoked directly
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.data.supabase_db import db  # noqa: E402
from src.evaluation.conformal_calibrator import (  # noqa: E402
    PlattConvictionGate,
    SplitConformalCalibrator,
)
from src.features.cross_sectional_features import add_cross_sectional_features  # noqa: E402
from src.features.temporal_indicators import compute_simplified_features  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

try:
    from lightgbm import LGBMRegressor

    HAS_LGBM = True
except ImportError:
    HAS_LGBM = False

HORIZON_MAP = {"1D": 1, "5D": 5, "10D": 10, "20D": 20}


def purged_walk_forward_splits(
    n_samples: int,
    n_splits: int,
    purge_gap: int,
    embargo: int = 5,
    min_train_frac: float = 0.45,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Generate strictly causal expanding-window splits with purge + embargo."""
    min_train = max(120, int(n_samples * min_train_frac))
    remaining = n_samples - min_train - purge_gap
    if remaining < n_splits * 20:
        return []
    val_size = remaining // n_splits
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for k in range(n_splits):
        val_start = min_train + purge_gap + k * val_size
        val_end = min(n_samples, val_start + val_size)
        train_end = val_start - purge_gap - embargo
        if train_end < 100 or val_end - val_start < 10:
            continue
        splits.append((np.arange(0, train_end), np.arange(val_start, val_end)))
    return splits


def diebold_mariano_pvalue(
    err_model: np.ndarray, err_base: np.ndarray, h: int
) -> tuple[float, float]:
    """Two-sided Diebold-Mariano test on squared-error loss differential."""
    d = (err_model**2) - (err_base**2)
    n = len(d)
    if n < 20:
        return 0.0, 1.0
    mean_d = float(np.mean(d))
    gamma0 = float(np.var(d, ddof=1))
    var_d = gamma0
    for lag in range(1, max(1, h)):
        if lag >= n:
            break
        cov = float(np.cov(d[lag:], d[:-lag], ddof=1)[0, 1])
        weight = 1.0 - lag / max(2, h)
        var_d += 2.0 * weight * cov
    se = math.sqrt(max(var_d, 1e-12) / n)
    dm_stat = mean_d / se
    p_val = float(2.0 * (1.0 - stats.norm.cdf(abs(dm_stat))))
    return dm_stat, p_val


def build_dataset(
    df: pd.DataFrame,
    horizon_days: int,
    spy_df: pd.DataFrame | None = None,
    qqq_df: pd.DataFrame | None = None,
    include_xsec: bool = False,
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """Build causal feature matrix, raw log-return targets, and realized vol scale."""
    feat_df = compute_simplified_features(df.copy())
    if include_xsec:
        feat_df = add_cross_sectional_features(feat_df, spy_df=spy_df, qqq_df=qqq_df)
    close = pd.to_numeric(feat_df["close"], errors="coerce")
    log_ret_1d = np.log(close / close.shift(1))
    daily_vol = log_ret_1d.rolling(20, min_periods=10).std().clip(0.005, 0.10)
    horizon_vol = (daily_vol * math.sqrt(horizon_days)).to_numpy()
    raw_target = np.log(close.shift(-horizon_days) / close).to_numpy()

    drop_cols = {"ts", "open", "high", "low", "close", "volume", "provider", "symbol_id"}
    num_cols = [
        c
        for c in feat_df.columns
        if c not in drop_cols and pd.api.types.is_numeric_dtype(feat_df[c])
    ]
    X = feat_df[num_cols].replace([np.inf, -np.inf], np.nan)

    valid = (
        np.isfinite(raw_target)
        & np.isfinite(horizon_vol)
        & (horizon_vol > 0)
        & (X.notna().mean(axis=1).to_numpy() > 0.8)
    )
    valid[:60] = False
    valid[-horizon_days:] = False

    X_clean = X.loc[valid].ffill().bfill().fillna(0.0).reset_index(drop=True)
    return X_clean, raw_target[valid], horizon_vol[valid]


def evaluate_models_for_symbol(
    symbol: str,
    df: pd.DataFrame,
    horizon_key: str,
    n_splits: int = 5,
    spy_df: pd.DataFrame | None = None,
    qqq_df: pd.DataFrame | None = None,
) -> dict[str, dict[str, list[float]]]:
    """Run purged walk-forward CV for Phase 2 and Phase 3 candidate models."""
    h = HORIZON_MAP[horizon_key]
    X_base, y_raw, h_vol = build_dataset(df, h, include_xsec=False)
    X_xsec, _, _ = build_dataset(df, h, spy_df=spy_df, qqq_df=qqq_df, include_xsec=True)

    min_len = min(len(X_base), len(X_xsec))
    X_base = X_base.iloc[-min_len:].reset_index(drop=True)
    X_xsec = X_xsec.iloc[-min_len:].reset_index(drop=True)
    y_raw = y_raw[-min_len:]
    h_vol = h_vol[-min_len:]
    y_norm = y_raw / h_vol

    splits = purged_walk_forward_splits(min_len, n_splits=n_splits, purge_gap=h, embargo=5)
    if not splits:
        logger.warning("Skipping %s %s: insufficient bars (%d)", symbol, horizon_key, min_len)
        return {}

    close_ret_20 = (
        X_base["returns_20d"].to_numpy() if "returns_20d" in X_base.columns else np.zeros(min_len)
    )

    store: dict[str, dict[str, list[float]]] = {}

    def _rec(name: str, preds: np.ndarray, actuals: np.ndarray, vols: np.ndarray) -> None:
        if name not in store:
            store[name] = {"pred": [], "actual": [], "vol": []}
        store[name]["pred"].extend(preds.tolist())
        store[name]["actual"].extend(actuals.tolist())
        store[name]["vol"].extend(vols.tolist())

    X_base_np = X_base.to_numpy(dtype=np.float64)
    X_xsec_np = X_xsec.to_numpy(dtype=np.float64)

    for tr_idx, va_idx in splits:
        y_tr_norm = y_norm[tr_idx]
        y_va_raw = y_raw[va_idx]
        vol_va = h_vol[va_idx]
        drift_tr = float(np.mean(y_tr_norm))

        # 1. Naive momentum baseline
        naive_pred = np.clip(close_ret_20[va_idx] * (h / 20.0), -0.15, 0.15)
        _rec("naive_momentum", naive_pred, y_va_raw, vol_va)

        # 2. Phase 2 baseline: unshrunk LGBM on base technicals
        if HAS_LGBM:
            lgbm_p2 = LGBMRegressor(
                n_estimators=120,
                max_depth=3,
                num_leaves=7,
                learning_rate=0.04,
                subsample=0.8,
                colsample_bytree=0.7,
                reg_alpha=1.0,
                reg_lambda=5.0,
                random_state=42,
                verbose=-1,
                n_jobs=2,
            )
            lgbm_p2.fit(X_base_np[tr_idx], y_tr_norm)
            _rec("p2_lgbm_raw", lgbm_p2.predict(X_base_np[va_idx]) * vol_va, y_va_raw, vol_va)

        # 3. Phase 3: Strongly regularized Ridge + cross-sectional features + shrinkage
        scaler = StandardScaler()
        X_tr_xs = scaler.fit_transform(X_xsec_np[tr_idx])
        X_va_xs = scaler.transform(X_xsec_np[va_idx])
        ridge_p3 = Ridge(alpha=300.0)
        ridge_p3.fit(X_tr_xs, y_tr_norm)
        ridge_p3_pred = (0.25 * ridge_p3.predict(X_va_xs) + 0.75 * drift_tr) * vol_va
        _rec("p3_ridge_xsec_shrunk", ridge_p3_pred, y_va_raw, vol_va)

        # 4. Phase 3: Strongly regularized LGBM + cross-sectional features + shrinkage
        lgbm_p3_pred = None
        if HAS_LGBM:
            lgbm_p3 = LGBMRegressor(
                n_estimators=80,
                max_depth=2,
                num_leaves=4,
                min_child_samples=40,
                learning_rate=0.03,
                subsample=0.75,
                colsample_bytree=0.6,
                reg_alpha=2.0,
                reg_lambda=10.0,
                random_state=42,
                verbose=-1,
                n_jobs=2,
            )
            lgbm_p3.fit(X_xsec_np[tr_idx], y_tr_norm)
            lgbm_p3_pred = (0.25 * lgbm_p3.predict(X_xsec_np[va_idx]) + 0.75 * drift_tr) * vol_va
            _rec("p3_lgbm_xsec_shrunk", lgbm_p3_pred, y_va_raw, vol_va)

        # 5. Phase 3: Hybrid (LGBM + Ridge on cross-sectional features, shrunk)
        if lgbm_p3_pred is not None:
            _rec(
                "p3_hybrid_xsec_shrunk",
                0.5 * lgbm_p3_pred + 0.5 * ridge_p3_pred,
                y_va_raw,
                vol_va,
            )

    return store


def summarize_results(
    aggregated: dict[tuple[str, str], dict[str, list[float]]],
) -> pd.DataFrame:
    """Compute directional accuracy, IC, RMSE, DM test, Platt Brier, conformal 80% coverage, and high-conviction acc."""
    rows: list[dict[str, Any]] = []
    for (horizon, model), vals in sorted(aggregated.items()):
        pred = np.asarray(vals["pred"], dtype=np.float64)
        actual = np.asarray(vals["actual"], dtype=np.float64)
        vol = np.asarray(vals["vol"], dtype=np.float64)
        n = len(actual)
        if n == 0:
            continue

        hits = int(np.sum((pred > 0) == (actual > 0)))
        dir_acc = hits / n
        binom_p = float(stats.binomtest(hits, n, 0.5, alternative="two-sided").pvalue)

        ic, _ = stats.spearmanr(pred, actual)
        ic = float(ic) if np.isfinite(ic) else 0.0

        rmse = float(np.sqrt(np.mean((pred - actual) ** 2)))
        base = aggregated.get((horizon, "naive_momentum"))
        if base and model != "naive_momentum" and len(base["pred"]) == n:
            dm_z, _ = diebold_mariano_pvalue(
                pred - actual,
                np.asarray(base["pred"]) - actual,
                HORIZON_MAP[horizon],
            )
        else:
            dm_z = 0.0

        y_bin = (actual > 0).astype(int)
        z_score = np.clip(pred / np.maximum(vol, 1e-6), -4.0, 4.0)
        mid = n // 2

        gate = PlattConvictionGate(min_edge=0.04).fit(z_score[:mid], y_bin[:mid])
        p_cal = gate.predict_proba_up(z_score[mid:])
        brier_cal = float(np.mean((p_cal - y_bin[mid:]) ** 2))

        hc_mask = gate.high_conviction_mask(p_cal)
        hc_rate = float(np.mean(hc_mask))
        if int(np.sum(hc_mask)) >= 20:
            hc_acc = float(np.mean((p_cal[hc_mask] > 0.5) == (y_bin[mid:][hc_mask] == 1)))
        else:
            hc_acc = float("nan")

        lo_raw = pred[mid:] - 1.2816 * vol[mid:]
        hi_raw = pred[mid:] + 1.2816 * vol[mid:]
        cov80_raw = float(np.mean((actual[mid:] >= lo_raw) & (actual[mid:] <= hi_raw)))

        conf = SplitConformalCalibrator().fit(actual[:mid], pred[:mid], vol[:mid])
        lo_conf, hi_conf = conf.predict_interval(pred[mid:], vol[mid:], alpha=0.20)
        cov80_conf = float(np.mean((actual[mid:] >= lo_conf) & (actual[mid:] <= hi_conf)))

        rows.append(
            {
                "horizon": horizon,
                "model": model,
                "n_oof": n,
                "dir_acc_pct": round(dir_acc * 100.0, 2),
                "binom_p": round(binom_p, 4),
                "spearman_ic": round(ic, 4),
                "rmse_pct": round(rmse * 100.0, 3),
                "dm_z_vs_naive": round(dm_z, 2),
                "brier_cal": round(brier_cal, 4),
                "cov80_raw": round(cov80_raw * 100.0, 1),
                "cov80_conf": round(cov80_conf * 100.0, 1),
                "hc_acc_pct": round(hc_acc * 100.0, 2) if np.isfinite(hc_acc) else None,
                "hc_rate_pct": round(hc_rate * 100.0, 1),
            }
        )

    return pd.DataFrame(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--symbols",
        default="AAPL,NVDA,TSLA,MSFT,SPY,CRWD,AMD,GOOG",
        help="Comma-separated tickers to benchmark",
    )
    parser.add_argument(
        "--horizons",
        default="1D,5D,10D,20D",
        help="Comma-separated horizons (1D,5D,10D,20D)",
    )
    parser.add_argument("--splits", type=int, default=5, help="Purged WF splits")
    args = parser.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    horizons = [h.strip().upper() for h in args.horizons.split(",") if h.strip() in HORIZON_MAP]

    spy_df = db.fetch_ohlc_bars("SPY", timeframe="d1", limit=1600)
    qqq_df = db.fetch_ohlc_bars("QQQ", timeframe="d1", limit=1600)
    logger.info(
        "Loaded benchmarks: SPY=%d bars, QQQ=%d bars",
        len(spy_df) if spy_df is not None else 0,
        len(qqq_df) if qqq_df is not None else 0,
    )

    aggregated: dict[tuple[str, str], dict[str, list[float]]] = {}
    for sym in symbols:
        df = db.fetch_ohlc_bars(sym, timeframe="d1", limit=1600)
        if df is None or len(df) < 250:
            logger.warning("Skipping %s: insufficient d1 bars", sym)
            continue
        logger.info("Benchmarking %s (%d d1 bars)...", sym, len(df))
        for h_key in horizons:
            res = evaluate_models_for_symbol(
                sym,
                df,
                h_key,
                n_splits=args.splits,
                spy_df=spy_df,
                qqq_df=qqq_df,
            )
            for model_name, vals in res.items():
                key = (h_key, model_name)
                if key not in aggregated:
                    aggregated[key] = {"pred": [], "actual": [], "vol": []}
                for field in ("pred", "actual", "vol"):
                    aggregated[key][field].extend(vals[field])

    summary = summarize_results(aggregated)
    if summary.empty:
        logger.error("No benchmark results generated.")
        return 1

    md_table = summary.to_markdown(index=False)
    print("\n## Purged Walk-Forward Ensemble Benchmark Results (Phase 2 vs Phase 3)\n")
    print(md_table)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("## Purged Walk-Forward Ensemble Benchmark (Phase 2 vs Phase 3)\n\n")
            fh.write(f"- **Symbols:** `{', '.join(symbols)}`\n")
            fh.write(
                f"- **Horizons:** `{', '.join(horizons)}` | **Splits:** `{args.splits}` (purged + 5d embargo)\n\n"
            )
            fh.write(md_table + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
