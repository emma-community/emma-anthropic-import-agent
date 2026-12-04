"""Read-only client for the six Anthropic Admin API requests the agent is allowed to make."""

import math
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx

from finops_anthropic_import_agent.errors import (
    ANTHROPIC_KEY_REJECTED,
    ANTHROPIC_PERMISSION_DENIED,
    ANTHROPIC_RATE_LIMITED,
    ANTHROPIC_REQUEST_FAILED,
    ANTHROPIC_UNAVAILABLE,
    RunError,
)
from finops_anthropic_import_agent.masking import SecretValue, mask

BASE_URL = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"

COST_REPORT = "/v1/organizations/cost_report"
USAGE_REPORT = "/v1/organizations/usage_report/messages"
USERS = "/v1/organizations/users"
API_KEYS = "/v1/organizations/api_keys"
ME = "/v1/organizations/me"
WORKSPACES = "/v1/organizations/workspaces"
ENDPOINTS = (COST_REPORT, USAGE_REPORT, USERS, API_KEYS, ME, WORKSPACES)

COST_GROUP_BY = ("workspace_id", "description")
# The usage report accepts at most 5 group_by[] dimensions (HTTP 400 above that). The first usage request groups by
# USAGE_SPLIT_GROUP_BY; each combination of values it returns is requested again, filtered to that combination through
# USAGE_SPLIT_FILTERS and grouped by USAGE_DETAIL_GROUP_BY.
USAGE_SPLIT_GROUP_BY = ("service_tier", "context_window", "speed", "inference_geo")
USAGE_SPLIT_FILTERS = {
    "service_tier": "service_tiers[]",
    "context_window": "context_window[]",
    "speed": "speeds[]",
    "inference_geo": "inference_geos[]",
}
USAGE_DETAIL_GROUP_BY = ("account_id", "api_key_id", "service_account_id", "workspace_id", "model")
BUCKET_WIDTH = "1d"
REPORT_LIMIT = 31
LIST_LIMIT = 1000
MAX_RETRIES = 3
DEFAULT_WAIT_SECONDS = 60
TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class Fetched:
    """One request with the query parameters of its first page and every response body in page order."""

    endpoint: str
    params: dict[str, Any]
    pages: list[dict[str, Any]]


def _report_range(start: date, end: date) -> dict[str, Any]:
    return {
        "starting_at": f"{start.isoformat()}T00:00:00Z",
        "ending_at": f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z",
        "bucket_width": BUCKET_WIDTH,
        "limit": REPORT_LIMIT,
    }


def request_params(endpoint: str, start: date, end: date) -> dict[str, Any]:
    """Query parameters of the first page of `endpoint` for the inclusive period `start`..`end`."""
    if endpoint == COST_REPORT:
        return {**_report_range(start, end), "group_by[]": list(COST_GROUP_BY)}
    if endpoint == USAGE_REPORT:
        return {**_report_range(start, end), "group_by[]": list(USAGE_SPLIT_GROUP_BY)}
    if endpoint == WORKSPACES:
        return {"include_archived": "true", "limit": LIST_LIMIT}
    if endpoint in (USERS, API_KEYS):
        return {"limit": LIST_LIMIT}
    return {}


def usage_detail_params(combination: tuple[str, ...], start: date, end: date) -> dict[str, Any]:
    """Query parameters of the first page of the usage request filtered to one combination of USAGE_SPLIT_GROUP_BY."""
    pairs = zip(USAGE_SPLIT_GROUP_BY, combination, strict=True)
    filters = {USAGE_SPLIT_FILTERS[name]: [value] for name, value in pairs}
    return {**_report_range(start, end), "group_by[]": list(USAGE_DETAIL_GROUP_BY), **filters}


def _next_cursor(endpoint: str, body: dict[str, Any]) -> tuple[str, Any] | None:
    if not body.get("has_more"):
        return None
    if endpoint in (COST_REPORT, USAGE_REPORT):
        name, key = "page", "next_page"
    elif endpoint in (USERS, API_KEYS, WORKSPACES):
        name, key = "after_id", "last_id"
    else:
        return None
    token = body.get(key)
    if not token:
        raise RunError(ANTHROPIC_REQUEST_FAILED, f"GET {endpoint} reported more pages without {key}")
    return name, token


def _retry_wait(response: httpx.Response | None) -> float:
    """Seconds to wait before the next attempt: `Retry-After` as sent, or 60 when it is absent or not a number >= 0."""
    if response is not None:
        value = response.headers.get("Retry-After")
        if value is not None:
            try:
                seconds = float(value)
            except ValueError:
                seconds = -1.0
            if math.isfinite(seconds) and seconds >= 0:
                return seconds
    return float(DEFAULT_WAIT_SECONDS)


def _failure(path: str, response: httpx.Response | None, cause: Exception | None) -> RunError:
    if response is None:
        return RunError(ANTHROPIC_UNAVAILABLE, f"GET {path} failed: {type(cause).__name__}")
    status = response.status_code
    detail = mask(response.text)[:200]
    text = f"GET {path} returned HTTP {status}: {detail}"
    if status == 401:
        code = ANTHROPIC_KEY_REJECTED
    elif status == 403:
        code = ANTHROPIC_PERMISSION_DENIED
    elif status == 429:
        code = ANTHROPIC_RATE_LIMITED
    elif status >= 500:
        code = ANTHROPIC_UNAVAILABLE
    else:
        code = ANTHROPIC_REQUEST_FAILED
    return RunError(code, text, status)


def _json_object(response: httpx.Response) -> dict[str, Any] | None:
    """The body as a JSON object, or None when it is not JSON or not an object."""
    try:
        body = response.json()
    except ValueError, RecursionError:  # RecursionError: nesting deeper than the JSON parser allows
        return None
    return body if isinstance(body, dict) else None


class AnthropicClient:
    def __init__(
        self,
        key: SecretValue,
        *,
        proxy: str | None = None,
        ca_bundle: str | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._sleep = sleep
        self._http = httpx.Client(
            base_url=BASE_URL,
            headers={"x-api-key": key.reveal(), "anthropic-version": ANTHROPIC_VERSION},
            trust_env=False,
            proxy=proxy,
            verify=ssl.create_default_context(cafile=ca_bundle) if ca_bundle else True,
            transport=transport,
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def _get_page(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        """One page, re-attempted up to MAX_RETRIES times for HTTP 429, HTTP 5xx, any httpx error and a 2xx body that
        is not a JSON object."""
        for attempt in range(MAX_RETRIES + 1):
            response: httpx.Response | None = None
            cause: Exception | None = None
            try:
                response = self._http.get(path, params=params)
            except httpx.HTTPError as exc:
                cause = exc
            if response is not None and response.is_success:
                body = _json_object(response)
                if body is not None:
                    return body
                if attempt == MAX_RETRIES:
                    raise RunError(ANTHROPIC_UNAVAILABLE, f"GET {path} returned a body that is not a JSON object")
                self._sleep(float(DEFAULT_WAIT_SECONDS))
                continue
            transient = response is None or response.status_code == 429 or response.status_code >= 500
            if not transient or attempt == MAX_RETRIES:
                raise _failure(path, response, cause)
            self._sleep(_retry_wait(response))
        raise AssertionError("unreachable")  # pragma: no cover

    def fetch(
        self,
        endpoint: str,
        start: date,
        end: date,
        on_page: Callable[[dict[str, Any]], None] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Fetched:
        """Fetch every page of one of the six endpoints for the period, with `params` in place of `request_params`.

        With `on_page`, each page is handed to it in order and not kept, and the result has no pages.
        """
        if endpoint not in ENDPOINTS:
            raise ValueError(f"{endpoint} is not one of the agent's requests")
        first = params if params is not None else request_params(endpoint, start, end)
        params = dict(first)
        pages: list[dict[str, Any]] = []
        cursors: set[str] = set()
        while True:
            body = self._get_page(endpoint, params)
            if on_page is None:
                pages.append(body)
            else:
                on_page(body)
            cursor = _next_cursor(endpoint, body)
            if cursor is None:
                return Fetched(endpoint, first, pages)
            if str(cursor[1]) in cursors:
                raise RunError(
                    ANTHROPIC_UNAVAILABLE, f"GET {endpoint} repeated the {cursor[0]} cursor of an earlier page"
                )
            cursors.add(str(cursor[1]))
            params = {**first, cursor[0]: cursor[1]}
