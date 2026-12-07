"""One agent run: plan the periods, fetch and write each, then write status/agent.json."""

import gzip
import json
import logging
import tempfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import IO, Any

from finops_anthropic_import_agent.anthropic import (
    BASE_URL,
    ENDPOINTS,
    ME,
    USAGE_REPORT,
    AnthropicClient,
    Fetched,
    request_params,
    usage_detail_params,
)
from finops_anthropic_import_agent.config import AgentConfig
from finops_anthropic_import_agent.errors import (
    ANTHROPIC_REQUEST_FAILED,
    ANTHROPIC_UNAVAILABLE,
    BucketError,
    RunError,
)
from finops_anthropic_import_agent.masking import SecretValue, install_log_masking, mask
from finops_anthropic_import_agent.planner import Period, parse_file_name, plan_refetch, plan_run
from finops_anthropic_import_agent.secrets import read_key
from finops_anthropic_import_agent.storage import STATUS_PATH, Storage, StoredObject, partition_of
from finops_anthropic_import_agent.usage import UsageMismatchError, UsageTotals, check_parts
from finops_anthropic_import_agent.writers import (
    KEY_NOT_CHECKED,
    KEY_OK,
    KEY_REJECTED,
    EnvelopeWriter,
    build_status,
    console_path,
    to_bytes,
)

logger = logging.getLogger(__name__)

# A console file is built in memory up to this size, then in a temporary file (TMPDIR or /tmp), and uploaded with one
# PutObject.
SPOOL_BYTES = 16 * 1024 * 1024

Clock = Callable[[], datetime]
ClientFactory = Callable[[SecretValue], AnthropicClient]
KeyReader = Callable[[AgentConfig], SecretValue | None]


@dataclass
class RunResult:
    error: RunError | None = None
    key_check: str = KEY_NOT_CHECKED
    written: list[str] = field(default_factory=list)


def default_client_factory(config: AgentConfig) -> ClientFactory:
    return lambda key: AnthropicClient(key, proxy=config.proxy_for(BASE_URL), ca_bundle=config.ca_bundle)


def default_key_reader(config: AgentConfig) -> SecretValue | None:
    return read_key(config.key_source, env=config.env, proxy_for=config.proxy_for, ca_bundle=config.ca_bundle)


def _unexpected(exc: Exception) -> RunError:
    """An exception the agent does not expect, recorded as a transient failure with a masked message."""
    return RunError(ANTHROPIC_UNAVAILABLE, f"run failed: {type(exc).__name__}: {mask(str(exc))[:200]}")


def _agent_files(files: list[StoredObject]) -> list[StoredObject]:
    return [item for item in files if parse_file_name(item.path)]


def _newest(files: list[StoredObject]) -> StoredObject | None:
    return max(_agent_files(files), key=lambda item: item.last_modified, default=None)


def _organization(storage: Storage, newest: StoredObject | None) -> tuple[str | None, str | None]:
    """The organization of the newest console file, read from its `me` page."""
    if newest is None:
        return None, None
    body = storage.get(newest.path)
    if newest.path.endswith(".gz"):
        body = gzip.decompress(body)
    document = json.loads(body)
    for request in document.get("requests", []):
        if request.get("endpoint") == ME and request.get("pages"):
            page = request["pages"][0]
            return page.get("id"), page.get("name")
    return None, None


def _tee(
    envelope: EnvelopeWriter, totals: UsageTotals, combination: tuple[str, ...] | None = None
) -> Callable[[dict[str, Any]], None]:
    def on_page(page: dict[str, Any]) -> None:
        envelope.page(page)
        totals.add_page(page, combination)

    return on_page


class _Run:
    def __init__(self, config: AgentConfig, storage: Storage, now: Clock, make_client: ClientFactory) -> None:
        self.config = config
        self.storage = storage
        self.now = now
        self.make_client = make_client
        self.result = RunResult()
        self.error_at: datetime | None = None
        self.organization_id: str | None = None
        self.organization_name: str | None = None

    def fail(self, error: RunError) -> None:
        if self.result.error is None:
            self.result.error = error
            self.error_at = self.now()
        if error.status in (401, 403):
            self.result.key_check = KEY_REJECTED

    def read_organization(self, client: AnthropicClient, start: date, end: date) -> tuple[Fetched, str]:
        fetched = client.fetch(ME, start, end)
        organization = fetched.pages[0]
        organization_id = organization.get("id")
        if not isinstance(organization_id, str) or not organization_id:
            raise RunError(ANTHROPIC_REQUEST_FAILED, f"GET {ME} returned no organization id")
        self.organization_id = organization_id
        self.organization_name = organization.get("name")
        self.result.key_check = KEY_OK
        return fetched, organization_id

    def write_period(self, client: AnthropicClient, period: Period, fetched_at: datetime) -> None:
        """Fetch the period page by page into the file body, and upload it only when every request is complete.

        When the usage parts do not add up, the period is fetched once more before the run fails.
        """
        me, organization_id = self.read_organization(client, period.start, period.end)
        path = console_path(period, fetched_at)
        for last_attempt in (False, True):
            with tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES) as body:
                try:
                    self.fetch_period(client, period, fetched_at, me, organization_id, body)
                except UsageMismatchError as exc:
                    if last_attempt:
                        raise
                    logger.warning("fetching the period again: %s", exc.message)
                    continue
                body.seek(0)
                self.storage.put(path, body)
                break
        self.result.written.append(path)

    def fetch_period(
        self,
        client: AnthropicClient,
        period: Period,
        fetched_at: datetime,
        me: Fetched,
        organization_id: str,
        body: IO[bytes],
    ) -> None:
        envelope = EnvelopeWriter(body, period, organization_id, fetched_at)
        grouped = UsageTotals()
        for endpoint in ENDPOINTS:
            params = me.params if endpoint == ME else request_params(endpoint, period.start, period.end)
            envelope.start_request(endpoint, params)
            if endpoint == ME:
                for page in me.pages:
                    envelope.page(page)
            elif endpoint == USAGE_REPORT:
                client.fetch(endpoint, period.start, period.end, on_page=_tee(envelope, grouped))
            else:
                client.fetch(endpoint, period.start, period.end, on_page=envelope.page)
            envelope.end_request()
        self.write_usage_detail(client, period, envelope, grouped)
        envelope.finish()

    def write_usage_detail(
        self, client: AnthropicClient, period: Period, envelope: EnvelopeWriter, grouped: UsageTotals
    ) -> None:
        """One usage request per combination the grouped usage request returned, then the check that they add up."""
        envelope.start_usage_detail()
        parts = UsageTotals()
        for combination in grouped.combinations():
            params = usage_detail_params(combination, period.start, period.end)
            envelope.start_request(USAGE_REPORT, params)
            client.fetch(
                USAGE_REPORT, period.start, period.end, on_page=_tee(envelope, parts, combination), params=params
            )
            envelope.end_request()
        check_parts(grouped, parts)

    def fetch_periods(self, periods: list[Period], key: SecretValue, started: datetime) -> None:
        """Fetch and write each period; every file of the run carries the run's start as its fetch time.

        The bucket contract defines fetchedAt as the run's fetch time, and the planner relies on a file that
        reaches yesterday ending on the day before its fetchedAt, also when the run crosses midnight UTC.
        """
        client = self.make_client(key)
        try:
            if not periods:
                # Nothing to import yet (backfill start date is today): still check the key and report the organization.
                today = started.astimezone(UTC).date()
                self.read_organization(client, today, today)
            for period in periods:
                self.write_period(client, period, started)
        finally:
            client.close()

    def refreshed_listing(self, files: list[StoredObject]) -> list[StoredObject]:
        """The listing from before the run with the partitions this run wrote to listed again."""
        written = sorted({partition_of(path) for path in self.result.written})
        kept = [item for item in files if not any(item.path.startswith(partition) for partition in written)]
        for partition in written:
            kept += self.storage.list_console(partition)
        return kept

    def carried_organization(self, files: list[StoredObject]) -> None:
        try:
            self.organization_id, self.organization_name = _organization(self.storage, _newest(files))
        except BucketError as exc:
            self.fail(exc)
        except ValueError, AttributeError, TypeError, OSError, EOFError, zlib.error:
            logger.warning("the newest console file has no readable organization")

    def write_status(self, started: datetime, files: list[StoredObject]) -> None:
        if self.result.written:
            try:
                files = self.refreshed_listing(files)
            except BucketError as exc:
                self.fail(exc)
            except Exception as exc:  # the status is still written, from the listing taken before the run
                logger.exception("listing console/ after the run failed: unexpected %s", type(exc).__name__)
                self.fail(_unexpected(exc))
        newest = _newest(files)
        error = self.result.error
        status = build_status(
            organization_id=self.organization_id,
            organization_name=self.organization_name,
            backfill_start_date=self.config.backfill_start.isoformat(),
            key_check=self.result.key_check,
            last_run_at=started,
            last_success_at=newest.last_modified if newest else None,
            error=(error.code, error.message, self.error_at or started) if error else None,
        )
        try:
            self.storage.put(STATUS_PATH, to_bytes(status))
        except BucketError as exc:
            self.fail(exc)
            logger.exception("status/agent.json not written")


def run_once(
    config: AgentConfig,
    storage: Storage,
    *,
    now: Clock,
    refetch_from: date | None = None,
    make_client: ClientFactory | None = None,
    key_reader: KeyReader | None = None,
) -> RunResult:
    install_log_masking()
    run = _Run(config, storage, now, make_client or default_client_factory(config))
    started = now()
    today = started.astimezone(UTC).date()
    files: list[StoredObject] = []
    try:
        files = storage.list_console()
        key = (key_reader or default_key_reader)(config)
        if key is None:
            logger.info("no Admin API key is stored; nothing is requested")
        else:
            periods = (
                plan_refetch(refetch_from, today)
                if refetch_from
                else plan_run([item.path for item in files], config.backfill_start, today)
            )
            run.fetch_periods(periods, key, started)
    except RunError as exc:
        logger.exception("run failed: %s", exc.code)
        run.fail(exc)
    except Exception as exc:  # an unexpected failure is still reported in status/agent.json
        logger.exception("run failed: unexpected %s", type(exc).__name__)
        run.fail(_unexpected(exc))
    if run.organization_id is None and files:
        run.carried_organization(files)
    run.write_status(started, files)
    return run.result
