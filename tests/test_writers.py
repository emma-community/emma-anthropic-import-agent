"""REQ-2162-05: the streamed console file is byte for byte the envelope the contract defines."""

import io
from datetime import UTC, date, datetime
from typing import Any

import pytest

from finops_anthropic_import_agent.anthropic import ENDPOINTS, Fetched, request_params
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


@pytest.mark.parametrize(
    "period",
    [
        Period(date(2026, 1, 1), date(2026, 1, 31), BACKFILL),
        Period(date(2026, 10, 25), date(2026, 11, 23), REIMPORT, False),
        Period(date(2026, 11, 1), date(2026, 11, 23), BACKFILL, True),
    ],
)
def test_req_2162_05_streamed_envelope_is_byte_identical(period: Period) -> None:
    requests = _requests(period.start, period.end)
    out = io.BytesIO()
    writer = EnvelopeWriter(out, period, "org-ünï", FETCHED_AT)
    for endpoint in ENDPOINTS:
        writer.start_request(endpoint, requests[endpoint].params)
        for page in requests[endpoint].pages:
            writer.page(page)
        writer.end_request()
    writer.finish()
    assert out.getvalue() == to_bytes(build_envelope(period, "org-ünï", FETCHED_AT, requests))
