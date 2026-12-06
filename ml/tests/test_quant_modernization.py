"""Unit tests for Triple-Barrier Labeling, PurgedKFold CV, and SplitConformalCalibrator."""

import random

import pytest

from src.calibrators.conformal_calibrator import SplitConformalCalibrator
from src.evaluation.purged_cv import PurgedKFold, triple_barrier_labels


def test_triple_barrier_hits_take_profit_stop_loss_and_expiry():
    # Bar 0 (100) -> Bar 1 (105) hits +4% TP immediately -> +1
    # Bar 1 (105) -> Bar 2 (102) hits -2% SL immediately -> -1
    # Bar 2 (102) -> Bar 3 (102.5) -> Bar 4 (102.2) expires at max_holding_bars=2 -> 0
    prices = [100.0, 105.0, 102.0, 102.5, 102.2]
    outcomes = triple_barrier_labels(
        prices,
        take_profit_pct=0.04,
        stop_loss_pct=0.02,
        max_holding_bars=2,
    )
    assert outcomes[0].label == 1
    assert outcomes[0].exit_idx == 1
    assert outcomes[1].label == -1
    assert outcomes[1].exit_idx == 2
    assert outcomes[2].label == 0
    assert outcomes[2].exit_idx == 4


def test_purged_kfold_enforces_purge_and_embargo_gaps():
    cv = PurgedKFold(n_splits=5, purge_bars=3, embargo_bars=4)
    folds = list(cv.split(100))
    assert len(folds) == 5

    for train_idx, test_idx in folds:
        test_set = set(test_idx)
        train_set = set(train_idx)
        assert train_set.isdisjoint(test_set)

        t_min, t_max = min(test_idx), max(test_idx)
        # No training sample within purge_bars before test fold
        for idx in train_idx:
            if idx < t_min:
                assert t_min - idx > 3
            if idx > t_max:
                assert idx - t_max > 4


def test_split_conformal_calibrator_achieves_target_coverage():
    rng = random.Random(42)
    cal_pred = [100.0 for _ in range(200)]
    cal_true = [100.0 + rng.gauss(0.0, 2.0) for _ in range(200)]

    calibrator = SplitConformalCalibrator(alpha=0.10)  # 90% target coverage
    q_hat = calibrator.calibrate(cal_true, cal_pred)
    assert q_hat > 0

    test_pred = [100.0 for _ in range(500)]
    test_true = [100.0 + rng.gauss(0.0, 2.0) for _ in range(500)]
    coverage, hits = calibrator.empirical_coverage(test_true, test_pred)
    assert coverage >= 0.85
    assert hits > 425

    with pytest.raises(RuntimeError):
        SplitConformalCalibrator(alpha=0.10).predict_interval(100.0)
