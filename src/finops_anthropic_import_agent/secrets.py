"""Readers for the Admin API key sources."""

import logging
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import boto3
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


def check_key_file_mode(path: str) -> None:
    """An existing key file must be readable only by the agent user."""
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        return
    if mode not in ALLOWED_FILE_MODES:
        raise ConfigError(f"key file {path} has mode {mode:04o}; it must be 0600 or 0400")


def _clean(value: str | None) -> SecretValue | None:
    value = (value or "").strip()
    return SecretValue(value) if value else None


def _proxies(proxy: str | None) -> dict[str, str]:
    return {"https": proxy} if proxy else {}


def _read_aws(source: KeySource, proxy_for: ProxyFor, ca_bundle: str | None) -> str | None:
    proxy = proxy_for(f"https://secretsmanager.{source.aws_region}.amazonaws.com")
    client = boto3.client(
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
            return _clean(Path(source.file_path).read_text(encoding="utf-8"))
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
