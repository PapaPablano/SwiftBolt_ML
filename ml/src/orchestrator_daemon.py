"""Durable local/Docker job orchestrator daemon.

Replaces fragile GitHub Actions `schedule:` crons (which auto-pause after 60 days
of repository inactivity and exhibit 5-30 minute trigger jitter) with a lightweight,
retry-aware, market-hours-aware scheduler that runs inside Docker or systemd.
"""

import json
import logging
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class ScheduledJob:
    """Definition of a recurring pipeline job."""

    name: str
    interval_seconds: float
    fn: Callable[[], None]
    market_hours_only: bool = False
    max_retries: int = 2
    retry_backoff_seconds: float = 5.0
    last_run_monotonic: float = field(default=0.0)
    consecutive_failures: int = field(default=0)


def send_webhook_alert(message: str, webhook_url: Optional[str] = None) -> bool:
    """Send a Discord/Slack-compatible webhook alert (best-effort, non-blocking)."""
    url = webhook_url or os.getenv("ALERT_WEBHOOK_URL", "").strip()
    if not url:
        return False
    payload = json.dumps({"content": message, "text": message}).encode("utf-8")
    req = urllib.request.Request(
        url=url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning("[Orchestrator] Failed sending webhook alert: %s", exc)
        return False


def is_us_equity_market_hours(now_utc: Optional[datetime] = None) -> bool:
    """Approximate US equity regular session (Mon-Fri 13:30-21:00 UTC)."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.weekday() >= 5:
        return False
    minutes = dt.hour * 60 + dt.minute
    return (13 * 60 + 30) <= minutes <= (21 * 60)


class OrchestratorDaemon:
    """Runs registered jobs on schedule with retries and failure alerting."""

    def __init__(
        self,
        jobs: List[ScheduledJob],
        clock: Optional[Callable[[], float]] = None,
        now_utc: Optional[Callable[[], datetime]] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        alert_fn: Optional[Callable[[str], bool]] = None,
    ):
        self.jobs = jobs
        self._clock = clock or time.monotonic
        self._now_utc = now_utc or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep_fn or time.sleep
        self._alert = alert_fn or send_webhook_alert

    def tick(self) -> Dict[str, str]:
        """Evaluate all jobs once and run any that are due."""
        now_mono = self._clock()
        in_market = is_us_equity_market_hours(self._now_utc())
        outcomes: Dict[str, str] = {}

        for job in self.jobs:
            if job.market_hours_only and not in_market:
                outcomes[job.name] = "skipped_market_closed"
                continue
            if (
                job.last_run_monotonic > 0
                and (now_mono - job.last_run_monotonic) < job.interval_seconds
            ):
                outcomes[job.name] = "not_due"
                continue

            success = False
            last_err: Optional[Exception] = None
            for attempt in range(1, job.max_retries + 2):
                try:
                    job.fn()
                    success = True
                    break
                except Exception as exc:
                    last_err = exc
                    logger.warning(
                        "[Orchestrator] Job '%s' attempt %d failed: %s",
                        job.name,
                        attempt,
                        exc,
                    )
                    if attempt <= job.max_retries:
                        self._sleep(job.retry_backoff_seconds * attempt)

            job.last_run_monotonic = self._clock()
            if success:
                job.consecutive_failures = 0
                outcomes[job.name] = "ok"
            else:
                job.consecutive_failures += 1
                outcomes[job.name] = f"failed: {last_err}"
                self._alert(
                    f"[SwiftBolt Orchestrator] Job '{job.name}' failed "
                    f"({job.consecutive_failures} consecutive): {last_err}"
                )

        return outcomes


def _trigger_edge_function(slug: str) -> None:
    """Invoke a gateway-key-protected Supabase Edge Function."""
    base_url = os.getenv("SUPABASE_URL", "").rstrip("/")
    gateway_key = os.getenv("SB_GATEWAY_KEY", "")
    if not base_url or not gateway_key:
        raise RuntimeError("SUPABASE_URL and SB_GATEWAY_KEY must be set")
    url = f"{base_url}/functions/v1/{slug}"
    req = urllib.request.Request(
        url=url,
        data=b"{}",
        headers={
            "Content-Type": "application/json",
            "X-SB-Gateway-Key": gateway_key,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30.0) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Edge function {slug} returned HTTP {resp.status}")


def build_default_daemon() -> OrchestratorDaemon:
    """Build default production orchestrator for live ingestion and intraday refresh."""
    jobs = [
        ScheduledJob(
            name="ingest-live",
            interval_seconds=60.0,
            fn=lambda: _trigger_edge_function("ingest-live"),
            market_hours_only=True,
            max_retries=1,
            retry_backoff_seconds=3.0,
        ),
        ScheduledJob(
            name="intraday-live-refresh",
            interval_seconds=900.0,
            fn=lambda: _trigger_edge_function("intraday-live-refresh"),
            market_hours_only=True,
            max_retries=2,
            retry_backoff_seconds=5.0,
        ),
    ]
    return OrchestratorDaemon(jobs=jobs)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    daemon = build_default_daemon()
    logger.info("Starting SwiftBolt OrchestratorDaemon (%d jobs)", len(daemon.jobs))
    while True:
        outcomes = daemon.tick()
        logger.debug("Orchestrator tick: %s", outcomes)
        time.sleep(15.0)


if __name__ == "__main__":
    main()
