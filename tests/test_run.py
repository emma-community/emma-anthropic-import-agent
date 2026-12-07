import gzip
import json
import logging
import re
import tempfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from botocore.exceptions import ClientError

from finops_anthropic_import_agent import __version__
from finops_anthropic_import_agent import run as run_module
from finops_anthropic_import_agent.anthropic import (
    API_KEYS,
    COST_REPORT,
    ENDPOINTS,
    ME,
    USAGE_REPORT,
    USERS,
    WORKSPACES,
    Fetched,
    request_params,
    usage_detail_params,
)
from finops_anthropic_import_agent.config import AgentConfig
from finops_anthropic_import_agent.errors import BucketError
from finops_anthropic_import_agent.planner import Period, parse_file_name
from finops_anthropic_import_agent.run import RunResult, run_once
from finops_anthropic_import_agent.storage import Storage
from finops_anthropic_import_agent.writers import build_envelope, to_bytes
from tests import schemas
from tests.helpers import (
    ALL_ENDPOINTS,
    BUCKET,
    KEY,
    NOW,
    FakeAnthropic,
    FakeClock,
    Override,
    client_factory,
    default_body,
    make_config,
    read_json,
    usage_response,
    usage_row,
)

STATUS_KEY = "status/agent.json"


def go(
    config: AgentConfig,
    storage: Storage,
    fake: FakeAnthropic,
    clock: FakeClock,
    refetch_from: date | None = None,
    **kwargs: Any,
) -> RunResult:
    return run_once(
        config, storage, now=clock.now, refetch_from=refetch_from, make_client=client_factory(fake, clock), **kwargs
    )


def keys(storage: Storage, prefix: str = "console/raw/") -> list[str]:
    return sorted(item.path for item in storage.list_console() if item.path.startswith(prefix))


def status(storage: Storage) -> dict[str, Any]:
    document = read_json(storage, STATUS_KEY)
    jsonschema.validate(document, schemas.AGENT_STATUS)
    jsonschema.validate(document, schemas.PUBLISHED_AGENT_STATUS)
    assert document["agentVersion"] == schemas.PROJECT_VERSION
    return document


def put_calls(storage: Storage) -> list[str]:
    calls: list[str] = []
    storage.client.meta.events.register_first(
        "before-call.s3.PutObject", lambda params, **kw: calls.append(params["url_path"])
    )
    return calls


def test_req_2032_05_envelope_exact(storage: Storage, clock: FakeClock) -> None:
    config = make_config(AGENT_BACKFILL_START_DATE="2026-11-10")
    fake = FakeAnthropic()
    result = go(config, storage, fake, clock)
    assert result.error is None
    [path] = keys(storage)
    assert path == "console/raw/2026-11/2026-11-10_2026-11-23_20261124T020304Z.json"
    document = read_json(storage, path)
    assert document == {
        "contractVersion": "1.1",
        "agentVersion": __version__,
        "organizationId": "org-1",
        "fetchedAt": "2026-11-24T02:03:04Z",
        "period": {"start": "2026-11-10", "end": "2026-11-23"},
        "kind": "BACKFILL",
        "backfillComplete": True,
        "requests": [
            {
                "endpoint": endpoint,
                "params": json.loads(json.dumps(params)),
                "pages": [default_body(endpoint)],
            }
            for endpoint, params in [
                (
                    COST_REPORT,
                    {
                        "starting_at": "2026-11-10T00:00:00Z",
                        "ending_at": "2026-11-24T00:00:00Z",
                        "bucket_width": "1d",
                        "limit": 31,
                        "group_by[]": ["workspace_id", "description"],
                    },
                ),
                (
                    USAGE_REPORT,
                    {
                        "starting_at": "2026-11-10T00:00:00Z",
                        "ending_at": "2026-11-24T00:00:00Z",
                        "bucket_width": "1d",
                        "limit": 31,
                        "group_by[]": ["service_tier", "context_window", "speed", "inference_geo"],
                    },
                ),
                (USERS, {"limit": 1000}),
                (API_KEYS, {"limit": 1000}),
                (ME, {}),
                (WORKSPACES, {"include_archived": "true", "limit": 1000}),
            ]
        ],
        "usageDetail": [],
    }
    assert set(document) == {
        "contractVersion",
        "agentVersion",
        "organizationId",
        "fetchedAt",
        "period",
        "kind",
        "backfillComplete",
        "requests",
        "usageDetail",
    }
    assert re.fullmatch(r"\d+\.\d+\.\d+", document["agentVersion"])


def test_req_2032_05_file_schema_and_six_endpoints_once(storage: Storage, clock: FakeClock) -> None:
    go(make_config(), storage, FakeAnthropic(), clock)
    paths = keys(storage)
    assert len(paths) == 3
    for path in paths:
        document = read_json(storage, path)
        jsonschema.validate(document, schemas.CONSOLE_FILE)
        jsonschema.validate(document, schemas.PUBLISHED_CONSOLE_FILE)
        assert document["agentVersion"] == schemas.PROJECT_VERSION
        assert [item["endpoint"] for item in document["requests"]] == ALL_ENDPOINTS
        assert path.endswith(".json")


def test_req_2032_05_pages_unchanged_and_params_as_sent(storage: Storage, clock: FakeClock) -> None:
    def pages(request: httpx.Request, index: int) -> httpx.Response:
        body = {"data": [{"name": "ünï ☃", "future_field": None}], "has_more": index == 0, "last_id": f"u{index}"}
        return httpx.Response(200, json=body)

    fake = FakeAnthropic({USERS: pages})
    go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, fake, clock)
    document = read_json(storage, keys(storage)[0])
    users = next(item for item in document["requests"] if item["endpoint"] == USERS)
    assert users["params"] == {"limit": 1000}
    assert users["pages"] == [
        {"data": [{"name": "ünï ☃", "future_field": None}], "has_more": True, "last_id": "u0"},
        {"data": [{"name": "ünï ☃", "future_field": None}], "has_more": False, "last_id": "u1"},
    ]
    assert KEY not in json.dumps(document)


def test_req_2032_05_file_name_uses_month_of_start(storage: Storage, clock: FakeClock) -> None:
    go(make_config(AGENT_BACKFILL_START_DATE="2026-09-15"), storage, FakeAnthropic(), clock)
    assert keys(storage) == [
        "console/raw/2026-09/2026-09-15_2026-09-30_20261124T020304Z.json",
        "console/raw/2026-10/2026-10-01_2026-10-31_20261124T020304Z.json",
        "console/raw/2026-11/2026-11-01_2026-11-23_20261124T020304Z.json",
    ]


def test_req_2032_06_backfill_complete_on_last_file_only(storage: Storage, clock: FakeClock) -> None:
    result = go(make_config(), storage, FakeAnthropic(), clock)
    flags = [(read_json(storage, p)["kind"], read_json(storage, p)["backfillComplete"]) for p in keys(storage)]
    assert flags == [("BACKFILL", False), ("BACKFILL", False), ("BACKFILL", True)]
    assert result.written == keys(storage)


def test_req_2032_07_second_run_writes_the_window(storage: Storage, clock: FakeClock) -> None:
    config = make_config()
    go(config, storage, FakeAnthropic(), clock)
    fake = FakeAnthropic()
    go(config, storage, fake, clock)
    window = read_json(storage, "console/raw/2026-10/2026-10-25_2026-11-23_20261124T020304Z.json")
    assert (window["kind"], window["backfillComplete"]) == ("REIMPORT", False)
    cost = next(item for item in window["requests"] if item["endpoint"] == COST_REPORT)
    assert cost["params"]["bucket_width"] == "1d"
    assert cost["params"]["ending_at"] == "2026-11-24T00:00:00Z"
    assert len(fake.requests) == 6


def test_req_2032_06_refetch_run(storage: Storage, clock: FakeClock) -> None:
    config = make_config()
    go(config, storage, FakeAnthropic(), clock)
    go(config, storage, FakeAnthropic(), clock)
    before = keys(storage)
    clock.current = NOW.replace(hour=5)
    result = go(config, storage, FakeAnthropic(), clock, refetch_from=date(2026, 10, 12))
    assert [p.split("/")[-1][:21] for p in result.written] == ["2026-10-12_2026-10-31", "2026-11-01_2026-11-23"]
    assert [read_json(storage, p)["backfillComplete"] for p in result.written] == [False, True]
    assert len(keys(storage)) == len(before) + 2


def test_req_2032_08_failure_stops_backfill(storage: Storage, clock: FakeClock) -> None:
    def fail_second_month(request: httpx.Request, index: int) -> httpx.Response:
        return httpx.Response(200, json=default_body(USAGE_REPORT)) if index == 0 else httpx.Response(503)

    config = make_config()
    result = go(config, storage, FakeAnthropic({USAGE_REPORT: fail_second_month}), clock)
    assert result.error is not None
    assert [p.split("/")[-1][:21] for p in keys(storage)] == ["2026-09-15_2026-09-30"]
    assert status(storage)["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"
    again = go(config, storage, FakeAnthropic(), clock)
    assert [(read_json(storage, p)["period"], read_json(storage, p)["backfillComplete"]) for p in again.written] == [
        ({"start": "2026-10-01", "end": "2026-10-31"}, False),
        ({"start": "2026-11-01", "end": "2026-11-23"}, True),
    ]
    assert all(read_json(storage, p)["kind"] == "BACKFILL" for p in again.written)


def test_req_2032_08_incomplete_period_writes_no_file(storage: Storage, clock: FakeClock) -> None:
    fake = FakeAnthropic({WORKSPACES: lambda request, index: httpx.Response(500)})
    go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, fake, clock)
    assert keys(storage) == []
    assert status(storage)["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"


def test_req_2032_04_no_key_stores_not_checked(storage: Storage, clock: FakeClock) -> None:
    fake = FakeAnthropic()
    result = go(make_config(ANTHROPIC_ADMIN_API_KEY=""), storage, fake, clock, key_reader=lambda config: None)
    assert fake.requests == []
    assert keys(storage) == []
    assert result.error is None
    document = status(storage)
    assert (document["keyCheck"], document["lastError"]) == ("NOT_CHECKED", None)


def test_req_2032_04_missing_env_key_is_no_key(storage: Storage, clock: FakeClock) -> None:
    fake = FakeAnthropic()
    go(make_config(ANTHROPIC_ADMIN_API_KEY=""), storage, fake, clock)
    assert fake.requests == []
    assert status(storage)["keyCheck"] == "NOT_CHECKED"


@pytest.mark.parametrize(
    ("status_code", "key_check", "code"),
    [
        (401, "REJECTED", "ANTHROPIC_KEY_REJECTED"),
        (403, "REJECTED", "ANTHROPIC_PERMISSION_DENIED"),
        (400, "NOT_CHECKED", "ANTHROPIC_REQUEST_FAILED"),
        (503, "NOT_CHECKED", "ANTHROPIC_UNAVAILABLE"),
        (429, "NOT_CHECKED", "ANTHROPIC_RATE_LIMITED"),
    ],
)
def test_req_2032_10_status_when_me_fails(
    status_code: int, key_check: str, code: str, storage: Storage, clock: FakeClock
) -> None:
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(status_code)})
    result = go(make_config(), storage, fake, clock)
    document = status(storage)
    assert (document["keyCheck"], document["lastError"]["code"]) == (key_check, code)
    assert document["organizationId"] is None
    assert result.error is not None


def test_req_2032_10_other_4xx_on_users(storage: Storage, clock: FakeClock) -> None:
    fake = FakeAnthropic({USERS: lambda request, index: httpx.Response(404)})
    go(make_config(), storage, fake, clock)
    document = status(storage)
    assert (document["keyCheck"], document["lastError"]["code"]) == ("OK", "ANTHROPIC_REQUEST_FAILED")


def test_req_2032_10_success_status(storage: Storage, clock: FakeClock) -> None:
    go(make_config(), storage, FakeAnthropic(), clock)
    document = status(storage)
    newest = max(storage.list_console(), key=lambda item: item.last_modified)
    assert document == {
        "contractVersion": "1.1",
        "agentVersion": __version__,
        "organizationId": "org-1",
        "organizationName": "Acme",
        "backfillStartDate": "2026-09-15",
        "keyCheck": "OK",
        "lastRunAt": "2026-11-24T02:03:04Z",
        "lastSuccessAt": newest.last_modified.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "lastError": None,
    }


def test_req_2032_11_first_failed_run_has_null_last_success(storage: Storage, clock: FakeClock) -> None:
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(401)})
    go(make_config(), storage, fake, clock)
    document = status(storage)
    assert document["lastSuccessAt"] is None
    assert document["lastError"]["message"]
    assert document["lastError"]["at"] == "2026-11-24T02:03:04Z"


def test_req_2032_11_carry_over_organization(storage: Storage, clock: FakeClock) -> None:
    config = make_config()
    go(config, storage, FakeAnthropic(), clock)
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(503)})
    go(config, storage, fake, clock)
    document = status(storage)
    assert (document["organizationId"], document["organizationName"]) == ("org-1", "Acme")
    assert document["keyCheck"] == "NOT_CHECKED"
    assert document["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"


def test_req_2032_11_no_organization_with_empty_bucket(storage: Storage, clock: FakeClock) -> None:
    go(make_config(ANTHROPIC_ADMIN_API_KEY=""), storage, FakeAnthropic(), clock)
    document = status(storage)
    assert (document["organizationId"], document["organizationName"]) == (None, None)


def test_req_2032_10_bucket_write_failure(storage: Storage, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    real_put = storage.client.put_object

    def put(**kwargs: Any) -> Any:
        if kwargs["Key"].startswith("console/"):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutObject")
        return real_put(**kwargs)

    monkeypatch.setattr(storage.client, "put_object", put)
    result = go(make_config(), storage, FakeAnthropic(), clock)
    assert result.error is not None
    document = status(storage)
    assert document["lastError"]["code"] == "BUCKET_WRITE_FAILED"
    assert "console/raw/2026-09/" in document["lastError"]["message"]


def test_req_2032_10_bucket_list_failure(storage: Storage, clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(**kwargs: Any) -> Any:
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "ListObjectsV2")

    monkeypatch.setattr(storage.client, "list_objects_v2", broken)
    fake = FakeAnthropic()
    go(make_config(), storage, fake, clock)
    assert fake.requests == []
    document = status(storage)
    assert document["lastError"]["code"] == "BUCKET_WRITE_FAILED"
    assert "list" in document["lastError"]["message"]


def test_req_2032_10_bucket_read_failure_on_carry_over(
    storage: Storage, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = make_config()
    go(config, storage, FakeAnthropic(), clock)

    def broken(**kwargs: Any) -> Any:
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject")

    monkeypatch.setattr(storage.client, "get_object", broken)
    go(config, storage, FakeAnthropic({ME: lambda request, index: httpx.Response(503)}), clock)
    monkeypatch.undo()
    document = status(storage)
    assert document["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"
    assert document["organizationId"] is None


@pytest.mark.parametrize("scenario", ["success", "failure", "no_key"])
def test_req_2032_10_one_status_put_per_run(scenario: str, storage: Storage, clock: FakeClock) -> None:
    calls = put_calls(storage)
    overrides: dict[str, Override] = {ME: lambda request, index: httpx.Response(401)} if scenario == "failure" else {}
    env_key = "" if scenario == "no_key" else KEY
    go(make_config(ANTHROPIC_ADMIN_API_KEY=env_key), storage, FakeAnthropic(overrides), clock)
    assert calls.count("/status/agent.json") == 1
    console = [call for call in calls if call.startswith("/console/raw/")]
    assert len(console) == len(set(console))


def test_req_2032_03_key_never_leaks(
    storage: Storage, clock: FakeClock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG)
    config = make_config()
    echo = httpx.Response(401, text=f"invalid x-api-key {KEY}")
    attempts: tuple[dict[str, Override], ...] = (
        {ME: lambda request, index: echo},
        {USERS: lambda request, index: httpx.Response(503, text=f"upstream said {KEY}")},
    )
    for override in attempts:
        go(config, storage, FakeAnthropic(override), clock)
    real_put = storage.client.put_object

    def put(**kwargs: Any) -> Any:
        if kwargs["Key"].startswith("console/"):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": f"denied {KEY}"}}, "PutObject")
        return real_put(**kwargs)

    monkeypatch.setattr(storage.client, "put_object", put)
    go(config, storage, FakeAnthropic(), clock)
    monkeypatch.undo()
    go(config, storage, FakeAnthropic(), clock)
    assert KEY not in caplog.text
    assert KEY not in json.dumps([record.getMessage() for record in caplog.records])
    for item in storage.list_console():
        assert KEY not in storage.get(item.path).decode()
    assert KEY not in json.dumps(status(storage))
    assert "denied ***" in caplog.text


def test_req_2032_13_object_calls_are_limited(storage: Storage, clock: FakeClock) -> None:
    operations: list[tuple[str, str]] = []
    storage.client.meta.events.register_first(
        "before-call.s3.*", lambda params, model, **kw: operations.append((model.name, params["url_path"]))
    )
    config = make_config()
    go(config, storage, FakeAnthropic(), clock)
    go(config, storage, FakeAnthropic({ME: lambda request, index: httpx.Response(503)}), clock)
    assert {name for name, _ in operations} == {"ListObjectsV2", "PutObject", "GetObject"}
    puts = [path for name, path in operations if name == "PutObject"]
    for path in puts:
        assert re.fullmatch(r"/(status/agent\.json|console/raw/\d{4}-\d{2}/[^/]+\.json)", path)
    console = [path for path in puts if path.startswith("/console/")]
    assert len(console) == len(set(console)) == 3
    assert puts.count("/status/agent.json") == 2
    gets = [path for name, path in operations if name == "GetObject"]
    assert gets
    assert all(path.startswith("/console/raw/") for path in gets)


def test_req_2032_16_time_formats(storage: Storage, clock: FakeClock) -> None:
    go(make_config(), storage, FakeAnthropic(), clock)
    day, stamp = re.compile(r"^\d{4}-\d{2}-\d{2}$"), re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
    for path in keys(storage):
        document = read_json(storage, path)
        assert stamp.match(document["fetchedAt"])
        assert day.match(document["period"]["start"])
        assert day.match(document["period"]["end"])
        assert document["contractVersion"] == "1.1"
        storage.get(path).decode("utf-8")
    document = status(storage)
    assert stamp.match(document["lastRunAt"])
    assert stamp.match(document["lastSuccessAt"])
    assert day.match(document["backfillStartDate"])


def test_req_2032_16_timestamps_are_utc(storage: Storage) -> None:
    from datetime import datetime, timedelta, timezone

    from finops_anthropic_import_agent.writers import utc_timestamp

    other_zone = datetime(2026, 11, 24, 4, 3, 4, tzinfo=timezone(timedelta(hours=2)))
    assert utc_timestamp(other_zone) == "2026-11-24T02:03:04Z"


def test_req_2032_04_start_date_today_checks_key_and_writes_status_only(storage: Storage, clock: FakeClock) -> None:
    config = make_config(AGENT_BACKFILL_START_DATE="2026-11-24")
    fake = FakeAnthropic()
    result = go(config, storage, fake, clock)
    assert result.error is None
    assert keys(storage) == []
    assert fake.paths() == [ME]
    document = status(storage)
    assert document["backfillStartDate"] == "2026-11-24"
    assert document["keyCheck"] == "OK"
    assert document["organizationId"] == "org-1"
    assert document["lastSuccessAt"] is None
    assert document["lastError"] is None


def test_req_2032_06_start_date_today_first_file_next_day(storage: Storage, clock: FakeClock) -> None:
    config = make_config(AGENT_BACKFILL_START_DATE="2026-11-24")
    go(config, storage, FakeAnthropic(), clock)
    clock.sleep(24 * 3600)
    go(config, storage, FakeAnthropic(), clock)
    [path] = keys(storage)
    assert path == "console/raw/2026-11/2026-11-24_2026-11-24_20261125T020304Z.json"
    document = read_json(storage, path)
    assert document["kind"] == "BACKFILL"
    assert document["backfillComplete"] is True


def test_req_2032_03_key_straddling_the_message_cut_is_masked(
    storage: Storage, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    body = "x" * 190 + KEY + " is not a valid key"
    assert body.index(KEY) < 200 < body.index(KEY) + len(KEY)
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(400, text=body)})
    go(make_config(), storage, fake, clock)
    message = status(storage)["lastError"]["message"]
    fragment = KEY[:10]
    assert fragment not in message
    assert fragment not in caplog.text
    assert "***" in message


def test_req_2032_11_carry_over_organization_from_gzip_file(storage: Storage, clock: FakeClock) -> None:
    config = make_config(AGENT_BACKFILL_START_DATE="2026-11-10")
    go(config, storage, FakeAnthropic(), clock)
    [plain] = keys(storage)
    envelope = read_json(storage, plain)
    for request in envelope["requests"]:
        if request["endpoint"] == ME:
            request["pages"] = [{**request["pages"][0], "id": "org-gz", "name": "Gzip Org"}]
    compressed = "console/raw/2026-11/2026-11-10_2026-11-23_20261124T030000Z.json.gz"
    storage.put(compressed, gzip.compress(json.dumps(envelope).encode()))
    storage.client.delete_object(Bucket=BUCKET, Key=storage._key(plain))  # leave only the compressed file
    go(config, storage, FakeAnthropic({ME: lambda request, index: httpx.Response(503)}), clock)
    document = status(storage)
    assert (document["organizationId"], document["organizationName"]) == ("org-gz", "Gzip Org")


def test_req_2032_06_run_crossing_midnight_keeps_backfill_complete(storage: Storage) -> None:
    clock = FakeClock(datetime(2026, 11, 24, 23, 59, 50, tzinfo=UTC))

    def slow_usage(request: httpx.Request, index: int) -> httpx.Response:
        if index == 0:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return httpx.Response(200, json=default_body(USAGE_REPORT))

    config = make_config(AGENT_BACKFILL_START_DATE="2026-11-10")
    first = go(config, storage, FakeAnthropic({USAGE_REPORT: slow_usage}), clock)
    assert clock.now().date() == date(2026, 11, 25)
    assert [p.split("/")[-1] for p in first.written] == ["2026-11-10_2026-11-23_20261124T235950Z.json"]
    clock.current = datetime(2026, 11, 25, 2, 0, 0, tzinfo=UTC)
    second = go(config, storage, FakeAnthropic(), clock)
    [path] = second.written
    document = read_json(storage, path)
    assert (document["kind"], document["period"]) == ("REIMPORT", {"start": "2026-10-26", "end": "2026-11-24"})


def test_req_2032_10_corrupt_gzip_still_writes_status(storage: Storage, clock: FakeClock) -> None:
    valid = gzip.compress(b'{"requests": []}')
    corrupt = valid[:12] + b"\xff" * 20 + valid[-8:]  # valid gzip header, broken deflate stream: zlib.error
    storage.put("console/raw/2026-11/2026-11-10_2026-11-23_20261124T030000Z.json.gz", corrupt)
    go(make_config(), storage, FakeAnthropic({ME: lambda request, index: httpx.Response(503)}), clock)
    document = status(storage)
    assert (document["organizationId"], document["organizationName"]) == (None, None)
    assert document["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"


def test_req_2162_22_unexpected_exception_still_writes_status(
    storage: Storage, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_client(key: Any) -> Any:
        raise RuntimeError(f"unexpected {key.reveal()}")

    caplog.set_level(logging.DEBUG)
    result = run_once(make_config(), storage, now=clock.now, make_client=broken_client)
    assert result.error is not None
    assert result.error.code == "ANTHROPIC_UNAVAILABLE"
    document = status(storage)
    assert document["lastError"] == {
        "code": "ANTHROPIC_UNAVAILABLE",
        "message": "run failed: RuntimeError: unexpected ***",
        "at": "2026-11-24T02:03:04Z",
    }
    assert document["keyCheck"] == "NOT_CHECKED"
    assert "run failed: unexpected RuntimeError" in caplog.text
    assert KEY not in caplog.text


def test_req_2162_22_unreadable_key_store_is_no_key(
    storage: Storage, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeAnthropic()
    config = make_config(
        AGENT_KEY_SOURCE="aws-secrets-manager",
        AGENT_KEY_AWS_SECRET_ID="absent/admin-key",
        AGENT_KEY_AWS_REGION="us-east-1",
    )
    result = go(config, storage, fake, clock)
    assert fake.requests == []
    assert result.error is None
    document = status(storage)
    assert (document["keyCheck"], document["lastError"]) == ("NOT_CHECKED", None)
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(message.startswith("Admin API key source aws-secrets-manager unreadable: ") for message in warnings)


def test_req_2162_22_listing_after_upload_fails_status_still_written(storage: Storage, clock: FakeClock) -> None:
    listings = 0
    real_list = storage.list_console

    def list_console(partition: str = "console/raw/") -> Any:
        nonlocal listings
        listings += 1
        if listings == 1:
            return real_list(partition)
        raise KeyError("Contents")

    puts = put_calls(storage)
    storage.list_console = list_console  # type: ignore[method-assign]
    result = go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, FakeAnthropic(), clock)
    assert listings == 2
    assert result.written == ["console/raw/2026-11/2026-11-10_2026-11-23_20261124T020304Z.json"]
    assert [path for path in puts if path.endswith("/status/agent.json")]
    document = status(storage)
    assert document["lastError"] == {
        "code": "ANTHROPIC_UNAVAILABLE",
        "message": "run failed: KeyError: 'Contents'",
        "at": "2026-11-24T02:03:04Z",
    }
    assert document["keyCheck"] == "OK"
    assert document["lastSuccessAt"] is None


@pytest.mark.parametrize("body", [b"<html>not json</html>", b'["not", "an", "object"]'])
def test_req_2162_22_unreadable_body_status(storage: Storage, clock: FakeClock, body: bytes) -> None:
    fake = FakeAnthropic({USERS: lambda request, index: httpx.Response(200, content=body)})
    go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, fake, clock)
    assert keys(storage) == []
    document = status(storage)
    assert document["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"
    assert document["lastError"]["message"] == "GET /v1/organizations/users returned a body that is not a JSON object"


def test_req_2162_22_bucket_error_from_listing_after_upload(storage: Storage, clock: FakeClock) -> None:
    real_list = storage.list_console
    listings: list[int] = []

    def list_console(partition: str = "console/raw/") -> Any:
        listings.append(1)
        if len(listings) == 1:
            return real_list(partition)
        raise BucketError("list of console/ failed: AccessDenied")

    puts = put_calls(storage)
    storage.list_console = list_console  # type: ignore[method-assign]
    result = go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, FakeAnthropic(), clock)
    assert len(listings) == 2
    assert len(result.written) == 1
    assert [path for path in puts if path.endswith("/status/agent.json")]
    assert status(storage)["lastError"] == {
        "code": "BUCKET_WRITE_FAILED",
        "message": "list of console/ failed: AccessDenied",
        "at": "2026-11-24T02:03:04Z",
    }


def test_req_2162_22_failed_listing_after_upload_keeps_the_earlier_listing(storage: Storage, clock: FakeClock) -> None:
    earlier = "console/raw/2026-11/2026-11-10_2026-11-22_20261123T020304Z.json"
    storage.put(
        earlier, json.dumps({"requests": [{"endpoint": ME, "pages": [{"id": "org-old", "name": "Old"}]}]}).encode()
    )
    [stored] = storage.list_console()
    real_list = storage.list_console
    listings: list[int] = []

    def list_console(partition: str = "console/raw/") -> Any:
        listings.append(1)
        if len(listings) == 1:
            return real_list(partition)
        raise KeyError("Contents")

    storage.list_console = list_console  # type: ignore[method-assign]
    result = go(make_config(), storage, FakeAnthropic(), clock)
    assert len(listings) == 2
    assert result.written
    document = status(storage)
    assert document["lastError"]["code"] == "ANTHROPIC_UNAVAILABLE"
    assert document["lastSuccessAt"] == stored.last_modified.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert (document["organizationId"], document["organizationName"]) == ("org-1", "Acme")


def _expected_console_bytes(start: date, end: date, kind: str, complete: bool) -> bytes:
    period = Period(start, end, kind, complete)
    requests = {
        endpoint: Fetched(endpoint, request_params(endpoint, start, end), [default_body(endpoint)])
        for endpoint in ENDPOINTS
    }
    return to_bytes(build_envelope(period, "org-1", NOW, requests))


def test_req_2162_05_large_period_spools_to_a_file_and_uploads_once(
    storage: Storage, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spool_dir = tmp_path / "tmp"
    spool_dir.mkdir()
    rolled: list[Any] = []
    real_temporary_file = tempfile.TemporaryFile

    def temporary_file(*args: Any, **kwargs: Any) -> Any:
        rolled.append(kwargs.get("dir"))
        return real_temporary_file(*args, **kwargs)

    monkeypatch.setattr(run_module, "SPOOL_BYTES", 256)
    monkeypatch.setattr(tempfile, "tempdir", str(spool_dir))
    monkeypatch.setattr(tempfile, "TemporaryFile", temporary_file)
    puts = put_calls(storage)
    result = go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, FakeAnthropic(), clock)
    assert result.error is None
    [path] = result.written
    assert rolled
    assert [item for item in puts if "/console/" in item] == [f"/{path}"]
    assert storage.get(path) == _expected_console_bytes(date(2026, 11, 10), date(2026, 11, 23), "BACKFILL", True)
    assert list(spool_dir.iterdir()) == []


def test_req_2162_05_unwritable_tmp_fails_the_run_without_a_file(
    storage: Storage, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def no_temporary_file(*args: Any, **kwargs: Any) -> Any:
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(run_module, "SPOOL_BYTES", 256)
    monkeypatch.setattr(tempfile, "TemporaryFile", no_temporary_file)
    puts = put_calls(storage)
    result = go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, FakeAnthropic(), clock)
    assert result.written == []
    assert [item for item in puts if "/console/" in item] == []
    assert status(storage)["lastError"]["message"] == "run failed: OSError: [Errno 30] Read-only file system"


def _list_prefixes(storage: Storage) -> list[str]:
    prefixes: list[str] = []
    storage.client.meta.events.register_first(
        "before-parameter-build.s3.ListObjectsV2", lambda params, **kw: prefixes.append(params["Prefix"])
    )
    return prefixes


def _status_from_a_full_console_listing(storage: Storage, document: dict[str, Any]) -> dict[str, Any]:
    """The status the agent wrote before, when it listed all of console/ after the run."""
    listed = storage.client.list_objects_v2(Bucket=BUCKET, Prefix="console/").get("Contents", [])
    agent_files = [item for item in listed if parse_file_name(item["Key"])]
    newest = max(agent_files, key=lambda item: item["LastModified"], default=None)
    return {
        **document,
        "lastSuccessAt": newest["LastModified"].strftime("%Y-%m-%dT%H:%M:%SZ") if newest else None,
    }


@pytest.mark.parametrize("fail_month", [None, 10])
def test_req_2162_05_listing_only_console_raw_and_written_partitions(
    storage: Storage, clock: FakeClock, fail_month: int | None
) -> None:
    storage.client.put_object(Bucket=BUCKET, Key="console/other/notes.json", Body=b"{}")
    storage.client.put_object(Bucket=BUCKET, Key="console/raw/2026-08/sub/folder.json", Body=b"{}")
    storage.put("console/raw/2026-08/2026-08-01_2026-08-31_20260901T010000Z.json", b'{"requests": []}')

    def fail_in_october(request: httpx.Request, index: int) -> httpx.Response:
        if fail_month and request.url.params["starting_at"].startswith(f"2026-{fail_month}-"):
            return httpx.Response(404)
        return httpx.Response(200, json=default_body(COST_REPORT))

    prefixes = _list_prefixes(storage)
    result = go(make_config(), storage, FakeAnthropic({COST_REPORT: fail_in_october}), clock)
    written_months = sorted({path.split("/")[2] for path in result.written})
    assert written_months == (["2026-09"] if fail_month else ["2026-09", "2026-10"])
    assert (result.error is not None) == bool(fail_month)
    assert prefixes == ["console/raw/"] + [f"console/raw/{month}/" for month in written_months]
    document = status(storage)
    assert document == _status_from_a_full_console_listing(storage, document)
    assert document["lastSuccessAt"] is not None


def test_req_2162_05_no_file_written_lists_once(storage: Storage, clock: FakeClock) -> None:
    prefixes = _list_prefixes(storage)
    go(make_config(), storage, FakeAnthropic({ME: lambda request, index: httpx.Response(401)}), clock)
    assert prefixes == ["console/raw/"]


USAGE_RECORDS = [
    usage_row(
        "2026-11-20",
        100,
        api_key_id="key_a",
        workspace_id="ws_1",
        model="claude-opus-5-5",
        service_tier="standard",
        context_window="0-200k",
        speed="standard",
        inference_geo="global",
    ),
    usage_row(
        "2026-11-20",
        40,
        account_id="user_1",
        model="claude-opus-5-5",
        service_tier="standard",
        context_window="0-200k",
        speed="standard",
        inference_geo="global",
    ),
    usage_row(
        "2026-11-21",
        7,
        api_key_id="key_a",
        workspace_id="ws_1",
        model="claude-opus-5-5",
        service_tier="batch",
        context_window="0-200k",
        speed="standard",
        inference_geo="global",
    ),
    usage_row(
        "2026-11-21",
        9,
        api_key_id="key_b",
        service_account_id="sa_1",
        model="claude-haiku-4-5",
        service_tier="standard",
        context_window="0-200k",
        speed="fast",
        inference_geo="not_available",
    ),
    usage_row(
        "2026-11-22",
        5,
        api_key_id="key_b",
        service_account_id="sa_1",
        model="claude-haiku-4-5",
        service_tier="standard",
        context_window="0-200k",
        speed="fast",
        inference_geo="not_available",
    ),
]


def _split_run(storage: Storage, clock: FakeClock, override: Override) -> tuple[RunResult, FakeAnthropic]:
    fake = FakeAnthropic({USAGE_REPORT: override})
    return go(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), storage, fake, clock), fake


def test_usage_split_into_one_request_per_combination(storage: Storage, clock: FakeClock) -> None:
    result, fake = _split_run(storage, clock, usage_response(USAGE_RECORDS))
    assert result.error is None
    [path] = keys(storage)
    document = read_json(storage, path)
    jsonschema.validate(document, schemas.CONSOLE_FILE)
    jsonschema.validate(document, schemas.PUBLISHED_CONSOLE_FILE)
    usage = [item.params for item in fake.requests if item.path == USAGE_REPORT]
    assert all(len(params["group_by[]"]) <= 5 for params in usage)
    assert [params["group_by[]"] for params in usage] == [
        ["service_tier", "context_window", "speed", "inference_geo"],
        *[["account_id", "api_key_id", "service_account_id", "workspace_id", "model"]] * 3,
    ]
    combinations = [
        ("batch", "0-200k", "standard", "global"),
        ("standard", "0-200k", "fast", "not_available"),
        ("standard", "0-200k", "standard", "global"),
    ]
    assert [item["params"] for item in document["usageDetail"]] == [
        json.loads(json.dumps(usage_detail_params(combination, date(2026, 11, 10), date(2026, 11, 23))))
        for combination in combinations
    ]
    assert all(item["endpoint"] == USAGE_REPORT for item in document["usageDetail"])
    standard_global = document["usageDetail"][2]["pages"][0]["data"]
    assert [bucket["starting_at"] for bucket in standard_global] == ["2026-11-20T00:00:00Z"]
    rows = standard_global[0]["results"]
    assert sorted((str(row["api_key_id"]), str(row["account_id"]), row["uncached_input_tokens"]) for row in rows) == [
        ("None", "user_1", 40),
        ("key_a", "None", 100),
    ]
    assert all(row["service_tier"] is None for row in rows)


def test_usage_without_records_needs_no_filtered_request(storage: Storage, clock: FakeClock) -> None:
    result, fake = _split_run(storage, clock, usage_response([]))
    assert result.error is None
    assert fake.paths().count(USAGE_REPORT) == 1
    [path] = keys(storage)
    assert read_json(storage, path)["usageDetail"] == []


def test_usage_combination_with_a_null_value_fails_the_run(storage: Storage, clock: FakeClock) -> None:
    records = [
        usage_row(
            "2026-11-20",
            3,
            api_key_id="key_a",
            service_tier="standard",
            context_window="0-200k",
            speed="standard",
            inference_geo=None,
        )
    ]
    result, fake = _split_run(storage, clock, usage_response(records))
    assert result.error is not None
    assert result.error.code == "ANTHROPIC_REQUEST_FAILED"
    assert "inference_geo" in result.error.message
    assert fake.paths().count(USAGE_REPORT) == 1
    assert keys(storage) == []
    assert status(storage)["lastError"]["code"] == "ANTHROPIC_REQUEST_FAILED"


def test_usage_parts_that_do_not_add_up_are_fetched_once_more(storage: Storage, clock: FakeClock) -> None:
    answer = usage_response(USAGE_RECORDS)
    changed = usage_response([*USAGE_RECORDS, USAGE_RECORDS[0]])

    def late_usage(request: httpx.Request, index: int) -> httpx.Response:
        return answer(request, index) if index == 0 else changed(request, index)

    result, fake = _split_run(storage, clock, late_usage)
    assert result.error is None
    [path] = keys(storage)
    document = read_json(storage, path)
    [grouped] = [item for item in document["requests"] if item["endpoint"] == USAGE_REPORT]
    first_day = [bucket for bucket in grouped["pages"][0]["data"] if bucket["starting_at"].startswith("2026-11-20")]
    assert [row["uncached_input_tokens"] for row in first_day[0]["results"]] == [100 + 40 + 100]
    assert fake.paths().count(USAGE_REPORT) == 2 * (1 + 3)
    assert fake.paths().count(ME) == 1


def test_usage_parts_that_do_not_add_up_twice_fail_the_run(storage: Storage, clock: FakeClock) -> None:
    answer = usage_response(USAGE_RECORDS)
    changed = usage_response([*USAGE_RECORDS, USAGE_RECORDS[0]])

    def filtered_usage_changes(request: httpx.Request, index: int) -> httpx.Response:
        filtered = "service_tiers[]" in request.url.params
        return changed(request, index) if filtered else answer(request, index)

    result, fake = _split_run(storage, clock, filtered_usage_changes)
    assert result.error is not None
    assert result.error.code == "ANTHROPIC_UNAVAILABLE"
    assert "standard/0-200k/standard/global" in result.error.message
    assert "2026-11-20" in result.error.message
    assert fake.paths().count(USAGE_REPORT) == 2 * (1 + 3)
    assert keys(storage) == []


def test_usage_page_the_agent_cannot_read_fails_the_run(storage: Storage, clock: FakeClock) -> None:
    result, _ = _split_run(storage, clock, lambda request, index: httpx.Response(200, json={"data": {}}))
    assert result.error is not None
    assert result.error.code == "ANTHROPIC_UNAVAILABLE"
    assert keys(storage) == []
