"""REQ-2162-05: the streamed console file is byte for byte the envelope the contract defines."""

import io
from datetime import UTC, date, datetime
from typing import Any

import pytest

from finops_anthropic_import_agent.anthropic import (
    ENDPOINTS,
    USAGE_REPORT,
    Fetched,
    request_params,
    usage_detail_params,
)
from finops_anthropic_import_agent.planner import BACKFILL, REIMPORT, Period
from finops_anthropic_import_agent.writers import EnvelopeWriter, build_envelope, to_bytes

FETCHED_AT = datetime(2026, 11, 24, 2, 3, 4, tzinfo=UTC)

AWKWARD_PAGES: list[dict[str, Any]] = [
    {"data": [], "has_more": False},
    {"data": [{"text": 'ünï 雪 🚀 "quoted" \\ back\nslash\ttab  ', "n": 1e-7, "big": 10**30, "f": 1.5}]},
    {"nested": {"a": [1, [2, [3, {"b": None, "c": True, "d": False}]]]}, "empty": {}, "": "empty key"},
    {"control": "\x00\x1f\x7f", "float": 0.1 + 0.2, "neg": -0.0, "e": 2.5e300},
]


def _requests(start: date, end: date) -> dict[str, Fetched]:
    pages_by_endpoint = {
        endpoint: AWKWARD_PAGES[: index % len(AWKWARD_PAGES) + 1] for index, endpoint in enumerate(ENDPOINTS)
    }
    return {
        endpoint: Fetched(endpoint, request_params(endpoint, start, end), pages_by_endpoint[endpoint])
        for endpoint in ENDPOINTS
    }


def _usage_detail(start: date, end: date, count: int) -> tuple[Fetched, ...]:
    combinations = [("standard", "0-200k", "standard", "global"), ("batch", "200k-1M", "fast", "us")]
    return tuple(
        Fetched(USAGE_REPORT, usage_detail_params(combination, start, end), AWKWARD_PAGES[: index + 1])
        for index, combination in enumerate(combinations[:count])
    )


@pytest.mark.parametrize(
    ("period", "details"),
    [
        (Period(date(2026, 1, 1), date(2026, 1, 31), BACKFILL), 0),
        (Period(date(2026, 10, 25), date(2026, 11, 23), REIMPORT, False), 1),
        (Period(date(2026, 11, 1), date(2026, 11, 23), BACKFILL, True), 2),
    ],
)
def test_req_2162_05_streamed_envelope_is_byte_identical(period: Period, details: int) -> None:
    requests = _requests(period.start, period.end)
    usage_detail = _usage_detail(period.start, period.end, details)
    out = io.BytesIO()
    writer = EnvelopeWriter(out, period, "org-ünï", FETCHED_AT)
    for endpoint in ENDPOINTS:
        writer.start_request(endpoint, requests[endpoint].params)
        for page in requests[endpoint].pages:
            writer.page(page)
        writer.end_request()
    writer.start_usage_detail()
    for fetched in usage_detail:
        writer.start_request(fetched.endpoint, fetched.params)
        for page in fetched.pages:
            writer.page(page)
        writer.end_request()
    writer.finish()
    assert out.getvalue() == to_bytes(build_envelope(period, "org-ünï", FETCHED_AT, requests, usage_detail))
