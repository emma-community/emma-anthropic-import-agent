"""Daily schedule of the `serve` command."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta

logger = logging.getLogger(__name__)


def next_run_after(moment: datetime, run_time: time) -> datetime:
    """The first occurrence of `run_time` (UTC) strictly after `moment`."""
    moment = moment.astimezone(UTC)
    candidate = moment.replace(hour=run_time.hour, minute=run_time.minute, second=0, microsecond=0)
    return candidate if candidate > moment else candidate + timedelta(days=1)


def serve(
    *,
    run_time: time,
    run: Callable[[], object],
    check: Callable[[], None],
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    max_runs: int | None = None,
) -> None:
    """Run at start and then once a day at `run_time`.

    `check` raises when the agent must stop (it is called before every run); a failed run does not stop the loop.
    """
    runs = 0
    while True:
        check()
        try:
            run()
        except Exception:  # a failed run is retried at the next daily run
            logger.exception("run aborted")
        runs += 1
        if max_runs is not None and runs >= max_runs:
            return
        sleep((next_run_after(now(), run_time) - now()).total_seconds())
