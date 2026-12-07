"""REQ-2162-04, -05: the published bucket contract and its JSON Schema files."""

import copy
import re
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator, ValidationError

from tests import schemas
from tests.helpers import ALL_ENDPOINTS

REPO = Path(__file__).resolve().parent.parent
DOC = (REPO / "docs" / "bucket-contract.md").read_text(encoding="utf-8")

CONTRACT_LITERALS = [
    "console/raw/<YYYY-MM>/<start>_<end>_<fetchedAt>.json[.gz]",
    "status/agent.json",
    "YYYYMMDDTHHmmssZ",
    "contractVersion",
    "agentVersion",
    "organizationId",
    "organizationName",
    "fetchedAt",
    "period",
    "start",
    "end",
    "kind",
    "BACKFILL",
    "REIMPORT",
    "backfillComplete",
    "requests",
    "endpoint",
    "params",
    "pages",
    "backfillStartDate",
    "keyCheck",
    "OK",
    "REJECTED",
    "NOT_CHECKED",
    "lastRunAt",
    "lastSuccessAt",
    "lastError",
    "code",
    "message",
    "at",
    "ANTHROPIC_KEY_REJECTED",
    "ANTHROPIC_PERMISSION_DENIED",
    "ANTHROPIC_REQUEST_FAILED",
    "ANTHROPIC_UNAVAILABLE",
    "ANTHROPIC_RATE_LIMITED",
    "BUCKET_WRITE_FAILED",
    "console/",
    "FILE_SKIPPED",
    "AGENT_ERROR",
]

CONSOLE = schemas.PUBLISHED_CONSOLE_FILE
STATUS = schemas.PUBLISHED_AGENT_STATUS


def _console_file(**changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "contractVersion": "1.1",
        "agentVersion": "1.0.0",
        "organizationId": "org-1",
        "fetchedAt": "2026-12-01T03:00:00Z",
        "period": {"start": "2026-11-01", "end": "2026-11-30"},
        "kind": "BACKFILL",
        "backfillComplete": False,
        "requests": [{"endpoint": endpoint, "params": {}, "pages": [{}]} for endpoint in ALL_ENDPOINTS],
    }
    return {**document, **changes}


def _status_file(**changes: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "contractVersion": "1.0",
        "agentVersion": "1.0.0",
        "organizationId": None,
        "organizationName": None,
        "backfillStartDate": "2026-01-01",
        "keyCheck": "NOT_CHECKED",
        "lastRunAt": "2026-12-01T03:00:00Z",
        "lastSuccessAt": None,
        "lastError": None,
    }
    return {**document, **changes}


def test_req_2162_04_contract_title_and_self_contained() -> None:
    assert DOC.splitlines()[0] == "# Anthropic Console bucket contract — v1.1"
    assert "(draft)" not in DOC
    assert "specification.md" not in DOC
    assert "finops-analytics-docs" not in DOC


def test_req_2162_04_contract_literals() -> None:
    for literal in CONTRACT_LITERALS:
        assert literal in DOC, literal
    assert "Version 1.1 defines no CSV file" in DOC
    assert "emma ignores a file whose `organizationId` differs from the bound organization (`FILE_SKIPPED`)" in DOC
    agent_row = (
        "| Agent access key | List, read and write objects in `console/`; write `status/agent.json`; "
        "no delete | Agent |"
    )
    assert agent_row in DOC
    assert (
        "| emma's read-only access key | List and read only the paths of the layout above; no write, no delete | emma |"
    ) in DOC


def test_req_2162_04_error_table_matches_code() -> None:
    rows = re.findall(r"^\| `([A-Z_]+)` \| (Permanent|Transient) \|", DOC, re.MULTILINE)
    assert [code for code, _ in rows] == schemas.ERROR_CODES
    assert [kind for _, kind in rows] == ["Permanent"] * 3 + ["Transient"] * 3
    reasons = re.findall(r"^\| `[A-Z_]+` \| (?:Permanent|Transient) \| .* \| (`AGENT_ERROR`|—) \|$", DOC, re.MULTILINE)
    assert reasons == ["`AGENT_ERROR`"] * 3 + ["—"] * 3


def test_req_2162_05_published_schemas_in_sync() -> None:
    for document in (CONSOLE, STATUS):
        Draft202012Validator.check_schema(document)
    assert CONSOLE["properties"]["requests"]["items"]["properties"]["endpoint"]["enum"] == schemas.ENDPOINT_ENUM
    assert CONSOLE["properties"]["kind"]["enum"] == ["BACKFILL", "REIMPORT"]
    assert STATUS["properties"]["keyCheck"]["enum"] == ["OK", "REJECTED", "NOT_CHECKED"]
    assert STATUS["properties"]["lastError"]["properties"]["code"]["enum"] == schemas.ERROR_CODES
    for name in ("console-run-file.schema.json", "agent-status.schema.json"):
        assert f"schemas/{name}" in DOC


def test_req_2162_05_published_schemas_accept_the_strict_output_documents() -> None:
    Draft202012Validator(CONSOLE).validate(_console_file())
    Draft202012Validator(STATUS).validate(_status_file())
    Draft202012Validator(STATUS).validate(
        _status_file(
            organizationId="org-1",
            organizationName="Acme",
            keyCheck="REJECTED",
            lastError={"code": "ANTHROPIC_KEY_REJECTED", "message": "rejected", "at": "2026-12-01T03:00:00Z"},
        )
    )


def test_req_2162_05_reader_schema_accepts_minor_and_unknown() -> None:
    Draft202012Validator(CONSOLE).validate(_console_file(contractVersion="1.7", addedInMinor={"a": 1}))
    Draft202012Validator(STATUS).validate(_status_file(contractVersion="1.7", addedInMinor=True))


def test_published_schema_accepts_usage_detail_and_checks_its_endpoint() -> None:
    detail = {"endpoint": "/v1/organizations/usage_report/messages", "params": {}, "pages": [{}]}
    Draft202012Validator(CONSOLE).validate(_console_file(contractVersion="1.1", usageDetail=[detail]))
    with pytest.raises(ValidationError):
        Draft202012Validator(CONSOLE).validate(
            _console_file(usageDetail=[{**detail, "endpoint": "/v1/organizations/cost_report"}])
        )
    assert CONSOLE["properties"]["usageDetail"] == {
        **schemas.CONSOLE_FILE["properties"]["usageDetail"],
        "description": CONSOLE["properties"]["usageDetail"]["description"],
        "items": {
            key: value
            for key, value in schemas.CONSOLE_FILE["properties"]["usageDetail"]["items"].items()
            if key != "additionalProperties"
        },
    }


def test_req_2162_05_reader_schema_rejects_major_2() -> None:
    console = _console_file(contractVersion="2.0")
    status = _status_file(contractVersion="2.0")
    with pytest.raises(ValidationError):
        Draft202012Validator(CONSOLE).validate(console)
    with pytest.raises(ValidationError):
        Draft202012Validator(STATUS).validate(status)


def test_console_reader_schema_rejects_version_1_0() -> None:
    with pytest.raises(ValidationError):
        Draft202012Validator(CONSOLE).validate(_console_file(contractVersion="1.0"))
    Draft202012Validator(STATUS).validate(_status_file(contractVersion="1.0"))


def test_req_2162_04_run_file_negative_rows() -> None:
    missing_requests = _console_file()
    del missing_requests["requests"]
    bad_endpoint = copy.deepcopy(_console_file())
    bad_endpoint["requests"][0]["endpoint"] = "/v1/organizations/other"
    cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (CONSOLE, missing_requests),
        (CONSOLE, _console_file(kind="OTHER")),
        (CONSOLE, bad_endpoint),
        (CONSOLE, _console_file(backfillComplete="yes")),
        (STATUS, _status_file(keyCheck="MAYBE")),
        (STATUS, _status_file(organizationId=7)),
        (STATUS, _status_file(lastError={"code": "OTHER", "message": "m", "at": "2026-12-01T03:00:00Z"})),
    ]
    for schema, document in cases:
        validator = Draft202012Validator(schema)
        with pytest.raises(ValidationError):
            validator.validate(document)


def test_req_2162_22_unavailable_covers_unreadable_response_and_unexpected_failure() -> None:
    assert (
        "| `ANTHROPIC_UNAVAILABLE` | Transient | HTTP 5xx or network error after the re-attempts. It also covers a "
        "response the agent cannot read and an unexpected agent failure. | — |"
    ) in DOC
