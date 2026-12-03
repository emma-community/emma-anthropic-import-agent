"""File names and JSON bodies of the bucket contract v1.0."""

import json
from datetime import UTC, datetime
from typing import Any

from finops_anthropic_import_agent import __version__
from finops_anthropic_import_agent.anthropic import ENDPOINTS, Fetched
from finops_anthropic_import_agent.planner import Period

CONTRACT_VERSION = "1.0"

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
    period: Period, organization_id: str, fetched_at: datetime, requests: dict[str, Fetched]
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
            for endpoint in ENDPOINTS
        ],
    }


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
