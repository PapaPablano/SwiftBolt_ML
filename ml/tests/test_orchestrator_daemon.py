"""Unit tests for OrchestratorDaemon scheduler, market-hours gating, retries, and alerting."""

from datetime import datetime, timezone
from typing import List

from src.orchestrator_daemon import (
    OrchestratorDaemon,
    ScheduledJob,
    is_us_equity_market_hours,
)


def test_us_equity_market_hours_detection():
    # Monday 15:00 UTC (10:00 AM ET) -> open
    assert is_us_equity_market_hours(datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)) is True
    # Saturday 15:00 UTC -> closed
    assert is_us_equity_market_hours(datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)) is False
    # Monday 05:00 UTC -> closed
    assert is_us_equity_market_hours(datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)) is False


def test_orchestrator_runs_due_jobs_and_respects_interval():
    now_mono = [100.0]
    calls: List[str] = []

    job = ScheduledJob(
        name="refresh",
        interval_seconds=60.0,
        fn=lambda: calls.append("ran"),
        market_hours_only=True,
    )
    daemon = OrchestratorDaemon(
        jobs=[job],
        clock=lambda: now_mono[0],
        now_utc=lambda: datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc),
        sleep_fn=lambda _: None,
        alert_fn=lambda _: True,
    )

    assert daemon.tick()["refresh"] == "ok"
    assert len(calls) == 1

    # 30s later -> not due yet
    now_mono[0] += 30.0
    assert daemon.tick()["refresh"] == "not_due"
    assert len(calls) == 1

    # 65s after first run -> runs again
    now_mono[0] += 35.0
    assert daemon.tick()["refresh"] == "ok"
    assert len(calls) == 2


def test_orchestrator_retries_and_alerts_on_exhaustion():
    alerts: List[str] = []
    attempts = [0]

    def always_fail() -> None:
        attempts[0] += 1
        raise RuntimeError("boom")

    job = ScheduledJob(
        name="ingest",
        interval_seconds=60.0,
        fn=always_fail,
        market_hours_only=False,
        max_retries=2,
        retry_backoff_seconds=1.0,
    )
    daemon = OrchestratorDaemon(
        jobs=[job],
        clock=lambda: 100.0,
        now_utc=lambda: datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc),
        sleep_fn=lambda _: None,
        alert_fn=lambda msg: (alerts.append(msg) or True),
    )

    out = daemon.tick()
    assert out["ingest"].startswith("failed:")
    assert attempts[0] == 3  # 1 initial + 2 retries
    assert job.consecutive_failures == 1
    assert len(alerts) == 1
