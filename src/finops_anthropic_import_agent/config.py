"""Configuration from environment variables, validated at start."""

import hashlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, time
from fnmatch import fnmatch
from urllib.parse import urlsplit

from finops_anthropic_import_agent.errors import ConfigError
from finops_anthropic_import_agent.masking import SecretValue
from finops_anthropic_import_agent.secrets import (
    SOURCE_AWS,
    SOURCE_AZURE,
    SOURCE_ENV,
    SOURCE_FILE,
    SOURCES,
    KeySource,
    check_key_file_mode,
)
from finops_anthropic_import_agent.storage import DEFAULT_REGION, BucketSettings, Resolver, validate_endpoint

KEY_SOURCE = "AGENT_KEY_SOURCE"
KEY_ENV_VAR = "AGENT_KEY_ENV_VAR"
KEY_FILE = "AGENT_KEY_FILE"
KEY_AWS_SECRET_ID = "AGENT_KEY_AWS_SECRET_ID"  # noqa: S105
KEY_AWS_REGION = "AGENT_KEY_AWS_REGION"
KEY_AZURE_VAULT_URL = "AGENT_KEY_AZURE_VAULT_URL"
KEY_AZURE_SECRET_NAME = "AGENT_KEY_AZURE_SECRET_NAME"  # noqa: S105
BUCKET_ENDPOINT = "AGENT_BUCKET_ENDPOINT_URL"
BUCKET_REGION = "AGENT_BUCKET_REGION"
BUCKET_VIRTUAL_HOSTED = "AGENT_BUCKET_VIRTUAL_HOSTED"
BUCKET_NAME = "AGENT_BUCKET_NAME"
BUCKET_PREFIX = "AGENT_BUCKET_PREFIX"
BUCKET_ACCESS_KEY_ID = "AGENT_BUCKET_ACCESS_KEY_ID"
BUCKET_SECRET_ACCESS_KEY = "AGENT_BUCKET_SECRET_ACCESS_KEY"  # noqa: S105
BACKFILL_START_DATE = "AGENT_BACKFILL_START_DATE"
RUN_TIME = "AGENT_RUN_TIME"
CA_BUNDLE = "AGENT_CA_BUNDLE"
HTTPS_PROXY = "HTTPS_PROXY"
HTTP_PROXY = "HTTP_PROXY"
NO_PROXY = "NO_PROXY"
DEFAULT_KEY_ENV_VAR = "ANTHROPIC_ADMIN_API_KEY"

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RUN_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off", ""}


@dataclass(frozen=True)
class AgentConfig:
    key_source: KeySource
    bucket: BucketSettings
    backfill_start: date
    run_time: time
    ca_bundle: str | None = None
    env: Mapping[str, str] = field(default_factory=dict, repr=False)

    def proxy_for(self, url: str) -> str | None:
        return proxy_for(url, self.env)


def parse_day(value: str, name: str) -> date:
    if not _DAY.match(value):
        raise ConfigError(f"{name} must be a date as YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a date as YYYY-MM-DD") from exc


def proxy_for(url: str, env: Mapping[str, str] | None = None) -> str | None:
    """The proxy for `url` from HTTPS_PROXY, HTTP_PROXY and NO_PROXY (upper case only), or None."""
    env = os.environ if env is None else env
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    for raw_entry in env.get(NO_PROXY, "").split(","):
        entry = raw_entry.strip().lower()
        if not entry:
            continue
        if entry == "*" or fnmatch(host, entry) or host == entry.lstrip(".") or host.endswith("." + entry.lstrip(".")):
            return None
    proxy = env.get(HTTPS_PROXY) if parts.scheme == "https" else env.get(HTTP_PROXY)
    return proxy or None


def default_run_time(endpoint_url: str, bucket: str, prefix: str) -> time:
    """A minute between 00:00 and 05:59 UTC, stable for one installation."""
    digest = hashlib.sha256(f"{endpoint_url}\n{bucket}\n{prefix}".encode()).digest()
    minute_of_day = int.from_bytes(digest[:4], "big") % 360
    return time(minute_of_day // 60, minute_of_day % 60)


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is required")
    return value


def _key_source(env: Mapping[str, str], force_file: bool) -> KeySource:
    kind = SOURCE_FILE if force_file else env.get(KEY_SOURCE, "").strip()
    if kind not in SOURCES:
        raise ConfigError(f"{KEY_SOURCE} must be one of {', '.join(SOURCES)}")
    if kind == SOURCE_ENV:
        return KeySource(kind, env_var=env.get(KEY_ENV_VAR, "").strip() or DEFAULT_KEY_ENV_VAR)
    if kind == SOURCE_FILE:
        return KeySource(kind, file_path=_required(env, KEY_FILE))
    if kind == SOURCE_AWS:
        return KeySource(
            kind, aws_secret_id=_required(env, KEY_AWS_SECRET_ID), aws_region=_required(env, KEY_AWS_REGION)
        )
    if kind == SOURCE_AZURE:
        vault_url = _required(env, KEY_AZURE_VAULT_URL)
        if not vault_url.startswith("https://"):
            raise ConfigError(f"{KEY_AZURE_VAULT_URL} must start with https://")
        return KeySource(kind, azure_vault_url=vault_url, azure_secret_name=_required(env, KEY_AZURE_SECRET_NAME))
    raise ConfigError(f"unknown key source {kind}")  # pragma: no cover


def _flag(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false")


def load_config(
    env: Mapping[str, str],
    today: date,
    *,
    resolver: Resolver | None = None,
    check_key_file: bool = True,
    force_file_source: bool = False,
) -> AgentConfig:
    """Read and validate the settings; any problem raises ConfigError before a request is made."""
    key_source = _key_source(env, force_file_source)
    if check_key_file and key_source.kind == SOURCE_FILE:
        check_key_file_mode(key_source.file_path)

    endpoint = _required(env, BUCKET_ENDPOINT)
    validate_endpoint(endpoint, resolver)
    bucket_name = _required(env, BUCKET_NAME)
    prefix = env.get(BUCKET_PREFIX, "")
    secret_access_key = _required(env, BUCKET_SECRET_ACCESS_KEY)
    SecretValue(secret_access_key)
    bucket = BucketSettings(
        endpoint_url=endpoint,
        bucket=bucket_name,
        access_key_id=_required(env, BUCKET_ACCESS_KEY_ID),
        secret_access_key=secret_access_key,
        region=env.get(BUCKET_REGION, "").strip() or DEFAULT_REGION,
        virtual_hosted=_flag(env, BUCKET_VIRTUAL_HOSTED),
        prefix=prefix,
    )

    backfill_start = parse_day(_required(env, BACKFILL_START_DATE), BACKFILL_START_DATE)
    if backfill_start > today:
        raise ConfigError(f"{BACKFILL_START_DATE} must not be after today (UTC)")

    configured_time = env.get(RUN_TIME, "").strip()
    if configured_time:
        match = _RUN_TIME.match(configured_time)
        if not match:
            raise ConfigError(f"{RUN_TIME} must be HH:MM (UTC)")
        run_time = time(int(match.group(1)), int(match.group(2)))
    else:
        run_time = default_run_time(endpoint, bucket_name, prefix)

    ca_bundle = env.get(CA_BUNDLE, "").strip() or None
    if ca_bundle and not (os.path.isfile(ca_bundle) and os.access(ca_bundle, os.R_OK)):
        raise ConfigError(f"{CA_BUNDLE} must name a readable file")

    return AgentConfig(
        key_source=key_source,
        bucket=bucket,
        backfill_start=backfill_start,
        run_time=run_time,
        ca_bundle=ca_bundle,
        env=dict(env),
    )
