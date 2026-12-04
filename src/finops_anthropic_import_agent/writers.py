"""File names and JSON bodies of the bucket contract v1.1."""

import json
from datetime import UTC, datetime
from typing import IO, Any

from finops_anthropic_import_agent import __version__
from finops_anthropic_import_agent.anthropic import ENDPOINTS, Fetched
from finops_anthropic_import_agent.planner import Period

CONTRACT_VERSION = "1.1"

KEY_OK = "OK"
KEY_REJECTED = "REJECTED"
KEY_NOT_CHECKED = "NOT_CHECKED"


def utc_timestamp(moment: datetime) -> str:
    """ISO 8601 UTC, `YYYY-MM-DDTHH:mm:ssZ`."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def console_path(period: Period, fetched_at: datetime) -> str:
    stamp = fetched_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"console/raw/{period.start:%Y-%m}/{period.start.isoformat()}_{period.end.isoformat()}_{stamp}.json"


def build_envelope(
    period: Period,
    organization_id: str,
    fetched_at: datetime,
    requests: dict[str, Fetched],
    usage_detail: tuple[Fetched, ...] = (),
    endpoints: tuple[str, ...] = ENDPOINTS,
) -> dict[str, Any]:
    return {
        "contractVersion": CONTRACT_VERSION,
        "agentVersion": __version__,
        "organizationId": organization_id,
        "fetchedAt": utc_timestamp(fetched_at),
        "period": {"start": period.start.isoformat(), "end": period.end.isoformat()},
        "kind": period.kind,
        "backfillComplete": period.backfill_complete,
        "requests": [
            {"endpoint": endpoint, "params": requests[endpoint].params, "pages": requests[endpoint].pages}
            for endpoint in endpoints
        ],
        "usageDetail": [
            {"endpoint": fetched.endpoint, "params": fetched.params, "pages": fetched.pages} for fetched in usage_detail
        ],
    }


class EnvelopeWriter:
    """Writes the console file envelope to a binary file request by request and page by page.

    The bytes are those of `to_bytes(build_envelope(...))` for the same input: each part is the `json.dumps` text
    of an envelope or request object with an empty list, cut before that list's closing brackets. The calls are
    the `requests` items, then `start_usage_detail`, then the `usageDetail` items, then `finish`.
    """

    def __init__(self, out: IO[bytes], period: Period, organization_id: str, fetched_at: datetime) -> None:
        self._out = out
        self._first_request = True
        self._first_page = True
        envelope = build_envelope(period, organization_id, fetched_at, {}, endpoints=())
        del envelope["usageDetail"]
        self._write(_open_list(envelope))

    def start_usage_detail(self) -> None:
        self._write('], "usageDetail": [')
        self._first_request = True

    def start_request(self, endpoint: str, params: dict[str, Any]) -> None:
        if not self._first_request:
            self._write(", ")
        self._first_request = False
        self._first_page = True
        self._write(_open_list({"endpoint": endpoint, "params": params, "pages": []}))

    def page(self, page: dict[str, Any]) -> None:
        if not self._first_page:
            self._write(", ")
        self._first_page = False
        self._write(json.dumps(page, ensure_ascii=False))

    def end_request(self) -> None:
        self._write("]}")

    def finish(self) -> None:
        self._write("]}")

    def _write(self, text: str) -> None:
        self._out.write(text.encode("utf-8"))


def _open_list(document: dict[str, Any]) -> str:
    """The JSON text of `document`, whose last member is an empty list, without the closing `]}`."""
    text = json.dumps(document, ensure_ascii=False)
    if not text.endswith("[]}"):
        raise ValueError("the last member must be an empty list")
    return text[:-2]


def build_status(
    *,
    organization_id: str | None,
    organization_name: str | None,
    backfill_start_date: str,
    key_check: str,
    last_run_at: datetime,
    last_success_at: datetime | None,
    error: tuple[str, str, datetime] | None,
) -> dict[str, Any]:
    return {
        "contractVersion": CONTRACT_VERSION,
        "agentVersion": __version__,
        "organizationId": organization_id,
        "organizationName": organization_name,
        "backfillStartDate": backfill_start_date,
        "keyCheck": key_check,
        "lastRunAt": utc_timestamp(last_run_at),
        "lastSuccessAt": utc_timestamp(last_success_at) if last_success_at else None,
        "lastError": ({"code": error[0], "message": error[1], "at": utc_timestamp(error[2])} if error else None),
    }


def to_bytes(document: dict[str, Any]) -> bytes:
    return json.dumps(document, ensure_ascii=False).encode("utf-8")
