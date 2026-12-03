from datetime import date, timedelta

from finops_anthropic_import_agent.planner import BACKFILL, REIMPORT, Period, parse_file_name, plan_refetch, plan_run

TODAY = date(2026, 11, 24)


def name(start: str, end: str, fetched: str | None = None) -> str:
    """A console file name; by default fetched the day after its end, i.e. it reached yesterday when written."""
    day = date.fromisoformat(fetched) if fetched else date.fromisoformat(end) + timedelta(days=1)
    return f"console/raw/{start[:7]}/{start}_{end}_{day:%Y%m%d}T020304Z.json"


def spans(periods: list[Period]) -> list[tuple[str, str, str, bool]]:
    return [(p.start.isoformat(), p.end.isoformat(), p.kind, p.backfill_complete) for p in periods]


def test_req_2032_06_empty_bucket_backfills_by_month() -> None:
    periods = plan_run([], date(2026, 9, 15), TODAY)
    assert spans(periods) == [
        ("2026-09-15", "2026-09-30", BACKFILL, False),
        ("2026-10-01", "2026-10-31", BACKFILL, False),
        ("2026-11-01", "2026-11-23", BACKFILL, True),
    ]


def test_req_2032_06_resume_after_restart() -> None:
    # A backfill started on 2026-11-21 wrote September and October, then failed on November.
    covered_to_october = [
        name("2026-09-15", "2026-09-30", fetched="2026-11-21"),
        name("2026-10-01", "2026-10-31", fetched="2026-11-21"),
    ]
    assert spans(plan_run(covered_to_october, date(2026, 9, 15), TODAY)) == [
        ("2026-11-01", "2026-11-23", BACKFILL, True)
    ]
    only_september = [name("2026-09-15", "2026-09-30", fetched="2026-11-21")]
    assert spans(plan_run(only_september, date(2026, 9, 15), TODAY)) == [
        ("2026-10-01", "2026-10-31", BACKFILL, False),
        ("2026-11-01", "2026-11-23", BACKFILL, True),
    ]


def test_req_2032_06_last_month_inside_window_stays_backfill() -> None:
    # The only month left lies entirely inside the re-import window: still BACKFILL, flagged, and no REIMPORT.
    files = [name("2026-10-01", "2026-10-31", fetched="2026-11-21")]
    periods = plan_run(files, date(2026, 10, 1), TODAY)
    assert spans(periods) == [("2026-11-01", "2026-11-23", BACKFILL, True)]
    assert periods[0].start >= TODAY - timedelta(days=30)


def test_req_2032_07_window_starts_after_the_flagged_file() -> None:
    files = [
        name("2026-10-01", "2026-10-31", fetched="2026-11-21"),
        name("2026-11-01", "2026-11-23", fetched="2026-11-24"),
    ]
    assert spans(plan_run(files, date(2026, 10, 1), date(2026, 11, 25))) == [
        ("2026-10-26", "2026-11-24", REIMPORT, False)
    ]


def test_req_2032_06_start_date_today_fetches_nothing() -> None:
    assert plan_run([], TODAY, TODAY) == []
    assert spans(plan_run([], TODAY, TODAY + timedelta(days=1))) == [("2026-11-24", "2026-11-24", BACKFILL, True)]


def test_req_2032_06_month_boundaries() -> None:
    first = plan_run([], date(2026, 10, 1), TODAY)
    assert spans(first)[0] == ("2026-10-01", "2026-10-31", BACKFILL, False)
    last_day = plan_run([], date(2026, 10, 31), TODAY)
    assert spans(last_day) == [
        ("2026-10-31", "2026-10-31", BACKFILL, False),
        ("2026-11-01", "2026-11-23", BACKFILL, True),
    ]
    for period in first + last_day:
        assert period.start.month == period.end.month


def test_req_2032_06_start_date_inside_window() -> None:
    assert spans(plan_run([], date(2026, 11, 10), TODAY)) == [("2026-11-10", "2026-11-23", BACKFILL, True)]


def test_req_2032_07_start_date_moved_earlier() -> None:
    files = [name("2026-10-01", "2026-11-23")]
    assert spans(plan_run(files, date(2026, 8, 10), TODAY)) == [
        ("2026-08-10", "2026-08-31", BACKFILL, False),
        ("2026-09-01", "2026-09-30", BACKFILL, True),
        ("2026-10-25", "2026-11-23", REIMPORT, False),
    ]


def test_req_2032_06_refetch_rewrites_every_month() -> None:
    assert spans(plan_refetch(date(2026, 10, 12), TODAY)) == [
        ("2026-10-12", "2026-10-31", BACKFILL, False),
        ("2026-11-01", "2026-11-23", BACKFILL, True),
    ]


def test_req_2032_07_gap_fill_after_outage() -> None:
    files = [name("2026-09-15", "2026-09-20")]
    assert spans(plan_run(files, date(2026, 9, 15), TODAY)) == [
        ("2026-09-21", "2026-09-30", BACKFILL, False),
        ("2026-10-01", "2026-10-24", BACKFILL, True),
        ("2026-10-25", "2026-11-23", REIMPORT, False),
    ]


def test_req_2032_07_daily_run_is_the_30_day_window() -> None:
    files = [name("2026-09-15", "2026-11-22")]
    periods = plan_run(files, date(2026, 9, 15), TODAY)
    assert spans(periods) == [("2026-10-25", "2026-11-23", REIMPORT, False)]
    assert (periods[0].end - periods[0].start).days + 1 == 30


def test_req_2032_06_daily_runs_never_refetch() -> None:
    files = [name("2026-09-15", "2026-11-22")]
    for today in (date(2026, 11, 24), date(2026, 11, 25)):
        assert all(p.kind == REIMPORT for p in plan_run(files, date(2026, 9, 15), today))


def test_req_2032_06_only_file_names_are_read() -> None:
    assert parse_file_name(name("2026-10-01", "2026-10-31")) == (date(2026, 10, 1), date(2026, 10, 31))
    assert parse_file_name("console/raw/2026-10/notes.txt") is None
    assert parse_file_name("status/agent.json") is None
