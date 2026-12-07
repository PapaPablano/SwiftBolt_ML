"""
Unified ML forecasting job - consolidates all daily forecast generation.

Merges:
- forecast_job.py (primary daily forecasts)
- multi_horizon_forecast_job.py (multi-horizon variant)
- multi_horizon_forecast.py (service layer)

Goals:
- Single write path to ml_forecasts table
- Eliminate redundant features rebuilds
- Explicit weight precedence with logging
- Version tracking for all outputs
"""

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).parent.parent))

from config.settings import settings
from src.data.data_validator import OHLCValidator
from src.data.supabase_db import db
from src.features.feature_cache import fetch_or_build_features
from src.features.lookahead_checks import (
    LookaheadViolation,
    assert_truncation_stable,
    run_synthetic_feature_guard,
)
from src.features.market_regime import MarketRegimeDetector
from src.features.support_resistance_detector import SupportResistanceDetector
from src.features.timeframe_consensus import add_consensus_to_forecast
from src.forecast_synthesizer import ForecastSynthesizer
from src.forecast_weights import get_default_weights
from src.intraday_daily_feedback import IntradayDailyFeedback
from src.models.baseline_forecaster import BaselineForecaster
from src.models.enhanced_ensemble_integration import get_production_ensemble
from src.models.tabpfn_forecaster import TabPFNForecaster, is_tabpfn_available
from src.monitoring.confidence_calibrator import ConfidenceCalibrator
from src.monitoring.forecast_quality import ForecastQualityMonitor
from src.monitoring.forecast_validator import ForecastValidator
from src.strategies.adaptive_supertrend_adapter import (  # noqa: E402
    get_adaptive_supertrend_adapter,
)
from src.strategies.supertrend_ai import SuperTrendAI

logging.basicConfig(
    level=getattr(
        logging,
        settings.log_level if isinstance(settings.log_level, str) else "INFO",
        logging.INFO,
    ),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


class UnifiedForecastProcessor:
    """Central forecast processor for framework horizons (1D, 5D, 10D, 20D)."""

    def __init__(self, redis_cache=None, metrics_file=None, model_type="xgboost"):
        """
        Initialize processor.

        Args:
            redis_cache: Optional Redis connection for distributed caching
            metrics_file: Optional file to write processing metrics
            model_type: Model type to use ('xgboost', 'tabpfn', or 'all')
        """
        self.redis_cache = redis_cache
        self.metrics_file = metrics_file or "unified_forecast_metrics.json"
        self.model_type = model_type
        self.metrics = {
            "start_time": datetime.now().isoformat(),
            "symbols_processed": 0,
            "feature_cache_hits": 0,
            "feature_cache_misses": 0,
            "forecast_times": [],
            "weight_sources": {},
            "db_writes": 0,
            "errors": [],
            "version_id": None,
        }

        # Initialize global calibrator once
        self.calibrator = ConfidenceCalibrator()
        self._load_calibrator()

        # Lazy-loaded benchmark OHLCV cache for Phase 3 cross-sectional features
        self._benchmark_bars_cache: tuple[pd.DataFrame | None, pd.DataFrame | None] | None = None

        # Validation metrics cached
        self.validation_metrics = self._load_validation_metrics()
        self.strict_guard_enabled = os.getenv("STRICT_LOOKAHEAD_CHECK", "0").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        if self.strict_guard_enabled:
            try:
                run_synthetic_feature_guard()
                logger.info("STRICT_LOOKAHEAD_CHECK enabled (synthetic guard passed)")
            except LookaheadViolation as exc:
                logger.error("Synthetic lookahead guard failed: %s", exc)
                raise

    def _get_benchmark_bars(self) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
        """Fetch SPY and QQQ daily OHLCV bars once per processor run for cross-sectional features."""
        if self._benchmark_bars_cache is not None:
            return self._benchmark_bars_cache

        spy_df: pd.DataFrame | None = None
        qqq_df: pd.DataFrame | None = None
        try:
            spy_raw = db.fetch_ohlc_bars("SPY", timeframe="d1", limit=400)
            if spy_raw is not None and not spy_raw.empty:
                spy_df = spy_raw
        except Exception as exc:
            logger.debug("Could not load SPY benchmark bars: %s", exc)

        try:
            qqq_raw = db.fetch_ohlc_bars("QQQ", timeframe="d1", limit=400)
            if qqq_raw is not None and not qqq_raw.empty:
                qqq_df = qqq_raw
        except Exception as exc:
            logger.debug("Could not load QQQ benchmark bars: %s", exc)

        self._benchmark_bars_cache = (spy_df, qqq_df)
        logger.info(
            "Loaded Phase 3 benchmark bars: SPY=%d rows, QQQ=%d rows",
            len(spy_df) if spy_df is not None else 0,
            len(qqq_df) if qqq_df is not None else 0,
        )
        return self._benchmark_bars_cache

    def _load_calibrator(self):
        """Load confidence calibrator from DB."""
        try:
            historical = db.fetch_historical_forecasts_for_calibration(
                lookback_days=90,
                min_samples=100,
            )
            if historical is not None and len(historical) >= 100:
                results = self.calibrator.fit(historical)
                logger.info(f"Calibrator fitted with {len(historical)} samples")
                for result in results:
                    try:
                        # Parse bucket string like "50-60%"
                        bucket_parts = result.bucket.replace("%", "").split("-")
                        bucket_low = float(bucket_parts[0]) / 100
                        bucket_high = float(bucket_parts[1]) / 100

                        db.upsert_confidence_calibration(
                            horizon="global",
                            bucket_low=bucket_low,
                            bucket_high=bucket_high,
                            predicted_confidence=result.predicted_confidence,
                            actual_accuracy=result.actual_accuracy,
                            adjustment_factor=result.adjustment_factor,
                            n_samples=result.n_samples,
                            is_calibrated=result.is_calibrated,
                        )
                    except Exception as exc:
                        logger.warning(f"Failed to persist calibration: {exc}")
        except Exception as e:
            logger.warning(f"Could not load calibrator: {e}")

    def _load_validation_metrics(self) -> Optional[Dict]:
        """Load validation metrics for logging."""
        try:
            lookback = int(os.getenv("FORECAST_VALIDATION_LOOKBACK_DAYS", "90"))
            forecasts_df, actuals_df = db.fetch_forecast_validation_data(lookback_days=lookback)
            if forecasts_df.empty or actuals_df.empty:
                return None

            validator = ForecastValidator()
            metrics = validator.validate(forecasts_df, actuals_df)
            return metrics.to_dict()
        except Exception as e:
            logger.warning(f"Could not load validation metrics: {e}")
            return None

    def _maybe_run_strict_guard(
        self,
        df: pd.DataFrame,
        *,
        sentiment_series: pd.Series | None,
        symbol: str,
    ) -> None:
        """Optional heavy-weight guard to ensure truncation stability."""
        if not self.strict_guard_enabled or df is None or len(df) < 3:
            return
        try:
            assert_truncation_stable(df, sentiment_series=sentiment_series)
        except LookaheadViolation as exc:
            logger.error("Strict lookahead guard failed for %s: %s", symbol, exc)
            raise

    def _get_weight_source(self, symbol: str, symbol_id: str, horizon: str) -> tuple:
        """
        Get forecast layer weights with explicit precedence using IntradayDailyFeedback.

        Priority order (handled by IntradayDailyFeedback):
        1. Fresh intraday-calibrated weights (< staleness threshold)
        2. Stale intraday-calibrated weights (with warning)
        3. Symbol-specific weights from database
        4. Default weights

        Returns:
            (ForecastWeights object, source_name)
        """
        try:
            # Use IntradayDailyFeedback abstraction layer (as per INTEGRATION_WORKFLOW_GUIDE.md)
            feedback_loop = IntradayDailyFeedback()
            weights_obj, source = feedback_loop.get_best_weights(symbol, horizon)

            # Track weight source in metrics
            source_key = source.split()[0].lower() if source else "default"
            if "intraday" in source_key or "calibrated" in source_key:
                self.metrics["weight_sources"]["intraday"] = (
                    self.metrics["weight_sources"].get("intraday", 0) + 1
                )
            elif "symbol" in source_key:
                self.metrics["weight_sources"]["daily_symbol"] = (
                    self.metrics["weight_sources"].get("daily_symbol", 0) + 1
                )
            else:
                self.metrics["weight_sources"]["default"] = (
                    self.metrics["weight_sources"].get("default", 0) + 1
                )

            logger.debug(f"Using weights from {source} for {symbol} {horizon}")
            return weights_obj, source

        except Exception as e:
            logger.warning(
                f"IntradayDailyFeedback failed for {symbol} {horizon}: {e}. Using default weights."
            )
            # Fallback to default weights
            defaults = get_default_weights()
            self.metrics["weight_sources"]["default"] = (
                self.metrics["weight_sources"].get("default", 0) + 1
            )
            return defaults, "default (fallback)"

    @staticmethod
    def _detect_regime_label(df: pd.DataFrame) -> str:
        """
        Classify the current market regime using HMM on the OHLC data.

        Returns one of: 'trending', 'mean_reverting', 'unknown'.
        The label is determined by mapping the last HMM state to the state
        with the highest mean absolute return (trending) vs the lowest
        (mean-reverting / choppy).
        """
        try:
            if df is None or len(df) < 60:
                return "unknown"

            detector = MarketRegimeDetector(n_states=3)
            regimes, _ = detector.transform(df)
            if not detector.is_fitted:
                return "unknown"

            current_regime = int(regimes[-1])

            # Compute mean absolute return per regime to label states
            returns = df["close"].pct_change().fillna(0.0).values
            regime_abs_ret: dict[int, float] = {}
            for state in range(detector.n_states):
                mask = regimes == state
                if mask.sum() > 0:
                    regime_abs_ret[state] = float(np.mean(np.abs(returns[mask])))
                else:
                    regime_abs_ret[state] = 0.0

            sorted_states = sorted(regime_abs_ret, key=regime_abs_ret.get)  # type: ignore[arg-type]
            trending_state = sorted_states[-1]  # highest abs return
            mean_rev_state = sorted_states[0]  # lowest abs return

            if current_regime == trending_state:
                return "trending"
            elif current_regime == mean_rev_state:
                return "mean_reverting"
            else:
                return "unknown"
        except Exception as exc:
            logger.warning("Regime detection failed: %s", exc)
            return "unknown"

    @staticmethod
    def _apply_regime_weight_adjustment(
        weights: "ForecastWeights",
        regime: str,
        horizon_days: int,
    ) -> "ForecastWeights":
        """
        Adjust ensemble model weights based on detected market regime.

        Only applies to 5D and 10D horizons where regime signal is actionable.
        Boost factor is 20% relative to the model's current weight.

        - trending: boost LSTM weight (captures momentum)
        - mean_reverting / choppy: boost ARIMA-GARCH weight (better for reversion)
        - unknown: no adjustment

        Returns a *new* ForecastWeights instance (original is not mutated).
        """
        if horizon_days not in (5, 10):
            return weights
        if regime == "unknown":
            return weights

        from copy import deepcopy

        adjusted = deepcopy(weights)

        # Read current model-level weights
        model_w = adjusted.get_ensemble_weights_for_model_count(2)
        lstm_w = model_w.get("lstm_confidence", 0.50)
        arima_w = model_w.get("arima_confidence", 0.50)

        boost = 0.20  # 20% relative boost

        if regime == "trending":
            lstm_w *= 1.0 + boost
        elif regime == "mean_reverting":
            arima_w *= 1.0 + boost

        # Re-normalise so they sum to 1.0
        total = lstm_w + arima_w
        lstm_w /= total
        arima_w /= total

        # Patch the ensemble_weights dict on the adjusted object
        adjusted.ensemble_weights = {
            "base_confidence": lstm_w,
            "agreement_bonus": arima_w,
        }

        logger.info(
            "Regime-adjusted ensemble weights (regime=%s, horizon=%dD): " "LSTM=%.2f, ARIMA=%.2f",
            regime,
            horizon_days,
            lstm_w,
            arima_w,
        )
        return adjusted

    def process_symbol(
        self,
        symbol: str,
        horizons: list = None,
        force_refresh: bool = False,
    ) -> Dict:
        """
        Generate forecast for single symbol across all horizons.

        This method reuses the core logic from forecast_job.py but with
        improved metrics tracking and explicit weight source logging.

        Args:
            symbol: Symbol ticker
            horizons: List of horizons ['1D', '5D', '10D', '20D']
            force_refresh: Skip cache, rebuild features

        Returns:
            Processing result dict
        """
        if horizons is None:
            horizons = settings.forecast_horizons

        # Focus on framework horizons (1D/5D/10D/20D)
        focus_horizons = {"1D", "5D", "10D", "20D"}
        requested_horizons = [str(h).upper() for h in horizons]
        invalid_horizons = [h for h in requested_horizons if h not in focus_horizons]
        if invalid_horizons:
            logger.warning("Skipping invalid horizons: %s", ", ".join(invalid_horizons))
        horizons = [h for h in requested_horizons if h in focus_horizons]

        start_time = time.time()
        result = {
            "symbol": symbol,
            "success": False,
            "error": None,
            "forecasts": {},
            "processing_time": 0,
            "feature_cache_hit": False,
            "weight_source": {},
        }

        try:
            logger.info(f"Processing {symbol}...")

            # === STEP 1: Get features (with Redis cache if available) ===
            feature_start = time.time()
            cutoff_ts = pd.Timestamp.utcnow().normalize()
            features_by_tf = fetch_or_build_features(
                db=db,
                symbol=symbol,
                limits={
                    "m15": 500,
                    "h1": 500,
                    "h4": 400,
                    "d1": 252,
                    "w1": 260,
                },
                cutoff_ts=cutoff_ts,
                force_refresh=force_refresh,
            )
            feature_time = time.time() - feature_start
            df = features_by_tf.get("d1", pd.DataFrame())

            # Estimate cache hit based on timing
            cache_hit = feature_time < 0.5
            result["feature_cache_hit"] = cache_hit
            if cache_hit:
                self.metrics["feature_cache_hits"] += 1
            else:
                self.metrics["feature_cache_misses"] += 1

            if len(df) < settings.min_bars_for_training:
                logger.warning(
                    f"Insufficient data for {symbol}: {len(df)} bars "
                    f"(need {settings.min_bars_for_training})"
                )
                result["error"] = "insufficient_data"
                return result

            # Get symbol_id
            symbol_id = db.get_symbol_id(symbol)
            mtf_signals = self._fetch_mtf_signals(symbol_id)

            # === STEP 1.5: Load sentiment (when enabled) ===
            sentiment_series = None
            if getattr(settings, "enable_sentiment_features", False):
                try:
                    from src.features.stock_sentiment import (
                        get_historical_sentiment_series,
                        validate_sentiment_variance,
                    )

                    # Validate sentiment has variance before using
                    if validate_sentiment_variance(symbol, lookback_days=100):
                        start_date = pd.to_datetime(df["ts"]).min().date()
                        end_date = pd.to_datetime(df["ts"]).max().date()
                        sentiment_series = get_historical_sentiment_series(
                            symbol=symbol,
                            start_date=start_date,
                            end_date=end_date,
                            use_finviz_realtime=True,
                        )
                        logger.info(
                            f"Sentiment loaded for {symbol} (std={sentiment_series.std():.4f})"
                        )
                    else:
                        logger.warning(f"Sentiment variance check failed for {symbol}, skipping")
                except Exception as e:
                    logger.warning(f"Sentiment loading failed for {symbol}: {e}")

            self._maybe_run_strict_guard(df, sentiment_series=sentiment_series, symbol=symbol)

            # === STEP 2: Data validation ===
            validator = OHLCValidator()
            df, validation_result = validator.validate(df, fix_issues=True)
            data_quality_score = validator.get_data_quality_score(df)

            # Calculate quality multipliers
            data_quality_multiplier = max(
                0.9, 1.0 - (validation_result.rows_flagged / max(1, len(df)) * 0.2)
            )
            sample_size_multiplier = min(1.0, len(df) / settings.min_bars_for_high_confidence)

            # === STEP 3: Extract S/R levels ===
            sr_detector = SupportResistanceDetector()
            sr_levels = sr_detector.find_all_levels(df)
            current_price = df["close"].iloc[-1]

            # === STEP 4: SuperTrend processing ===
            supertrend_data = None
            try:
                supertrend = SuperTrendAI(df)
                st_df, st_info_raw = supertrend.calculate()

                supertrend_data = {
                    "supertrend_factor": st_info_raw["target_factor"],
                    "supertrend_performance": st_info_raw["performance_index"],
                    "supertrend_signal": int(st_df["supertrend_signal"].iloc[-1]),
                    "trend_label": st_info_raw["current_trend"],
                    "trend_confidence": st_info_raw["signal_strength"],
                    "stop_level": float(st_df["supertrend"].iloc[-1]),
                    "trend_duration_bars": st_info_raw["trend_duration_bars"],
                }
            except Exception as e:
                logger.warning(f"SuperTrend AI failed for {symbol}: {e}")
                st_info_raw = {
                    "current_trend": "NEUTRAL",
                    "signal_strength": 5,
                    "performance_index": 0.5,
                    "atr": current_price * 0.02,
                }

            # Optional AdaptiveSuperTrend replacement
            if getattr(settings, "enable_adaptive_supertrend", False):
                adapter = get_adaptive_supertrend_adapter(
                    metric_objective=getattr(settings, "adaptive_st_metric_objective", "sharpe"),
                    cache_enabled=getattr(settings, "adaptive_st_caching", True),
                    cache_ttl_hours=getattr(settings, "adaptive_st_cache_ttl_hours", 24),
                    min_bars=getattr(settings, "adaptive_st_min_bars", 60),
                    enable_optimization=getattr(settings, "adaptive_st_optimization", True),
                )
                adaptive_signal = adapter.compute_signal(symbol, df, "d1")
                if adaptive_signal:
                    st_info_raw = {
                        "current_trend": "BULL" if adaptive_signal["trend"] == 1 else "BEAR",
                        "signal_strength": adaptive_signal["signal_strength"],
                        "performance_index": adaptive_signal["performance_index"],
                        "atr": adaptive_signal["distance_pct"] * current_price,
                        "trend_duration_bars": adaptive_signal["trend_duration"],
                        "target_factor": adaptive_signal["factor"],
                    }
                    supertrend_data = {
                        "supertrend_factor": adaptive_signal["factor"],
                        "supertrend_performance": adaptive_signal["performance_index"],
                        "supertrend_signal": adaptive_signal["trend"],
                        "trend_label": "BULL" if adaptive_signal["trend"] == 1 else "BEAR",
                        "trend_confidence": adaptive_signal["signal_strength"],
                        "stop_level": adaptive_signal["supertrend_value"],
                        "trend_duration_bars": adaptive_signal["trend_duration"],
                    }

            # === STEP 5: Generate forecasts for each horizon ===
            for horizon in horizons:
                try:
                    horizon_key = str(horizon).upper()
                    logger.info(
                        "Generating forecast for %s - Horizon: %s (days=%s)",
                        symbol,
                        horizon_key,
                        {"1D": 1, "5D": 5, "10D": 10, "20D": 20}.get(horizon_key, 1),
                    )

                    # Get horizon days
                    horizon_days = {
                        "1D": 1,
                        "5D": 5,
                        "10D": 10,
                        "20D": 20,
                    }.get(horizon_key, 1)

                    # Initialize before model loop (used by _save_model_forecast when model_type=all)
                    quality_score = None
                    quality_issues: list = []

                    # Determine which model(s) to use based on model_type setting
                    models_to_run = []
                    if self.model_type == "xgboost":
                        models_to_run = ["xgboost"]
                    elif self.model_type == "tabpfn":
                        models_to_run = ["tabpfn"]
                    elif self.model_type == "all":
                        models_to_run = ["xgboost", "tabpfn"]

                    # We'll use the first model's prediction for synthesis
                    # If running 'all', both will be saved to DB separately
                    ml_pred = None
                    current_model_type = models_to_run[0] if models_to_run else "xgboost"

                    for model_name in models_to_run:
                        try:
                            if model_name == "tabpfn":
                                # Use TabPFN forecaster
                                if not is_tabpfn_available():
                                    logger.warning("TabPFN not available, skipping")
                                    continue

                                logger.info(f"Using TabPFN forecaster for {symbol} {horizon_key}")
                                tabpfn = TabPFNForecaster(device="cpu")  # Use CPU for stability
                                tabpfn.fit(df, horizon_days=horizon_days)
                                model_pred = tabpfn.predict(df, horizon_days=horizon_days)
                                current_model_type = "tabpfn"

                                # If this is the first/only model, use it for synthesis
                                if ml_pred is None:
                                    ml_pred = model_pred

                                logger.info(
                                    f"TabPFN prediction for {symbol} {horizon_key}: "
                                    f"{model_pred.get('label', 'unknown').upper()} "
                                    f"({model_pred.get('confidence', 0):.0%} conf)"
                                )

                                # If running 'all', save TabPFN forecast separately (full coverage)
                                if self.model_type == "all":
                                    self._save_model_forecast(
                                        symbol_id,
                                        horizon_key,
                                        model_pred,
                                        "tabpfn",
                                        df,
                                        supertrend_data,
                                        quality_score,
                                        quality_issues,
                                    )

                            else:  # xgboost (default ensemble)
                                # Use production ensemble (includes Transformer if ENABLE_TRANSFORMER=true)
                                # Fallback to BaselineForecaster if ensemble training fails
                                try:
                                    # Get production ensemble (reads ENABLE_TRANSFORMER env var)
                                    ensemble = get_production_ensemble(
                                        horizon=horizon_key,
                                        symbol_id=symbol_id,
                                    )

                                    # Prepare training data using BaselineForecaster's method
                                    # Includes Phase 3 SPY/QQQ cross-sectional features when available
                                    spy_df, qqq_df = self._get_benchmark_bars()
                                    baseline_prep = BaselineForecaster()
                                    X_train, y_train = baseline_prep.prepare_training_data(
                                        df,
                                        horizon_days=horizon_days,
                                        sentiment_series=sentiment_series,
                                        spy_df=spy_df,
                                        qqq_df=qqq_df,
                                    )

                                    if (
                                        len(X_train) >= settings.min_bars_for_training
                                        and len(y_train) > 0
                                    ):
                                        # Calculate training data range (features correspond to indices after min_offset)
                                        min_offset = (
                                            50 if len(df) >= 100 else (26 if len(df) >= 60 else 14)
                                        )
                                        start_idx = max(min_offset, 14)
                                        end_idx = len(df) - horizon_days

                                        # Align OHLC data with training features
                                        # Features are created for indices [start_idx, end_idx)
                                        ohlc_train = df.iloc[start_idx:end_idx].copy()

                                        # Train ensemble
                                        ensemble.train(
                                            features_df=X_train,
                                            labels_series=y_train,
                                            ohlc_df=ohlc_train,
                                        )

                                        # Build causal features for the latest bar (df.iloc[-1])
                                        # strictly out-of-sample instead of reusing X_train.tail(1)
                                        X_latest = baseline_prep.prepare_latest_features(
                                            df,
                                            sentiment_series=sentiment_series,
                                            spy_df=spy_df,
                                            qqq_df=qqq_df,
                                        ).reindex(columns=X_train.columns, fill_value=0.0)

                                        # Get prediction using today's latest bar and full OHLC history
                                        model_pred = ensemble.predict(
                                            features_df=X_latest,
                                            ohlc_df=df,
                                        )
                                        current_model_type = "xgboost"

                                        # If this is the first/only model, use it for synthesis
                                        if ml_pred is None:
                                            ml_pred = model_pred

                                        logger.info(
                                            f"Ensemble prediction for {symbol} {horizon_key}: "
                                            f"{model_pred.get('label', 'unknown').upper()} "
                                            f"({model_pred.get('confidence', 0):.0%} conf, "
                                            f"n_models={model_pred.get('n_models', 0)})"
                                        )

                                        # If running 'all', save Ensemble forecast separately (full coverage)
                                        if self.model_type == "all":
                                            self._save_model_forecast(
                                                symbol_id,
                                                horizon_key,
                                                model_pred,
                                                "xgboost",
                                                df,
                                                supertrend_data,
                                                quality_score,
                                                quality_issues,
                                            )
                                    else:
                                        logger.warning(
                                            f"Insufficient training data for ensemble: "
                                            f"{len(X_train)} samples (need {settings.min_bars_for_training})"
                                        )
                                        raise ValueError("Insufficient training data")
                                except Exception as e:
                                    logger.warning(
                                        f"Ensemble training/prediction failed for {symbol} {horizon_key}: {e}. "
                                        f"Falling back to BaselineForecaster."
                                    )
                                    # Fallback to BaselineForecaster
                                    baseline_forecaster = BaselineForecaster()
                                    baseline_forecaster.fit(df, horizon_days=horizon_days)
                                    model_pred = baseline_forecaster.predict(
                                        df, horizon_days=horizon_days
                                    )
                                    if ml_pred is None:
                                        ml_pred = model_pred

                        except Exception as model_error:
                            logger.error(
                                f"Error with {model_name} model for {symbol} {horizon_key}: {model_error}"
                            )
                            if ml_pred is None:
                                # Fall back to baseline if no model worked
                                baseline_forecaster = BaselineForecaster()
                                baseline_forecaster.fit(df, horizon_days=horizon_days)
                                ml_pred = baseline_forecaster.predict(df, horizon_days=horizon_days)
                                current_model_type = "baseline"

                    # Get layer weights with explicit source tracking (using IntradayDailyFeedback)
                    weights, weight_source = self._get_weight_source(symbol, symbol_id, horizon_key)
                    result["weight_source"][horizon_key] = weight_source

                    # Regime-conditioned weight adjustment for 5D/10D horizons
                    if horizon_days in (5, 10):
                        regime_label = self._detect_regime_label(df)
                        weights = self._apply_regime_weight_adjustment(
                            weights, regime_label, horizon_days
                        )
                        logger.info(
                            "Regime for %s %s: %s",
                            symbol,
                            horizon_key,
                            regime_label,
                        )

                    # Create synthesizer
                    synthesizer = ForecastSynthesizer(weights=weights)

                    # Generate synthesis
                    if horizon_days == 1:
                        synth_result = synthesizer.generate_1d_forecast(
                            current_price=current_price,
                            df=df,
                            supertrend_info=st_info_raw,
                            sr_response=sr_levels,
                            ensemble_result=ml_pred,
                            symbol=symbol,
                        )
                    else:
                        synth_result = synthesizer.generate_forecast(
                            current_price=current_price,
                            df=df,
                            supertrend_info=st_info_raw,
                            sr_response=sr_levels,
                            ensemble_result=ml_pred,
                            horizon_days=horizon_days,
                            symbol=symbol,
                            timeframe="d1",
                        )

                    # Build forecast dict
                    synthesis = synth_result.to_dict()
                    synthesis["horizon"] = horizon_key.lower()
                    forecast_return = ml_pred.get("forecast_return")
                    if forecast_return is None and current_price:
                        forecast_return = (synth_result.target - current_price) / current_price

                    # Prefer ensemble confidence when available (avoid crushing to 0.40 synthesis floor)
                    ml_conf = ml_pred.get("confidence") if isinstance(ml_pred, dict) else None
                    base_confidence = (
                        float(ml_conf)
                        if (
                            ml_conf is not None
                            and float(ml_conf) > 0
                            and ml_pred.get("n_models", 0) >= 1
                        )
                        else float(synth_result.confidence)
                    )

                    forecast = {
                        "label": synth_result.direction.lower(),
                        "confidence": base_confidence,
                        "horizon": horizon_key,
                        "points": self._build_forecast_points(
                            synth_result, df["ts"].iloc[-1], horizon_days
                        ),
                        "synthesis": synthesis,
                        "weight_source": weight_source,
                        "forecast_return": (
                            float(forecast_return) if forecast_return is not None else None
                        ),
                    }

                    # Apply confidence calibration
                    raw_confidence = forecast["confidence"]
                    adjusted_confidence = raw_confidence

                    if raw_confidence >= 0.75:
                        # Trust the model when highly confident; skip crushing
                        adjusted_confidence = float(np.clip(raw_confidence, 0.50, 0.95))
                    else:
                        if self.calibrator.is_fitted:
                            adjusted_confidence = self.calibrator.calibrate(adjusted_confidence)
                        adjusted_confidence *= data_quality_multiplier
                        adjusted_confidence *= sample_size_multiplier
                        adjusted_confidence = float(np.clip(adjusted_confidence, 0.35, 0.95))

                    forecast["confidence"] = adjusted_confidence
                    forecast["raw_confidence"] = raw_confidence

                    # Add consensus scoring (cross-timeframe alignment)
                    try:
                        forecast = add_consensus_to_forecast(forecast, symbol_id)
                        logger.debug(
                            f"Consensus for {symbol} {horizon_key}: "
                            f"{forecast.get('consensus_direction', 'unknown')} "
                            f"(alignment={forecast.get('alignment_score', 0):.2f})"
                        )
                    except Exception as e:
                        logger.warning(f"Consensus scoring failed for {symbol} {horizon_key}: {e}")

                    # Quality gating + issue tracking
                    model_agreement_val = (
                        float(ml_pred["agreement"])
                        if isinstance(ml_pred, dict) and ml_pred.get("agreement") is not None
                        else float(forecast.get("model_agreement", 0.75))
                    )
                    quality_context = {
                        "confidence": adjusted_confidence,
                        "model_agreement": model_agreement_val,
                        "created_at": datetime.now(),
                        "conflicting_signals": 0,
                    }
                    quality_issues = ForecastQualityMonitor.check_quality_issues(quality_context)
                    quality_score = None
                    if isinstance(forecast.get("synthesis"), dict):
                        quality_score = forecast["synthesis"].get("quality_score")

                    confidence_gate_passed = adjusted_confidence >= settings.confidence_threshold
                    confidence_quality = (
                        "high"
                        if adjusted_confidence >= settings.confidence_threshold
                        else "medium" if adjusted_confidence >= 0.45 else "low"
                    )
                    if not confidence_gate_passed:
                        quality_issues.append(
                            {
                                "level": "warning",
                                "type": "below_threshold",
                                "message": (
                                    f"Confidence {adjusted_confidence:.0%} below "
                                    f"threshold {settings.confidence_threshold:.0%}"
                                ),
                                "action": "review",
                            }
                        )

                    # Compute realized horizon volatility for label reconciliation & quantiles
                    close_series = pd.to_numeric(df["close"], errors="coerce").dropna()
                    log_rets = np.log(close_series / close_series.shift(1)).dropna()
                    daily_vol = float(log_rets.tail(20).std()) if len(log_rets) >= 5 else 0.015
                    daily_vol = float(np.clip(daily_vol, 0.005, 0.10))
                    h_days_synthesis = self._horizon_to_days(horizon_key)
                    ml_vol = (
                        float(ml_pred["forecast_volatility"])
                        if isinstance(ml_pred, dict)
                        and ml_pred.get("forecast_volatility") is not None
                        and float(ml_pred["forecast_volatility"]) > 0
                        else 0.0
                    )
                    horizon_vol = max(ml_vol, daily_vol * float(np.sqrt(max(1, h_days_synthesis))))

                    final_target_price: float | None = None
                    ci_lower_price: float | None = None
                    ci_upper_price: float | None = None
                    q10_val: float | None = None
                    q25_val: float | None = None
                    q50_val: float | None = None
                    q75_val: float | None = None
                    q90_val: float | None = None

                    if isinstance(forecast.get("synthesis"), dict):
                        synthesis = forecast["synthesis"]
                        synthesis["confidence_gate"] = {
                            "passed": confidence_gate_passed,
                            "threshold": settings.confidence_threshold,
                            "quality": confidence_quality,
                        }
                        # Persist raw (model) confidence before overwriting with calibrated
                        synthesis["raw_confidence"] = raw_confidence
                        synthesis["confidence"] = forecast["confidence"]

                        current_price_value = float(
                            synthesis.get("current_price") or current_price or 0.0
                        )
                        model_target = float(synthesis.get("target") or current_price_value)
                        base_return = forecast.get("forecast_return")
                        if base_return is None and current_price_value > 0:
                            base_return = (model_target - current_price_value) / current_price_value
                        base_return = float(base_return or 0.0)

                        horizon_weight = min(h_days_synthesis / 20.0, 1.0)

                        # Multi-timeframe consensus adjustment
                        dominant_tf, secondary_tf = self._dominant_timeframes(h_days_synthesis)
                        dominant_signal = mtf_signals.get(dominant_tf, {})
                        dominant_trend = dominant_signal.get("supertrend_trend")
                        if dominant_trend is None:
                            dominant_trend = 0.5
                        dominant_strength = dominant_signal.get("signal_confidence", 5) / 10.0
                        mtf_bias = (dominant_trend - 0.5) * 2.0
                        mtf_adjustment = mtf_bias * dominant_strength * 0.02

                        adjusted_return = base_return + mtf_adjustment
                        model_target_adjusted = current_price_value * (1 + adjusted_return)

                        if confidence_quality == "high":
                            model_weight = 1.0
                        elif confidence_quality == "medium":
                            model_weight = 0.5 + (horizon_weight * 0.3)
                        else:
                            model_weight = 0.2 + (horizon_weight * 0.2)

                        adjusted_target = (
                            model_target_adjusted * model_weight
                            + current_price_value * (1 - model_weight)
                        )

                        logger.info(
                            "%s: conf=%.2f, model_weight=%.2f, target=%.2f vs current=%.2f",
                            horizon_key,
                            adjusted_confidence,
                            model_weight,
                            adjusted_target,
                            current_price_value,
                        )

                        final_target_price = round(float(adjusted_target), 2)
                        synthesis["target"] = final_target_price
                        if synthesis.get("tp1") is not None:
                            synthesis["tp1"] = final_target_price

                        for point in forecast.get("points", []):
                            if point.get("type") == "target":
                                point["value"] = final_target_price
                                point["price"] = final_target_price

                        if current_price_value > 0:
                            final_return = float(
                                (adjusted_target - current_price_value) / current_price_value
                            )
                            forecast["forecast_return"] = final_return

                            # Reconcile directional label with final_return using a
                            # volatility-scaled neutral deadzone so label & return never contradict.
                            deadzone = max(0.002, 0.15 * horizon_vol)
                            if final_return > deadzone:
                                forecast["label"] = "bullish"
                            elif final_return < -deadzone:
                                forecast["label"] = "bearish"
                            else:
                                forecast["label"] = "neutral"
                            synthesis["direction"] = forecast["label"]

                            # Distribution quantiles & conformal-calibrated 80% interval around target.
                            # Multi-day horizons use empirically calibrated conformal z-multipliers
                            # to correct fat-tail under-coverage observed in purged walk-forward CV.
                            conformal_z80_map = {1: 1.2816, 5: 1.45, 10: 1.55, 20: 1.65}
                            z80 = conformal_z80_map.get(h_days_synthesis, 1.45)
                            z50 = z80 * (0.6745 / 1.2816)
                            q50_val = final_target_price
                            q25_val = round(
                                max(
                                    0.01,
                                    final_target_price * float(np.exp(-z50 * horizon_vol)),
                                ),
                                2,
                            )
                            q75_val = round(
                                final_target_price * float(np.exp(z50 * horizon_vol)),
                                2,
                            )
                            q10_val = round(
                                max(
                                    0.01,
                                    final_target_price * float(np.exp(-z80 * horizon_vol)),
                                ),
                                2,
                            )
                            q90_val = round(
                                final_target_price * float(np.exp(z80 * horizon_vol)),
                                2,
                            )
                            ci_lower_price = q10_val
                            ci_upper_price = q90_val

                    # Extract ensemble telemetry from ml_pred
                    ensemble_weights = ml_pred.get("weights") if isinstance(ml_pred, dict) else None
                    n_models_val = (
                        int(ml_pred["n_models"])
                        if isinstance(ml_pred, dict) and ml_pred.get("n_models") is not None
                        else None
                    )
                    ensemble_type_val: str | None = None
                    if isinstance(ensemble_weights, dict) and ensemble_weights:
                        active_models = [
                            str(k).upper()
                            for k, w in ensemble_weights.items()
                            if w is not None and float(w) > 0
                        ]
                        if active_models:
                            ensemble_type_val = "+".join(active_models)
                    component_preds = (
                        ml_pred.get("component_predictions") if isinstance(ml_pred, dict) else None
                    )
                    model_preds_map: dict[str, Any] | None = None
                    model_confs_map: dict[str, Any] | None = None
                    if isinstance(component_preds, dict) and component_preds:
                        model_preds_map = {
                            k: (v.get("label") if isinstance(v, dict) else v)
                            for k, v in component_preds.items()
                        }
                        model_confs_map = {
                            k: (v.get("confidence") if isinstance(v, dict) else None)
                            for k, v in component_preds.items()
                        }

                    is_suppressed = forecast["label"] == "neutral" and forecast["confidence"] < 0.52
                    result["forecasts"][horizon] = forecast

                    # === STEP 6: Write to database ===
                    # When model_type=='all', both models were already saved in the loop; skip main write to avoid duplicate
                    if self.model_type != "all":
                        db.upsert_forecast(
                            symbol_id=symbol_id,
                            horizon=forecast["horizon"],
                            overall_label=forecast["label"],
                            confidence=forecast["confidence"],
                            points=forecast["points"],
                            forecast_return=forecast.get("forecast_return"),
                            supertrend_data=supertrend_data,
                            quality_score=quality_score,
                            quality_issues=quality_issues,
                            model_agreement=model_agreement_val,
                            synthesis_data=forecast.get("synthesis"),
                            model_predictions=model_preds_map,
                            model_confidences=model_confs_map,
                            ensemble_method="simple_avg" if (n_models_val or 0) <= 2 else "ridge",
                            ensemble_weights=ensemble_weights,
                            confidence_source="ensemble_calibrated",
                            timeframe="d1",
                            model_type=current_model_type,
                            target_price=final_target_price,
                            ci_lower=ci_lower_price,
                            ci_upper=ci_upper_price,
                            ensemble_type=ensemble_type_val,
                            n_models=n_models_val,
                            q10=q10_val,
                            q25=q25_val,
                            q50=q50_val,
                            q75=q75_val,
                            q90=q90_val,
                            suppressed=is_suppressed,
                        )
                        self.metrics["db_writes"] += 1
                        logger.info(
                            f"Saved {horizon_key} forecast for {symbol}: "
                            f"{forecast['label'].upper()} "
                            f"({forecast['confidence']:.0%} conf, target={final_target_price}, "
                            f"CI=[{ci_lower_price}, {ci_upper_price}], source={weight_source})"
                        )
                    else:
                        self.metrics["db_writes"] += 2  # Both models saved in loop
                        logger.info(
                            f"Saved both forecasts for {symbol} {horizon_key}: tabpfn + ensemble"
                        )

                except Exception as e:
                    logger.error(f"Error generating {horizon_key} forecast for {symbol}: {e}")
                    self.metrics["errors"].append(
                        {
                            "symbol": symbol,
                            "horizon": horizon_key,
                            "error": str(e),
                            "timestamp": datetime.now().isoformat(),
                        }
                    )

            result["success"] = len(result["forecasts"]) > 0

        except Exception as e:
            logger.error(f"Error processing {symbol}: {e}", exc_info=True)
            result["error"] = str(e)
            self.metrics["errors"].append(
                {
                    "symbol": symbol,
                    "error": str(e),
                    "timestamp": datetime.now().isoformat(),
                }
            )

        finally:
            result["processing_time"] = time.time() - start_time
            self.metrics["forecast_times"].append(result["processing_time"])
            self.metrics["symbols_processed"] += 1

        return result

    def _build_forecast_points(self, synth_result, current_ts, horizon_days):
        """Build forecast points from synthesis result."""
        target_ts = current_ts + timedelta(days=horizon_days)
        current_price = float(synth_result.current_price or synth_result.target)
        target_price = float(synth_result.target)
        lower_band = float(synth_result.lower_band)
        upper_band = float(synth_result.upper_band)
        return [
            {
                "ts": current_ts.isoformat(),
                "value": current_price,
                "lower": current_price,
                "upper": current_price,
                "price": current_price,
                "type": "current",
            },
            {
                "ts": target_ts.isoformat(),
                "value": target_price,
                "lower": lower_band,
                "upper": upper_band,
                "price": target_price,
                "type": "target",
            },
        ]

    @staticmethod
    def _horizon_to_days(horizon: str) -> int:
        horizon_key = str(horizon).upper()
        return {
            "1D": 1,
            "5D": 5,
            "10D": 10,
            "20D": 20,
        }.get(horizon_key, 1)

    @staticmethod
    def _dominant_timeframes(horizon_days: int) -> tuple[str, str]:
        if horizon_days <= 1:
            return "h4", "d1"
        if horizon_days <= 5:
            return "d1", "w1"
        return "w1", "d1"

    @staticmethod
    def _fetch_mtf_signals(symbol_id: str) -> dict[str, dict[str, float]]:
        signals: dict[str, dict[str, float]] = {}
        timeframes = ["h4", "d1", "w1"]
        for tf in timeframes:
            try:
                resp = (
                    db.client.table("indicator_values")
                    .select(
                        "timeframe,supertrend_trend,signal_confidence,supertrend_signal_strength"
                    )
                    .eq("symbol_id", symbol_id)
                    .eq("timeframe", tf)
                    .order("ts", desc=True)
                    .limit(1)
                    .execute()
                )
                rows = resp.data or []
                if not rows:
                    continue
                row = rows[0]
                strength = row.get("signal_confidence")
                if strength is None:
                    strength = row.get("supertrend_signal_strength")
                if strength is None:
                    strength = 5
                signals[tf] = {
                    "supertrend_trend": row.get("supertrend_trend"),
                    "signal_confidence": float(strength),
                }
            except Exception:
                continue
        return signals

    def _save_model_forecast(
        self,
        symbol_id: str,
        horizon: str,
        ml_pred: Dict[str, Any],
        model_type: str,
        df: pd.DataFrame,
        supertrend_data: Optional[Dict] = None,
        quality_score: Optional[float] = None,
        quality_issues: Optional[list] = None,
    ) -> None:
        """
        Save a model-specific forecast to the database (used when running --model-type=all).

        Args:
            symbol_id: Symbol UUID
            horizon: Forecast horizon
            ml_pred: Model prediction dict
            model_type: Type of model ('xgboost', 'tabpfn', etc.)
            df: OHLC DataFrame
            supertrend_data: Optional SuperTrend data
            quality_score: Optional quality score
            quality_issues: Optional quality issues
        """
        try:
            current_ts = df["ts"].iloc[-1]
            horizon_days = self._horizon_to_days(horizon)
            target_ts = current_ts + timedelta(days=horizon_days)
            current_price = float(df["close"].iloc[-1])

            # Build minimal forecast points
            forecast_return = ml_pred.get("forecast_return", 0.0)
            target_price = (
                current_price * (1 + forecast_return) if forecast_return else current_price
            )

            points = [
                {
                    "ts": current_ts.isoformat(),
                    "value": current_price,
                    "price": current_price,
                    "type": "current",
                },
                {
                    "ts": target_ts.isoformat(),
                    "value": target_price,
                    "price": target_price,
                    "type": "target",
                },
            ]

            # Build synthesis data from model prediction
            synthesis_data = {
                "model_type": model_type,
                "confidence": ml_pred.get("confidence", 0.5),
                "forecast_return": forecast_return,
            }
            if "intervals" in ml_pred:
                synthesis_data["intervals"] = ml_pred["intervals"]
            if "inference_time_sec" in ml_pred:
                synthesis_data["inference_time_sec"] = ml_pred["inference_time_sec"]

            db.upsert_forecast(
                symbol_id=symbol_id,
                horizon=horizon,
                overall_label=ml_pred.get("label", "neutral"),
                confidence=ml_pred.get("confidence", 0.5),
                points=points,
                forecast_return=forecast_return,
                supertrend_data=supertrend_data,
                quality_score=quality_score,
                quality_issues=quality_issues,
                synthesis_data=synthesis_data,
                timeframe="d1",
                model_type=model_type,
            )

            logger.info(
                f"Saved {model_type} forecast for {symbol_id} {horizon}: "
                f"{ml_pred.get('label', 'unknown').upper()} ({ml_pred.get('confidence', 0):.0%})"
            )

        except Exception as e:
            logger.error(f"Failed to save {model_type} forecast: {e}")

    def process_universe(
        self,
        symbols: Optional[list] = None,
        force_refresh: bool = False,
    ) -> Dict:
        """
        Process entire symbol universe.

        Args:
            symbols: Optional list of symbols (if None, uses settings)
            force_refresh: Skip cache

        Returns:
            Aggregated results
        """
        # Get symbol universe if not provided
        if symbols is None:
            symbols = list(settings.symbols_to_process)

        logger.info(f"Processing {len(symbols)} symbols...")

        results = []
        for i, symbol in enumerate(symbols):
            if (i + 1) % 10 == 0:
                logger.info(f"Progress: {i + 1}/{len(symbols)}")
            result = self.process_symbol(symbol, force_refresh=force_refresh)
            results.append(result)

        # Aggregate results
        aggregated = {
            "total_symbols": len(symbols),
            "successful": sum(1 for r in results if r["success"]),
            "failed": sum(1 for r in results if not r["success"]),
            "total_processing_time": sum(r["processing_time"] for r in results),
            "avg_processing_time": (
                np.mean([r["processing_time"] for r in results]) if results else 0
            ),
            "feature_cache_hit_rate": (
                self.metrics["feature_cache_hits"]
                / (self.metrics["feature_cache_hits"] + self.metrics["feature_cache_misses"])
                if (self.metrics["feature_cache_hits"] + self.metrics["feature_cache_misses"]) > 0
                else 0
            ),
        }

        # Build forecast outputs list for visibility
        forecasts_out = []
        for r in results:
            sym = r.get("symbol", "")
            for hor, fc in r.get("forecasts", {}).items():
                pts = fc.get("points", [])
                current_pt = next((p for p in pts if p.get("type") == "current"), {})
                target_pt = next((p for p in pts if p.get("type") == "target"), {})
                forecasts_out.append(
                    {
                        "symbol": sym,
                        "horizon": hor,
                        "label": fc.get("label", "").upper(),
                        "confidence": round(float(fc.get("confidence", 0)) * 100, 1),
                        "current_price": (
                            round(float(current_pt.get("price", 0)), 2) if current_pt else None
                        ),
                        "target_price": (
                            round(float(target_pt.get("price", 0)), 2) if target_pt else None
                        ),
                        "forecast_return_pct": (
                            round(float(fc.get("forecast_return", 0) or 0) * 100, 2)
                            if fc.get("forecast_return") is not None
                            else None
                        ),
                        "weight_source": fc.get("weight_source", ""),
                    }
                )
        self.metrics["forecasts"] = forecasts_out

        logger.info(f"\n{'='*60}")
        logger.info(f"Processing Complete:")
        logger.info(f"  Successful: {aggregated['successful']}/{aggregated['total_symbols']}")
        logger.info(f"  Failed: {aggregated['failed']}")
        logger.info(f"  Total time: {aggregated['total_processing_time']:.1f}s")
        logger.info(f"  Avg per symbol: {aggregated['avg_processing_time']:.2f}s")
        logger.info(f"  Feature cache hit rate: {aggregated['feature_cache_hit_rate']*100:.1f}%")
        logger.info(f"  Weight sources: {self.metrics['weight_sources']}")
        logger.info(f"{'='*60}\n")

        self.metrics["aggregated"] = aggregated
        self.save_metrics()

        return aggregated

    def save_metrics(self):
        """Save processing metrics to file."""
        self.metrics["end_time"] = datetime.now().isoformat()

        # Ensure metrics directory exists
        metrics_dir = Path(self.metrics_file).parent
        metrics_dir.mkdir(parents=True, exist_ok=True)

        with open(self.metrics_file, "w") as f:
            json.dump(self.metrics, f, indent=2, default=str)
        logger.info(f"Metrics saved to {self.metrics_file}")


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(description="Unified ML Forecast Job")
    parser.add_argument("--symbol", help="Process single symbol (for testing)")
    parser.add_argument("--symbols", help="Comma-separated list of symbols to process")
    parser.add_argument("--force-refresh", action="store_true", help="Rebuild features")
    parser.add_argument(
        "--metrics-file",
        help="Output metrics file",
        default="metrics/unified/unified_forecast_metrics.json",
    )
    parser.add_argument("--redis-host", default="localhost", help="Redis host")
    parser.add_argument("--redis-port", type=int, default=6379, help="Redis port")
    parser.add_argument(
        "--model-type",
        choices=["xgboost", "tabpfn", "all"],
        default="xgboost",
        help="Model type to use: xgboost (default), tabpfn, or all (run both for comparison)",
    )
    parser.add_argument(
        "--horizons", help="Comma-separated horizons (e.g. 1D,5D,10D,20D). Default: from settings."
    )
    parser.add_argument(
        "--skip-sentiment-backfill",
        action="store_true",
        help="Skip automatic sentiment backfill before forecasting",
    )

    args = parser.parse_args()

    # Resolve symbol list for pre-run backfill
    if args.symbol:
        symbols_for_backfill = [args.symbol.strip().upper()]
    elif args.symbols:
        symbols_for_backfill = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    else:
        try:
            from src.scripts.universe_utils import resolve_symbol_list

            symbols_for_backfill = resolve_symbol_list()
        except Exception:
            symbols_for_backfill = []

    # Pre-run: sentiment backfill (only when sentiment features are explicitly enabled)
    if (
        getattr(settings, "enable_sentiment_features", False)
        and not getattr(args, "skip_sentiment_backfill", False)
        and symbols_for_backfill
    ):
        try:
            from backfill_sentiment import run_sentiment_backfill

            logger.info("Running sentiment backfill (7 days) before forecasts...")
            written, err = run_sentiment_backfill(
                symbols=symbols_for_backfill,
                days=7,
                delay=0.5,
                quiet=True,
            )
            if err:
                logger.warning("Sentiment backfill skipped: %s", err)
            else:
                logger.info("Sentiment backfill done: %d rows written", written)
        except Exception as e:
            logger.warning("Sentiment backfill skipped: %s", e)

    # Initialize Redis cache if available
    redis_cache = None
    try:
        import redis

        redis_cache = redis.Redis(
            host=args.redis_host,
            port=args.redis_port,
            decode_responses=True,
            socket_connect_timeout=2,
        )
        redis_cache.ping()
        logger.info(f"✓ Connected to Redis at {args.redis_host}:{args.redis_port}")
    except Exception as e:
        logger.warning(f"Could not connect to Redis: {e}")
        logger.info("Continuing without Redis cache...")

    # Create processor
    processor = UnifiedForecastProcessor(
        redis_cache=redis_cache,
        metrics_file=args.metrics_file,
        model_type=args.model_type,
    )

    logger.info("=" * 80)
    logger.info("Starting Unified ML Forecasting Job")
    logger.info("=" * 80)

    # Parse horizons if provided
    horizons = None
    if getattr(args, "horizons", None):
        horizons = [h.strip().upper() for h in args.horizons.split(",") if h.strip()]

    # Process
    if args.symbol:
        logger.info(f"Processing single symbol: {args.symbol}")
        result = processor.process_symbol(
            args.symbol,
            horizons=horizons,
            force_refresh=args.force_refresh,
        )
        logger.info(f"\nResult: {json.dumps(result, indent=2, default=str)}")
    elif args.symbols:
        symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
        logger.info(f"Processing symbol list: {', '.join(symbols)}")
        results = processor.process_universe(
            symbols=symbols,
            force_refresh=args.force_refresh,
        )
        logger.info(f"\nAggregated: {json.dumps(results, indent=2, default=str)}")
    else:
        logger.info("Processing full universe")
        results = processor.process_universe(force_refresh=args.force_refresh)
        logger.info(f"\nAggregated: {json.dumps(results, indent=2, default=str)}")

    # Close database connections
    db.close()


if __name__ == "__main__":
    main()
