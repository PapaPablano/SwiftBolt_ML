"""Unit tests for intraday/evaluation audit fixes and Phase 3 live wiring."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

from src.evaluation_job_daily import DailyForecastEvaluator
from src.evaluation_job_intraday import IntradayForecastEvaluator
from src.features.cross_sectional_features import CROSS_SECTIONAL_FEATURE_COLS
from src.intraday_daily_feedback import IntradayDailyFeedback, _to_utc
from src.models.baseline_forecaster import BaselineForecaster


def _make_ohlc(n: int = 160, seed: int = 7, base: float = 100.0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-02", periods=n, tz="UTC")
    rets = rng.normal(0.0005, 0.015, size=n)
    close = base * np.exp(np.cumsum(rets))
    open_ = close * (1.0 + rng.normal(0.0, 0.003, size=n))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.0, 0.004, size=n)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.0, 0.004, size=n)))
    volume = rng.integers(1_000_000, 5_000_000, size=n)
    return pd.DataFrame(
        {
            "ts": dates,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        }
    )


class TestPhase3LiveCrossSectionalWiring:
    def test_baseline_forecaster_includes_cross_sectional_features(self) -> None:
        stock_df = _make_ohlc(n=160, seed=1, base=150.0)
        spy_df = _make_ohlc(n=160, seed=2, base=500.0)
        qqq_df = _make_ohlc(n=160, seed=3, base=450.0)

        forecaster = BaselineForecaster()
        X_train, y_train = forecaster.prepare_training_data(
            stock_df,
            horizon_days=5,
            spy_df=spy_df,
            qqq_df=qqq_df,
        )
        X_latest = forecaster.prepare_latest_features(
            stock_df,
            spy_df=spy_df,
            qqq_df=qqq_df,
        )

        assert len(X_train) > 50
        assert len(y_train) == len(X_train)
        for col in CROSS_SECTIONAL_FEATURE_COLS:
            assert col in X_train.columns, f"Missing {col} in X_train"
            assert col in X_latest.columns, f"Missing {col} in X_latest"

        # X_latest corresponds to the most recent bar (strictly after X_train's last bar)
        assert X_latest["ts"].iloc[0] == stock_df["ts"].iloc[-1]
        assert X_latest["ts"].iloc[0] > X_train["ts"].iloc[-1]

    def test_cross_sectional_features_are_causal_on_truncation(self) -> None:
        stock_df = _make_ohlc(n=140, seed=10, base=200.0)
        spy_df = _make_ohlc(n=140, seed=11, base=510.0)
        qqq_df = _make_ohlc(n=140, seed=12, base=460.0)

        forecaster = BaselineForecaster()
        X_full, _ = forecaster.prepare_training_data(
            stock_df,
            horizon_days=1,
            spy_df=spy_df,
            qqq_df=qqq_df,
        )
        X_trunc, _ = forecaster.prepare_training_data(
            stock_df.iloc[:-10].copy(),
            horizon_days=1,
            spy_df=spy_df.iloc[:-10].copy(),
            qqq_df=qqq_df.iloc[:-10].copy(),
        )

        # Overlapping rows must match exactly (zero lookahead from future bars)
        n_overlap = len(X_trunc)
        for col in CROSS_SECTIONAL_FEATURE_COLS:
            np.testing.assert_allclose(
                X_full[col].iloc[:n_overlap].to_numpy(dtype=float),
                X_trunc[col].to_numpy(dtype=float),
                rtol=1e-9,
                atol=1e-9,
            )


class TestDailyEvaluatorFixes:
    def test_horizon_scaled_return_classification(self) -> None:
        evaluator = DailyForecastEvaluator()
        # +0.8% is bullish for 1D (±0.5%), neutral for 5D (±1.2%) and 20D (±2.5%)
        assert evaluator.classify_return(0.008, horizon="1D") == "bullish"
        assert evaluator.classify_return(0.008, horizon="5D") == "neutral"
        assert evaluator.classify_return(0.008, horizon="20D") == "neutral"
        # -1.5% is bearish for 5D (±1.2%), neutral for 10D (±1.8%)
        assert evaluator.classify_return(-0.015, horizon="5D") == "bearish"
        assert evaluator.classify_return(-0.015, horizon="10D") == "neutral"
        # Backwards-compatible default (±2%) when horizon is omitted
        assert evaluator.classify_return(0.025) == "bullish"
        assert evaluator.classify_return(0.015) == "neutral"


class TestIntradayEvaluatorFixes:
    def test_15m_uses_4_bars_and_valid_forecast_evaluations_columns(self) -> None:
        evaluator = IntradayForecastEvaluator()
        mock_db = MagicMock()
        mock_db.client.table.return_value.select.return_value.eq.return_value.single.return_value.execute.return_value.data = {
            "ticker": "AAPL"
        }
        eval_ts = datetime(2026, 4, 23, 15, 0, tzinfo=timezone.utc)
        mock_db.get_nth_future_close_after.return_value = (eval_ts, 212.0)
        mock_db.get_last_close_at_or_before.return_value = (
            datetime(2026, 4, 23, 14, 0, tzinfo=timezone.utc),
            210.0,
        )

        forecast = {
            "id": "00000000-0000-0000-0000-000000000001",
            "symbol_id": "00000000-0000-0000-0000-000000000002",
            "horizon": "15m",
            "created_at": "2026-04-23T14:00:00Z",
            "overall_label": "bullish",
            "confidence": 0.68,
            "target_price": 211.5,
            "supertrend_component": 0.4,
            "sr_component": 0.3,
            "ensemble_component": 0.3,
        }

        with patch("src.evaluation_job_intraday.db", mock_db):
            result = evaluator.evaluate_forecast(forecast)

        assert result is not None
        # 15m horizon forecasts 4 bars ahead (1 hour)
        mock_db.get_nth_future_close_after.assert_called_once()
        _, kwargs = mock_db.get_nth_future_close_after.call_args
        assert kwargs["n"] == 4
        assert kwargs["timeframe"] == "m15"

        # Valid forecast_evaluations columns only (no synth_sr_component / synth_ensemble_component)
        assert "synth_polynomial_component" in result
        assert "synth_ml_component" in result
        assert "synth_sr_component" not in result
        assert "synth_ensemble_component" not in result
        assert result["synth_polynomial_component"] == 0.3
        assert result["synth_ml_component"] == 0.3
        assert result["direction_correct"] is True


class TestIntradayDailyFeedbackUtc:
    def test_utc_aware_calibration_age_does_not_raise(self) -> None:
        two_hours_ago = datetime.now(timezone.utc) - timedelta(hours=2)
        feedback = IntradayDailyFeedback(calibration_staleness_hours=24)

        mock_db = MagicMock()
        mock_db.get_symbol_id.return_value = "00000000-0000-0000-0000-000000000010"
        mock_db.get_calibrated_weights.return_value = {
            "supertrend_component": 0.35,
            "sr_component": 0.30,
            "ensemble_component": 0.35,
        }
        mock_db.client.table.return_value.select.return_value.eq.return_value.eq.return_value.single.return_value.execute.return_value.data = {
            "last_updated": two_hours_ago.isoformat(),
            "calibration_source": "intraday",
            "intraday_accuracy": 0.62,
            "intraday_sample_count": 75,
        }
        mock_db.client.table.return_value.select.return_value.eq.return_value.execute.return_value.count = (
            80
        )
        mock_db.client.table.return_value.select.return_value.eq.return_value.gte.return_value.execute.return_value.count = (
            5
        )

        with patch("src.intraday_daily_feedback.db", mock_db):
            status = feedback.get_feedback_status("AAPL")

        assert status is not None
        assert status.calibration_age_hours is not None
        assert 1.5 <= status.calibration_age_hours <= 2.5
        assert status.calibration_stale is False
        assert status.weight_source == "intraday_calibrated (fresh)"
        assert _to_utc(datetime(2026, 4, 23, 12, 0)).tzinfo == timezone.utc
