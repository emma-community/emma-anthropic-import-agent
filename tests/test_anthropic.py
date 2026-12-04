from datetime import date

import httpx
import pytest

from finops_anthropic_import_agent import anthropic
from finops_anthropic_import_agent.anthropic import (
    API_KEYS,
    COST_REPORT,
    ENDPOINTS,
    ME,
    USAGE_REPORT,
    USERS,
    WORKSPACES,
    AnthropicClient,
    usage_detail_params,
)
from finops_anthropic_import_agent.errors import RunError
from finops_anthropic_import_agent.masking import SecretValue
from tests.helpers import ALL_ENDPOINTS, KEY, MAX_GROUP_BY, FakeAnthropic, FakeClock

START, END = date(2026, 10, 1), date(2026, 10, 31)


def make(fake: FakeAnthropic, clock: FakeClock) -> AnthropicClient:
    return AnthropicClient(SecretValue(KEY), transport=fake.transport, sleep=clock.sleep)


def fetch_all(client: AnthropicClient) -> None:
    for endpoint in ENDPOINTS:
        client.fetch(endpoint, START, END)


def test_req_2032_01_six_requests_only(clock: FakeClock) -> None:
    fake = FakeAnthropic()
    fetch_all(make(fake, clock))
    assert fake.paths() == [
        "/v1/organizations/cost_report",
        "/v1/organizations/usage_report/messages",
        "/v1/organizations/users",
        "/v1/organizations/api_keys",
        "/v1/organizations/me",
        "/v1/organizations/workspaces",
    ]
    assert fake.paths() == ALL_ENDPOINTS
    assert {item.method for item in fake.requests} == {"GET"}
    for item in fake.requests:
        assert item.headers["anthropic-version"] == "2023-06-01"
        assert item.headers["x-api-key"] == KEY


def test_req_2032_01_cost_report_grouping(clock: FakeClock) -> None:
    fake = FakeAnthropic()
    make(fake, clock).fetch(COST_REPORT, START, END)
    params = fake.requests[0].params
    assert params["group_by[]"] == ["workspace_id", "description"]
    assert params["bucket_width"] == ["1d"]
    assert params["starting_at"] == ["2026-10-01T00:00:00Z"]
    assert params["ending_at"] == ["2026-11-01T00:00:00Z"]
    assert params["limit"] == ["31"]


def test_req_2032_01_usage_grouping(clock: FakeClock) -> None:
    fake = FakeAnthropic()
    make(fake, clock).fetch(USAGE_REPORT, START, END)
    params = fake.requests[0].params
    assert params["group_by[]"] == ["service_tier", "context_window", "speed", "inference_geo"]
    assert params["bucket_width"] == ["1d"]


def test_usage_detail_request_filters_one_combination(clock: FakeClock) -> None:
    fake = FakeAnthropic()
    combination = ("batch", "200k-1M", "fast", "us")
    params = usage_detail_params(combination, START, END)
    make(fake, clock).fetch(USAGE_REPORT, START, END, params=params)
    [request] = fake.requests
    assert request.params == {
        "starting_at": ["2026-10-01T00:00:00Z"],
        "ending_at": ["2026-11-01T00:00:00Z"],
        "bucket_width": ["1d"],
        "limit": ["31"],
        "group_by[]": ["account_id", "api_key_id", "service_account_id", "workspace_id", "model"],
        "service_tiers[]": ["batch"],
        "context_window[]": ["200k-1M"],
        "speeds[]": ["fast"],
        "inference_geos[]": ["us"],
    }


def test_usage_requests_stay_within_five_group_by_dimensions() -> None:
    assert len(anthropic.USAGE_SPLIT_GROUP_BY) <= MAX_GROUP_BY
    assert len(anthropic.USAGE_DETAIL_GROUP_BY) <= MAX_GROUP_BY
    assert set(anthropic.USAGE_SPLIT_GROUP_BY) | set(anthropic.USAGE_DETAIL_GROUP_BY) == {
        "account_id",
        "api_key_id",
        "service_account_id",
        "workspace_id",
        "model",
        "service_tier",
        "context_window",
        "speed",
        "inference_geo",
    }


def test_fake_rejects_more_than_five_group_by_dimensions(clock: FakeClock) -> None:
    params = {**usage_detail_params(("standard", "0-200k", "standard", "global"), START, END)}
    params["group_by[]"] = [*params["group_by[]"], "speed"]
    with pytest.raises(RunError) as error:
        make(FakeAnthropic(), clock).fetch(USAGE_REPORT, START, END, params=params)
    assert error.value.code == "ANTHROPIC_REQUEST_FAILED"
    assert "Cannot specify more than 5" in error.value.message


def test_req_2032_01_list_endpoint_parameters(clock: FakeClock) -> None:
    fake = FakeAnthropic()
    client = make(fake, clock)
    for endpoint in (USERS, API_KEYS, ME, WORKSPACES):
        client.fetch(endpoint, START, END)
    by_path = {item.path: item.params for item in fake.requests}
    assert by_path[USERS] == {"limit": ["1000"]}
    assert by_path[API_KEYS] == {"limit": ["1000"]}
    assert by_path[ME] == {}
    assert by_path[WORKSPACES] == {"include_archived": ["true"], "limit": ["1000"]}


def test_req_2032_01_base_url_fixed(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> None:
    for name in ("ANTHROPIC_BASE_URL", "AGENT_BASE_URL", "ANTHROPIC_HOST", "API_BASE", "ANTHROPIC_URL"):
        monkeypatch.setenv(name, "http://evil")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.url.scheme}://{request.url.host}")
        return httpx.Response(200, json={"id": "org-1"})

    client = AnthropicClient(SecretValue(KEY), transport=httpx.MockTransport(handler), sleep=clock.sleep)
    client.fetch(ME, START, END)
    assert seen == ["https://api.anthropic.com"]
    assert anthropic.BASE_URL == "https://api.anthropic.com"


def test_req_2032_01_no_write_method(clock: FakeClock) -> None:
    public = {name for name in dir(AnthropicClient) if not name.startswith("_")}
    assert public == {"close", "fetch"}
    client = make(FakeAnthropic(), clock)
    with pytest.raises(ValueError) as error:
        client.fetch("/v1/organizations/invites", START, END)
    assert str(error.value) == "/v1/organizations/invites is not one of the agent's requests"


def test_req_2032_02_report_paging(clock: FakeClock) -> None:
    def pages(request: httpx.Request, index: int) -> httpx.Response:
        body = {"data": [{"page": index}], "has_more": index < 2, "next_page": f"tok{index + 1}" if index < 2 else None}
        return httpx.Response(200, json=body)

    fake = FakeAnthropic({COST_REPORT: pages})
    fetched = make(fake, clock).fetch(COST_REPORT, START, END)
    assert len(fake.requests) == 3
    assert [item.params.get("page") for item in fake.requests] == [None, ["tok1"], ["tok2"]]
    first = {k: v for k, v in fake.requests[0].params.items()}
    for item in fake.requests[1:]:
        assert {k: v for k, v in item.params.items() if k != "page"} == first
    assert [page["data"] for page in fetched.pages] == [[{"page": 0}], [{"page": 1}], [{"page": 2}]]
    assert "page" not in fetched.params


def test_req_2032_02_list_paging(clock: FakeClock) -> None:
    def pages(request: httpx.Request, index: int) -> httpx.Response:
        if index == 0:
            return httpx.Response(200, json={"data": [{"id": "u1"}], "has_more": True, "last_id": "u1"})
        return httpx.Response(200, json={"data": [{"id": "u2"}], "has_more": False, "last_id": "u2"})

    fake = FakeAnthropic({USERS: pages})
    fetched = make(fake, clock).fetch(USERS, START, END)
    assert fake.requests[1].params == {"limit": ["1000"], "after_id": ["u1"]}
    assert len(fetched.pages) == 2
    assert "after_id" not in fetched.params


def test_req_2032_02_resume_at_failed_page(clock: FakeClock) -> None:
    def pages(request: httpx.Request, index: int) -> httpx.Response:
        page = request.url.params.get("page")
        if page is None:
            return httpx.Response(200, json={"data": [1], "has_more": True, "next_page": "tok1"})
        if index == 1:
            return httpx.Response(503, json={"error": "down"})
        return httpx.Response(200, json={"data": [2], "has_more": False})

    fake = FakeAnthropic({USAGE_REPORT: pages})
    fetched = make(fake, clock).fetch(USAGE_REPORT, START, END)
    assert [item.params.get("page") for item in fake.requests] == [None, ["tok1"], ["tok1"]]
    assert len(fetched.pages) == 2


def test_req_2032_02_incomplete_sequence_fails(clock: FakeClock) -> None:
    def pages(request: httpx.Request, index: int) -> httpx.Response:
        if index == 0:
            return httpx.Response(200, json={"has_more": True, "next_page": "tok1"})
        return httpx.Response(503)

    client = make(FakeAnthropic({COST_REPORT: pages}), clock)
    with pytest.raises(RunError) as error:
        client.fetch(COST_REPORT, START, END)
    assert error.value.code == "ANTHROPIC_UNAVAILABLE"


@pytest.mark.parametrize(
    ("endpoint", "body"),
    [
        (COST_REPORT, {"has_more": True}),
        (USAGE_REPORT, {"has_more": True, "next_page": ""}),
        (USERS, {"has_more": True}),
        (API_KEYS, {"has_more": True, "last_id": None}),
        (WORKSPACES, {"has_more": True}),
    ],
)
def test_req_2032_02_has_more_without_cursor_fails(clock: FakeClock, endpoint: str, body: dict) -> None:
    client = make(FakeAnthropic({endpoint: lambda request, index: httpx.Response(200, json=body)}), clock)
    with pytest.raises(RunError) as error:
        client.fetch(endpoint, START, END)
    assert error.value.code == "ANTHROPIC_REQUEST_FAILED"


def test_req_2032_09_retry_after_header(clock: FakeClock) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        if index == 0:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"id": "org-1"})

    make(FakeAnthropic({ME: respond}), clock).fetch(ME, START, END)
    assert clock.sleeps == [7.0]


def test_req_2032_09_default_wait_is_60_seconds(clock: FakeClock) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        return httpx.Response(503) if index == 0 else httpx.Response(200, json={"id": "org-1"})

    make(FakeAnthropic({ME: respond}), clock).fetch(ME, START, END)
    assert clock.sleeps == [60.0]


def test_req_2032_09_three_reattempts(clock: FakeClock) -> None:
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(503)})
    client = make(fake, clock)
    with pytest.raises(RunError):
        client.fetch(ME, START, END)
    assert len(fake.requests) == 4
    assert clock.sleeps == [60.0, 60.0, 60.0]


def test_req_2032_09_network_error_retried(clock: FakeClock) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        if index < 2:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"id": "org-1"})

    fetched = make(FakeAnthropic({ME: respond}), clock).fetch(ME, START, END)
    assert clock.sleeps == [60.0, 60.0]
    assert fetched.pages == [{"id": "org-1"}]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_req_2032_09_client_errors_not_retried(status: int, clock: FakeClock) -> None:
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(status)})
    client = make(fake, clock)
    with pytest.raises(RunError):
        client.fetch(ME, START, END)
    assert len(fake.requests) == 1
    assert clock.sleeps == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "ANTHROPIC_KEY_REJECTED"),
        (403, "ANTHROPIC_PERMISSION_DENIED"),
        (400, "ANTHROPIC_REQUEST_FAILED"),
        (404, "ANTHROPIC_REQUEST_FAILED"),
        (503, "ANTHROPIC_UNAVAILABLE"),
        (429, "ANTHROPIC_RATE_LIMITED"),
    ],
)
def test_req_2032_10_error_code_per_status(status: int, code: str, clock: FakeClock) -> None:
    fake = FakeAnthropic({USERS: lambda request, index: httpx.Response(status)})
    client = make(fake, clock)
    with pytest.raises(RunError) as error:
        client.fetch(USERS, START, END)
    assert error.value.code == code
    assert error.value.status == status


def test_req_2032_10_network_error_after_reattempts(clock: FakeClock) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        raise httpx.ConnectError("refused")

    client = make(FakeAnthropic({ME: respond}), clock)
    with pytest.raises(RunError) as error:
        client.fetch(ME, START, END)
    assert error.value.code == "ANTHROPIC_UNAVAILABLE"
    assert error.value.status is None


def test_req_2162_20_usage_grouping_has_speed_and_no_beta_header(clock: FakeClock) -> None:
    fake = FakeAnthropic()
    fetch_all(make(fake, clock))
    usage = next(item for item in fake.requests if item.path == USAGE_REPORT)
    assert usage.params["group_by[]"] == ["service_tier", "context_window", "speed", "inference_geo"]
    assert usage.params["bucket_width"] == ["1d"]
    for item in fake.requests:
        assert not [name for name in item.headers if name.lower() == "anthropic-beta"]


@pytest.mark.parametrize(
    ("endpoint", "cursor_key"),
    [(COST_REPORT, "next_page"), (USAGE_REPORT, "next_page"), (USERS, "last_id"), (WORKSPACES, "last_id")],
)
def test_req_2162_26_repeated_cursor_fails(clock: FakeClock, endpoint: str, cursor_key: str) -> None:
    cursors = ["c1", "c2", "c1"]

    def pages(request: httpx.Request, index: int) -> httpx.Response:
        return httpx.Response(200, json={"data": [index], "has_more": True, cursor_key: cursors[index]})

    fake = FakeAnthropic({endpoint: pages})
    with pytest.raises(RunError) as error:
        make(fake, clock).fetch(endpoint, START, END)
    assert error.value.code == "ANTHROPIC_UNAVAILABLE"
    assert error.value.status is None
    assert len(fake.requests) == 3


def test_req_2162_26_distinct_cursors_are_followed(clock: FakeClock) -> None:
    def pages(request: httpx.Request, index: int) -> httpx.Response:
        return httpx.Response(200, json={"data": [index], "has_more": index < 2, "next_page": f"c{index + 1}"})

    fetched = make(FakeAnthropic({COST_REPORT: pages}), clock).fetch(COST_REPORT, START, END)
    assert len(fetched.pages) == 3


def _undecodable(request: httpx.Request, index: int) -> httpx.Response:
    return httpx.Response(200, content=b"not gzip", headers={"Content-Encoding": "gzip"})


def test_req_2162_26_decoding_error_handled_like_network_error(clock: FakeClock) -> None:
    fake = FakeAnthropic({ME: _undecodable})
    with pytest.raises(RunError) as error:
        make(fake, clock).fetch(ME, START, END)
    assert error.value.code == "ANTHROPIC_UNAVAILABLE"
    assert error.value.status is None
    assert error.value.message == "GET /v1/organizations/me failed: DecodingError"
    assert len(fake.requests) == 4
    assert clock.sleeps == [60.0, 60.0, 60.0]


def test_req_2162_26_decoding_error_retried(clock: FakeClock) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        return _undecodable(request, index) if index == 0 else httpx.Response(200, json={"id": "org-1"})

    fetched = make(FakeAnthropic({ME: respond}), clock).fetch(ME, START, END)
    assert fetched.pages == [{"id": "org-1"}]
    assert clock.sleeps == [60.0]


@pytest.mark.parametrize(
    ("header", "wait"),
    [("inf", 60.0), ("nan", 60.0), ("-1", 60.0), ("abc", 60.0), ("0", 0.0), ("2.5", 2.5), ("86400", 86400.0)],
)
def test_req_2162_26_retry_after_values(clock: FakeClock, header: str, wait: float) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        if index == 0:
            return httpx.Response(429, headers={"Retry-After": header})
        return httpx.Response(200, json={"id": "org-1"})

    make(FakeAnthropic({ME: respond}), clock).fetch(ME, START, END)
    assert clock.sleeps == [wait]


@pytest.mark.parametrize("body", [b"<html>not json</html>", b"[1, 2]", b"[" * 200000, b'{"a":' * 200000])
def test_req_2162_22_unreadable_body_retried_then_unavailable(clock: FakeClock, body: bytes) -> None:
    fake = FakeAnthropic({ME: lambda request, index: httpx.Response(200, content=body)})
    with pytest.raises(RunError) as error:
        make(fake, clock).fetch(ME, START, END)
    assert error.value.code == "ANTHROPIC_UNAVAILABLE"
    assert error.value.status is None
    assert error.value.message == "GET /v1/organizations/me returned a body that is not a JSON object"
    assert len(fake.requests) == 4
    assert clock.sleeps == [60.0, 60.0, 60.0]


def test_req_2162_22_unreadable_body_recovers(clock: FakeClock) -> None:
    def respond(request: httpx.Request, index: int) -> httpx.Response:
        return httpx.Response(200, content=b"oops") if index == 0 else httpx.Response(200, json={"id": "org-1"})

    assert make(FakeAnthropic({ME: respond}), clock).fetch(ME, START, END).pages == [{"id": "org-1"}]
    assert clock.sleeps == [60.0]
