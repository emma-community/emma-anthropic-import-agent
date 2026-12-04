"""Fakes shared by the tests: a fake Anthropic API, a fake clock, config and storage builders."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from finops_anthropic_import_agent.anthropic import (
    API_KEYS,
    COST_REPORT,
    ME,
    USAGE_DETAIL_GROUP_BY,
    USAGE_REPORT,
    USAGE_SPLIT_FILTERS,
    USAGE_SPLIT_GROUP_BY,
    USERS,
    WORKSPACES,
    AnthropicClient,
)
from finops_anthropic_import_agent.config import AgentConfig, load_config
from finops_anthropic_import_agent.storage import BucketSettings, Storage

KEY = "sk-ant-admin-TESTKEY"
BUCKET = "agent-bucket"
ENDPOINT = "https://s3.us-east-1.amazonaws.com"
NOW = datetime(2026, 11, 24, 2, 3, 4, tzinfo=UTC)
TODAY = NOW.date()
MINIO_IMAGE = "cgr.dev/chainguard/minio@sha256:f6243be11aaaa2fe654d260558e2b3fcef50135e78a3abfd0db802b13444f059"
PYTHON_IMAGE = "python@sha256:d7a925f9eb9639a93e455b9f12c167569358818c0f62b51b88edbc8fcf34c421"


def public_resolver(host: str, port: Any, **kwargs: Any) -> list[Any]:
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


def default_body(path: str) -> dict[str, Any]:
    if path == ME:
        return {"id": "org-1", "type": "organization", "name": "Acme"}
    if path == COST_REPORT:
        return {"data": [{"starting_at": "2026-11-01T00:00:00Z", "results": [{"note": "ünï"}]}], "has_more": False}
    if path == USAGE_REPORT:
        return {"data": [{"starting_at": "2026-11-01T00:00:00Z", "results": []}], "has_more": False}
    return {"data": [{"id": "x_1", "unknown_field": {"a": [1, 2]}}], "has_more": False, "last_id": "x_1"}


@dataclass
class Recorded:
    method: str
    path: str
    params: dict[str, list[str]]
    headers: dict[str, str]


Override = Callable[[httpx.Request, int], httpx.Response]

USAGE_DIMENSIONS = USAGE_DETAIL_GROUP_BY + USAGE_SPLIT_GROUP_BY
MAX_GROUP_BY = 5
GROUP_BY_LIMIT_ERROR = {
    "type": "error",
    "error": {"type": "invalid_request_error", "message": "Cannot specify more than 5 `group_by[]` dimensions."},
}


def usage_row(day: str, tokens: int, **dimensions: str | None) -> dict[str, Any]:
    """One usage record with all nine dimensions (unset ones null) and token counts derived from `tokens`."""
    row: dict[str, Any] = {"day": day, **dict.fromkeys(USAGE_DIMENSIONS), **dimensions}
    row["uncached_input_tokens"] = tokens
    row["output_tokens"] = 2 * tokens
    row["cache_read_input_tokens"] = 0
    row["cache_creation"] = {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": tokens // 2}
    row["server_tool_use"] = {"web_search_requests": tokens % 3}
    return row


def usage_response(records: list[dict[str, Any]]) -> Override:
    """Answers usage requests from `records` as the Admin API does: filters apply, rows are summed per bucket and
    group, ungrouped dimensions are null."""

    def answer(request: httpx.Request, index: int) -> httpx.Response:
        params = request.url.params
        group_by = params.get_list("group_by[]")
        if len(group_by) > MAX_GROUP_BY:
            return httpx.Response(400, json=GROUP_BY_LIMIT_ERROR)
        selected = [
            record
            for record in records
            if all(
                record[name] in params.get_list(query) for name, query in USAGE_SPLIT_FILTERS.items() if query in params
            )
        ]
        buckets: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {}
        for record in selected:
            group = tuple(record[name] for name in group_by)
            rows = buckets.setdefault(record["day"], {})
            row = rows.setdefault(group, usage_row(record["day"], 0, **dict(zip(group_by, group, strict=True))))
            _add_tokens(row, record)
        data = [
            {
                "starting_at": f"{day}T00:00:00Z",
                "results": [{k: v for k, v in row.items() if k != "day"} for row in rows.values()],
            }
            for day, rows in sorted(buckets.items())
        ]
        return httpx.Response(200, json={"data": data, "has_more": False, "next_page": None})

    return answer


def _add_tokens(row: dict[str, Any], record: dict[str, Any]) -> None:
    for name, value in record.items():
        if isinstance(value, dict):
            _add_tokens(row[name], value)
        elif isinstance(value, int):
            row[name] += value


@dataclass
class FakeAnthropic:
    overrides: dict[str, Override] = field(default_factory=dict)
    requests: list[Recorded] = field(default_factory=list)
    calls: dict[str, int] = field(default_factory=dict)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params: dict[str, list[str]] = {}
        for name, value in request.url.params.multi_items():
            params.setdefault(name, []).append(value)
        self.requests.append(Recorded(request.method, path, params, dict(request.headers)))
        index = self.calls.get(path, 0)
        self.calls[path] = index + 1
        if path == USAGE_REPORT and len(params.get("group_by[]", [])) > MAX_GROUP_BY:
            return httpx.Response(400, json=GROUP_BY_LIMIT_ERROR)
        if path in self.overrides:
            return self.overrides[path](request, index)
        return httpx.Response(200, json=default_body(path))

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def paths(self) -> list[str]:
        return [item.path for item in self.requests]


class FakeClock:
    def __init__(self, start: datetime = NOW) -> None:
        self.current = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.current += timedelta(seconds=seconds)


def base_env(**overrides: str) -> dict[str, str]:
    env = {
        "AGENT_KEY_SOURCE": "env",
        "ANTHROPIC_ADMIN_API_KEY": KEY,
        "AGENT_BUCKET_ENDPOINT_URL": ENDPOINT,
        "AGENT_BUCKET_NAME": BUCKET,
        "AGENT_BUCKET_ACCESS_KEY_ID": "AKIATESTTESTTEST",
        "AGENT_BUCKET_SECRET_ACCESS_KEY": "bucket-secret-value",
        "AGENT_BACKFILL_START_DATE": "2026-09-15",
    }
    env.update(overrides)
    return {name: value for name, value in env.items() if value != ""}


def make_config(**overrides: str) -> AgentConfig:
    return load_config(base_env(**overrides), NOW.date(), resolver=public_resolver)


def make_storage(settings: BucketSettings) -> Storage:
    return Storage(settings, validator=lambda url: None)


def client_factory(fake: FakeAnthropic, clock: FakeClock) -> Callable[[Any], AnthropicClient]:
    return lambda key: AnthropicClient(key, transport=fake.transport, sleep=clock.sleep)


def read_json(storage: Storage, path: str) -> dict[str, Any]:
    return json.loads(storage.get(path)) if path.startswith("console/raw/") else _read_status(storage)


def _read_status(storage: Storage) -> dict[str, Any]:
    key = "status/agent.json"
    body = storage.client.get_object(Bucket=storage._settings.bucket, Key=storage._key(key))["Body"].read()  # noqa: SLF001
    return json.loads(body)  # type: ignore[no-any-return]


ALL_ENDPOINTS = [COST_REPORT, USAGE_REPORT, USERS, API_KEYS, ME, WORKSPACES]
