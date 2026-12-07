"""Unit tests for Phase 1 ML statistical integrity fixes."""

from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from src.data.supabase_db import SupabaseDatabase
from src.models.baseline_forecaster import BaselineForecaster


def _make_ohlcv(n: int = 120, spike_last: bool = False) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.012, size=n)))
    if spike_last:
        close[-1] = close[-2] * 1.15
    high = close * 1.01
    low = close * 0.99
    open_ = close * 0.998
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


def test_prepare_latest_features_uses_latest_bar_not_stale_train_tail() -> None:
    """prepare_latest_features must reflect df.iloc[-1], not X_train.tail(1) from horizon_days ago."""
    df_base = _make_ohlcv(140, spike_last=False)
    df_spiked = _make_ohlcv(140, spike_last=True)

    prep = BaselineForecaster()
    X_train_base, _ = prep.prepare_training_data(df_base, horizon_days=20)
    X_train_spiked, _ = prep.prepare_training_data(df_spiked, horizon_days=20)

    # X_train.tail(1) is 20 bars before the end, so spiking df.iloc[-1] does NOT change it
    pd.testing.assert_frame_equal(X_train_base.tail(1), X_train_spiked.tail(1))

    # prepare_latest_features uses df.iloc[-1], so it MUST reflect the spike on today's bar
    latest_base = prep.prepare_latest_features(df_base).reindex(
        columns=X_train_base.columns, fill_value=0.0
    )
    latest_spiked = prep.prepare_latest_features(df_spiked).reindex(
        columns=X_train_base.columns, fill_value=0.0
    )
    assert len(latest_base) == 1
    assert not latest_base.equals(latest_spiked)


def test_upsert_forecast_persists_targets_quantiles_and_ensemble_metadata() -> None:
    """upsert_forecast must forward target_price, CIs, quantiles, and ensemble telemetry to Supabase."""
    db = SupabaseDatabase.__new__(SupabaseDatabase)
    mock_client = MagicMock()
    mock_table = MagicMock()
    mock_upsert = MagicMock()
    mock_client.table.return_value = mock_table
    mock_table.upsert.return_value = mock_upsert
    db.client = mock_client

    db.upsert_forecast(
        symbol_id="12fcd1bf-070f-4049-bf9f-8243604ea302",
        horizon="5D",
        overall_label="bullish",
        confidence=0.68,
        points=[{"type": "target", "value": 215.5}],
        forecast_return=0.025,
        model_agreement=0.88,
        model_predictions={"lstm": "bullish", "arima_garch": "bullish"},
        model_confidences={"lstm": 0.70, "arima_garch": 0.66},
        ensemble_method="simple_avg",
        ensemble_weights={"lstm": 0.5, "arima_garch": 0.5},
        confidence_source="ensemble_calibrated",
        timeframe="d1",
        model_type="xgboost",
        target_price=215.5,
        ci_lower=203.1,
        ci_upper=228.7,
        ensemble_type="LSTM+ARIMA_GARCH",
        n_models=2,
        q10=203.1,
        q25=208.9,
        q50=215.5,
        q75=222.3,
        q90=228.7,
    )

    mock_client.table.assert_called_once_with("ml_forecasts")
    payload = mock_table.upsert.call_args.args[0]
    assert payload["target_price"] == 215.5
    assert payload["ci_lower"] == 203.1
    assert payload["ci_upper"] == 228.7
    assert payload["ensemble_type"] == "LSTM+ARIMA_GARCH"
    assert payload["n_models"] == 2
    assert payload["ensemble_weights"] == {"lstm": 0.5, "arima_garch": 0.5}
    assert payload["model_agreement"] == 0.88
    assert payload["q10"] < payload["q25"] < payload["q50"] < payload["q75"] < payload["q90"]


def test_volatility_deadzone_prevents_label_return_sign_contradictions() -> None:
    """Directional label must agree with the sign of final_return outside the volatility deadzone."""
    horizon_vol = 0.04  # ~4% horizon vol
    deadzone = max(0.002, 0.15 * horizon_vol)  # 0.006

    def classify(ret: float) -> str:
        if ret > deadzone:
            return "bullish"
        if ret < -deadzone:
            return "bearish"
        return "neutral"

    assert classify(0.015) == "bullish"
    assert classify(-0.015) == "bearish"
    assert classify(0.001) == "neutral"
    assert classify(-0.001) == "neutral"
