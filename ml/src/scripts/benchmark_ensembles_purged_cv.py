"""Phase 2: Purged Walk-Forward Empirical Ensemble Benchmark.

Evaluates candidate forecasting models on live watchlist OHLCV data from Supabase
using strict expanding-window Purged Walk-Forward CV with embargo (zero overlapping
target leakage across train/validation boundaries).

Metrics reported per (model, horizon):
  - Directional Accuracy + Binomial p-value vs 50%
  - Spearman Information Coefficient (IC)
  - Out-of-sample Return RMSE + Diebold-Mariano p-value vs naive momentum
  - Brier Score (raw vs Platt-calibrated probabilities)
  - Empirical 80% Prediction Interval Coverage (target = 80%)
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
from sklearn.linear_model import LogisticRegression, Ridge
from sklearn.preprocessing import StandardScaler

# Ensure ml/ is on sys.path when invoked directly
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.data.supabase_db import db  # noqa: E402
from src.features.temporal_indicators import compute_simplified_features  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

try:
    from xgboost import XGBRegressor

    HAS_XGB = True
except ImportError:
    HAS_XGB = False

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
    # Newey-West HAC variance with lag h-1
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
    df: pd.DataFrame, horizon_days: int
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """Build causal feature matrix, raw log-return targets, and realized vol scale."""
    feat_df = compute_simplified_features(df.copy())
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
) -> dict[str, dict[str, list[float]]]:
    """Run purged walk-forward CV for all candidate models on one symbol/horizon."""
    h = HORIZON_MAP[horizon_key]
    X, y_raw, h_vol = build_dataset(df, h)
    y_norm = y_raw / h_vol
    splits = purged_walk_forward_splits(len(X), n_splits=n_splits, purge_gap=h, embargo=5)
    if not splits:
        logger.warning("Skipping %s %s: insufficient bars (%d)", symbol, horizon_key, len(X))
        return {}

    close_ret_20 = X["returns_20d"].to_numpy() if "returns_20d" in X.columns else np.zeros(len(X))

    store: dict[str, dict[str, list[float]]] = {}

    def _rec(name: str, preds: np.ndarray, actuals: np.ndarray, vols: np.ndarray) -> None:
        if name not in store:
            store[name] = {"pred": [], "actual": [], "vol": []}
        store[name]["pred"].extend(preds.tolist())
        store[name]["actual"].extend(actuals.tolist())
        store[name]["vol"].extend(vols.tolist())

    X_np = X.to_numpy(dtype=np.float64)
    for tr_idx, va_idx in splits:
        X_tr, X_va = X_np[tr_idx], X_np[va_idx]
        y_tr_norm = y_norm[tr_idx]
        y_va_raw = y_raw[va_idx]
        vol_va = h_vol[va_idx]

        # 1. Naive momentum baseline
        naive_pred = np.clip(close_ret_20[va_idx] * (h / 20.0), -0.15, 0.15)
        _rec("naive_momentum", naive_pred, y_va_raw, vol_va)

        # 2. Regularized Ridge on vol-normalized targets
        scaler = StandardScaler()
        X_tr_s = scaler.fit_transform(X_tr)
        X_va_s = scaler.transform(X_va)
        ridge = Ridge(alpha=50.0)
        ridge.fit(X_tr_s, y_tr_norm)
        ridge_pred = ridge.predict(X_va_s) * vol_va
        _rec("ridge_volnorm", ridge_pred, y_va_raw, vol_va)

        xgb_pred = None
        if HAS_XGB:
            xgb = XGBRegressor(
                n_estimators=120,
                max_depth=3,
                learning_rate=0.04,
                subsample=0.8,
                colsample_bytree=0.7,
                reg_alpha=1.0,
                reg_lambda=5.0,
                random_state=42,
                n_jobs=2,
            )
            xgb.fit(X_tr, y_tr_norm)
            xgb_pred = xgb.predict(X_va) * vol_va
            _rec("xgb_volnorm", xgb_pred, y_va_raw, vol_va)

        lgbm_pred = None
        if HAS_LGBM:
            lgbm = LGBMRegressor(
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
            lgbm.fit(X_tr, y_tr_norm)
            lgbm_pred = lgbm.predict(X_va) * vol_va
            _rec("lgbm_volnorm", lgbm_pred, y_va_raw, vol_va)

        # Hybrid ensembles
        if xgb_pred is not None:
            _rec("hybrid_xgb_ridge", 0.5 * xgb_pred + 0.5 * ridge_pred, y_va_raw, vol_va)
        if xgb_pred is not None and lgbm_pred is not None:
            _rec(
                "hybrid_xgb_lgbm_ridge",
                (xgb_pred + lgbm_pred + ridge_pred) / 3.0,
                y_va_raw,
                vol_va,
            )

    return store


def summarize_results(
    aggregated: dict[tuple[str, str], dict[str, list[float]]],
) -> pd.DataFrame:
    """Compute statistical accuracy, calibration, DM significance, and coverage."""
    rows: list[dict[str, Any]] = []
    for (horizon, model), vals in sorted(aggregated.items()):
        pred = np.asarray(vals["pred"], dtype=np.float64)
        actual = np.asarray(vals["actual"], dtype=np.float64)
        vol = np.asarray(vals["vol"], dtype=np.float64)
        n = len(actual)
        if n == 0:
            continue

        # Directional accuracy + binomial p-value vs 50%
        hits = int(np.sum((pred > 0) == (actual > 0)))
        dir_acc = hits / n
        binom_p = float(stats.binomtest(hits, n, 0.5, alternative="two-sided").pvalue)

        # Spearman IC
        ic, ic_p = stats.spearmanr(pred, actual)
        ic = float(ic) if np.isfinite(ic) else 0.0

        # RMSE & Diebold-Mariano vs naive_momentum
        rmse = float(np.sqrt(np.mean((pred - actual) ** 2)))
        base = aggregated.get((horizon, "naive_momentum"))
        if base and model != "naive_momentum" and len(base["pred"]) == n:
            dm_z, dm_p = diebold_mariano_pvalue(
                pred - actual,
                np.asarray(base["pred"]) - actual,
                HORIZON_MAP[horizon],
            )
        else:
            dm_z, dm_p = 0.0, 1.0

        # Raw & Platt-calibrated Brier score
        y_bin = (actual > 0).astype(int)
        z_score = np.clip(pred / np.maximum(vol, 1e-6), -4.0, 4.0)
        p_raw = stats.norm.cdf(z_score)
        brier_raw = float(np.mean((p_raw - y_bin) ** 2))

        # Expanding split-half Platt calibration (strictly causal)
        mid = n // 2
        if mid >= 30 and len(np.unique(y_bin[:mid])) == 2:
            lr = LogisticRegression(C=1.0)
            lr.fit(z_score[:mid].reshape(-1, 1), y_bin[:mid])
            p_cal = lr.predict_proba(z_score[mid:].reshape(-1, 1))[:, 1]
            brier_cal = float(np.mean((p_cal - y_bin[mid:]) ** 2))
        else:
            brier_cal = brier_raw

        # Empirical 80% interval coverage (pred +/- 1.2816 * vol)
        lo = pred - 1.2816 * vol
        hi = pred + 1.2816 * vol
        cov80 = float(np.mean((actual >= lo) & (actual <= hi)))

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
                "dm_p": round(dm_p, 4),
                "brier_raw": round(brier_raw, 4),
                "brier_cal": round(brier_cal, 4),
                "cov80_pct": round(cov80 * 100.0, 1),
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

    aggregated: dict[tuple[str, str], dict[str, list[float]]] = {}
    for sym in symbols:
        df = db.fetch_ohlc_bars(sym, timeframe="d1", limit=1600)
        if df is None or len(df) < 250:
            logger.warning("Skipping %s: insufficient d1 bars", sym)
            continue
        logger.info("Benchmarking %s (%d d1 bars)...", sym, len(df))
        for h_key in horizons:
            res = evaluate_models_for_symbol(sym, df, h_key, n_splits=args.splits)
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
    print("\n## Purged Walk-Forward Ensemble Benchmark Results\n")
    print(md_table)

    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("## Purged Walk-Forward Ensemble Benchmark\n\n")
            fh.write(f"- **Symbols:** `{', '.join(symbols)}`\n")
            fh.write(
                f"- **Horizons:** `{', '.join(horizons)}` | **Splits:** `{args.splits}` (purged + 5d embargo)\n\n"
            )
            fh.write(md_table + "\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
