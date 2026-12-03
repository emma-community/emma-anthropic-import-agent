"""Readers for the Admin API key sources."""

import logging
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import boto3
import botocore.httpsession
import botocore.session
from botocore.config import Config as BotoConfig

from finops_anthropic_import_agent.errors import ConfigError
from finops_anthropic_import_agent.masking import SecretValue, mask

logger = logging.getLogger(__name__)

SOURCE_ENV = "env"
SOURCE_FILE = "file"
SOURCE_AWS = "aws-secrets-manager"
SOURCE_AZURE = "azure-key-vault"
SOURCES = (SOURCE_ENV, SOURCE_FILE, SOURCE_AWS, SOURCE_AZURE)
ALLOWED_FILE_MODES = (0o600, 0o400)
AZURE_LOGIN_URL = "https://login.microsoftonline.com"

ProxyFor = Callable[[str], str | None]


@dataclass(frozen=True)
class KeySource:
    kind: str
    env_var: str = ""
    file_path: str = ""
    aws_secret_id: str = ""
    aws_region: str = ""
    azure_vault_url: str = ""
    azure_secret_name: str = ""


def _open_key_file(path: str) -> int:
    """Open the key file and check the opened file, not the path: a regular file with mode 0600 or 0400.

    The descriptor is what gets read, so the file cannot be swapped between the check and the read.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ConfigError(f"key file {path} is not a regular file")
        mode = stat.S_IMODE(info.st_mode)
        if mode not in ALLOWED_FILE_MODES:
            raise ConfigError(f"key file {path} has mode {mode:04o}; it must be 0600 or 0400")
    except BaseException:
        os.close(fd)
        raise
    return fd


def check_key_file_mode(path: str) -> None:
    """An existing key file must be readable only by the agent user."""
    try:
        fd = _open_key_file(path)
    except FileNotFoundError:
        return
    os.close(fd)


def read_key_file(path: str) -> str:
    """The content of the key file, read from the descriptor whose mode was checked."""
    with os.fdopen(_open_key_file(path), encoding="utf-8") as handle:
        return handle.read()


def _clean(value: str | None) -> SecretValue | None:
    value = (value or "").strip()
    return SecretValue(value) if value else None


def _proxies(proxy: str | None) -> dict[str, str]:
    return {"https": proxy} if proxy else {}


def _aws_session(region: str, proxy_for: ProxyFor, ca_bundle: str | None) -> boto3.Session:
    """A session whose clients use the agent's CA bundle and proxy settings, including the STS clients its credential
    providers create (web identity, assume role). With no AGENT_CA_BUNDLE the bundle is botocore's default one, so
    AWS_CA_BUNDLE and REQUESTS_CA_BUNDLE have no effect; proxies are never taken from the environment."""
    core = botocore.session.get_session()
    core.set_config_variable("region", region)
    core.set_config_variable("ca_bundle", ca_bundle or botocore.httpsession.get_cert_path(True))
    core.set_default_client_config(BotoConfig(proxies=_proxies(proxy_for(f"https://sts.{region}.amazonaws.com"))))
    return boto3.Session(botocore_session=core)


def _read_aws(source: KeySource, proxy_for: ProxyFor, ca_bundle: str | None) -> str | None:
    proxy = proxy_for(f"https://secretsmanager.{source.aws_region}.amazonaws.com")
    client = _aws_session(source.aws_region, proxy_for, ca_bundle).client(
        "secretsmanager",
        region_name=source.aws_region,
        config=BotoConfig(proxies=_proxies(proxy)),
        verify=ca_bundle or True,
    )
    response = client.get_secret_value(SecretId=source.aws_secret_id)
    secret: str | None = response.get("SecretString")
    return secret


def _azure_options(url: str, proxy_for: ProxyFor, ca_bundle: str | None) -> dict[str, Any]:
    options: dict[str, Any] = {"proxies": _proxies(proxy_for(url)), "use_env_settings": False}
    if ca_bundle:
        options["connection_verify"] = ca_bundle
    return options


def azure_credential(proxy_for: ProxyFor, ca_bundle: str | None) -> Any:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential(**_azure_options(AZURE_LOGIN_URL, proxy_for, ca_bundle))


def _read_azure(source: KeySource, proxy_for: ProxyFor, ca_bundle: str | None) -> str | None:
    from azure.keyvault.secrets import SecretClient

    client = SecretClient(
        vault_url=source.azure_vault_url,
        credential=azure_credential(proxy_for, ca_bundle),
        **_azure_options(source.azure_vault_url, proxy_for, ca_bundle),
    )
    value: str | None = client.get_secret(source.azure_secret_name).value
    return value


def read_key(
    source: KeySource,
    *,
    env: Mapping[str, str],
    proxy_for: ProxyFor,
    ca_bundle: str | None = None,
) -> SecretValue | None:
    """Return the key, or None when no key is stored or the store cannot be read."""
    try:
        if source.kind == SOURCE_ENV:
            return _clean(env.get(source.env_var))
        if source.kind == SOURCE_FILE:
            return _clean(read_key_file(source.file_path))
        if source.kind == SOURCE_AWS:
            return _clean(_read_aws(source, proxy_for, ca_bundle))
        if source.kind == SOURCE_AZURE:
            return _clean(_read_azure(source, proxy_for, ca_bundle))
    except FileNotFoundError:
        logger.info("no Admin API key stored in %s", source.file_path)
        return None
    except Exception as exc:  # any store failure means "no key available"
        logger.warning("Admin API key source %s unreadable: %s", source.kind, mask(f"{type(exc).__name__}: {exc}"))
        return None
    raise ConfigError(f"unknown key source {source.kind}")
