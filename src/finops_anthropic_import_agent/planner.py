"""Which periods a run fetches, computed from the names of the agent's files in console/raw/."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

BACKFILL = "BACKFILL"
REIMPORT = "REIMPORT"
REIMPORT_DAYS = 30

_FILE_NAME = re.compile(
    r"^console/raw/\d{4}-\d{2}/(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})_(\d{8})T\d{6}Z\.json(?:\.gz)?$"
)


@dataclass(frozen=True)
class Period:
    start: date
    end: date
    kind: str
    backfill_complete: bool = False


def parse_file_name(path: str) -> tuple[date, date] | None:
    """The first and last day in the name of one of the agent's console files, or None."""
    match = _FILE_NAME.match(path)
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1)), date.fromisoformat(match.group(2))
    except ValueError:
        return None


def _reached_its_yesterday(path: str) -> bool:
    """True when the file ends on the day before its fetch day, i.e. its run had fetched everything up to then."""
    match = _FILE_NAME.match(path)
    span = parse_file_name(path)
    if not match or not span:
        return False
    try:
        fetch_day = date(int(match.group(3)[:4]), int(match.group(3)[4:6]), int(match.group(3)[6:]))
    except ValueError:
        return False
    return span[1] == fetch_day - timedelta(days=1)


def _daterange(start: date, end: date) -> Iterable[date]:
    for offset in range((end - start).days + 1):
        yield start + timedelta(days=offset)


def _backfill_months(days: Iterable[date]) -> list[Period]:
    """One BACKFILL period per calendar month with missing days, oldest first; the last completes the backfill."""
    by_month: dict[tuple[int, int], list[date]] = {}
    for day in sorted(days):
        by_month.setdefault((day.year, day.month), []).append(day)
    periods = [Period(group[0], group[-1], BACKFILL) for group in by_month.values()]
    if periods:
        periods[-1] = Period(periods[-1].start, periods[-1].end, BACKFILL, True)
    return periods


def plan_refetch(refetch_from: date, today: date) -> list[Period]:
    """Every month from `refetch_from` to yesterday as BACKFILL, whatever the bucket holds."""
    yesterday = today - timedelta(days=1)
    return _backfill_months(_daterange(refetch_from, yesterday))


def plan_run(files: Iterable[str], backfill_start: date, today: date) -> list[Period]:
    """Periods of a daily run: missing months as BACKFILL, then the re-import window.

    Until one file has reached yesterday as of its own fetch day, the initial backfill is unfinished: every missing
    day up to yesterday is written as BACKFILL, so its last file carries the backfill-complete flag (FR-5.6, FR-8.2).
    """
    names = list(files)
    yesterday = today - timedelta(days=1)
    window_start = yesterday - timedelta(days=REIMPORT_DAYS - 1)
    covered: set[date] = set()
    for name in names:
        span = parse_file_name(name)
        if span:
            covered.update(_daterange(*span))
    missing = [day for day in _daterange(backfill_start, yesterday) if day not in covered]
    if not any(_reached_its_yesterday(name) for name in names) and missing:
        return _backfill_months(missing)
    if backfill_start > yesterday:
        return []
    before_window = [day for day in missing if day < window_start]
    return [*_backfill_months(before_window), Period(window_start, yesterday, REIMPORT)]
