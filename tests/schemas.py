"""JSON schemas of bucket-contract.md v1.1 (Console run file and Agent status file)."""

import json
import tomllib
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
SCHEMA_DIR = REPO / "docs" / "schemas"
PROJECT_VERSION: str = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def load_published(name: str) -> dict[str, Any]:
    """A schema file published in docs/schemas/."""
    document: dict[str, Any] = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
    return document


DAY = r"^\d{4}-\d{2}-\d{2}$"
TIMESTAMP = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$"
SEMVER = r"^\d+\.\d+\.\d+$"
ENDPOINT_ENUM = [
    "/v1/organizations/cost_report",
    "/v1/organizations/usage_report/messages",
    "/v1/organizations/users",
    "/v1/organizations/api_keys",
    "/v1/organizations/me",
    "/v1/organizations/workspaces",
]
ERROR_CODES = [
    "ANTHROPIC_KEY_REJECTED",
    "ANTHROPIC_PERMISSION_DENIED",
    "ANTHROPIC_REQUEST_FAILED",
    "ANTHROPIC_UNAVAILABLE",
    "ANTHROPIC_RATE_LIMITED",
    "BUCKET_WRITE_FAILED",
]

CONSOLE_FILE: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "contractVersion",
        "agentVersion",
        "organizationId",
        "fetchedAt",
        "period",
        "kind",
        "backfillComplete",
        "requests",
        "usageDetail",
    ],
    "properties": {
        "contractVersion": {"const": "1.1"},
        "agentVersion": {"type": "string", "pattern": SEMVER},
        "organizationId": {"type": "string", "minLength": 1},
        "fetchedAt": {"type": "string", "pattern": TIMESTAMP},
        "period": {
            "type": "object",
            "additionalProperties": False,
            "required": ["start", "end"],
            "properties": {"start": {"type": "string", "pattern": DAY}, "end": {"type": "string", "pattern": DAY}},
        },
        "kind": {"enum": ["BACKFILL", "REIMPORT"]},
        "backfillComplete": {"type": "boolean"},
        "requests": {
            "type": "array",
            "minItems": 6,
            "maxItems": 6,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["endpoint", "params", "pages"],
                "properties": {
                    "endpoint": {"enum": ENDPOINT_ENUM},
                    "params": {"type": "object"},
                    "pages": {"type": "array", "items": {"type": "object"}},
                },
            },
        },
        "usageDetail": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["endpoint", "params", "pages"],
                "properties": {
                    "endpoint": {"const": "/v1/organizations/usage_report/messages"},
                    "params": {"type": "object"},
                    "pages": {"type": "array", "items": {"type": "object"}},
                },
            },
        },
    },
}

AGENT_STATUS: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "contractVersion",
        "agentVersion",
        "organizationId",
        "organizationName",
        "backfillStartDate",
        "keyCheck",
        "lastRunAt",
        "lastSuccessAt",
        "lastError",
    ],
    "properties": {
        "contractVersion": {"const": "1.1"},
        "agentVersion": {"type": "string", "pattern": SEMVER},
        "organizationId": {"type": ["string", "null"]},
        "organizationName": {"type": ["string", "null"]},
        "backfillStartDate": {"type": "string", "pattern": DAY},
        "keyCheck": {"enum": ["OK", "REJECTED", "NOT_CHECKED"]},
        "lastRunAt": {"type": "string", "pattern": TIMESTAMP},
        "lastSuccessAt": {"type": ["string", "null"], "pattern": TIMESTAMP},
        "lastError": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["code", "message", "at"],
            "properties": {
                "code": {"enum": ERROR_CODES},
                "message": {"type": "string"},
                "at": {"type": "string", "pattern": TIMESTAMP},
            },
        },
    },
}

PUBLISHED_CONSOLE_FILE = load_published("console-run-file.schema.json")
PUBLISHED_AGENT_STATUS = load_published("agent-status.schema.json")
