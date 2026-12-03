"""One S3 client for any S3-compatible storage: ListObjectsV2, GetObject and PutObject only."""

import ipaddress
import re
import socket
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import IO, Any, cast
from urllib.parse import urlsplit

import boto3
from botocore.awsrequest import AWSHTTPSConnection, AWSHTTPSConnectionPool
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError, HTTPClientError

from finops_anthropic_import_agent.errors import BucketError, ConfigError

DEFAULT_REGION = "us-east-1"
CONSOLE_PREFIX = "console/raw/"
STATUS_PATH = "status/agent.json"
_CONSOLE_OBJECT = re.compile(r"^console/raw/\d{4}-\d{2}/[^/]+\.json(\.gz)?$")

Resolver = Callable[..., list[Any]]
EndpointValidator = Callable[[str], None]


@dataclass(frozen=True)
class BucketSettings:
    endpoint_url: str
    bucket: str
    access_key_id: str
    secret_access_key: str = field(repr=False)
    region: str = DEFAULT_REGION
    virtual_hosted: bool = False
    prefix: str = ""


@dataclass(frozen=True)
class StoredObject:
    path: str
    last_modified: datetime


def join_key(prefix: str, path: str) -> str:
    """Join the path prefix and a layout path by one `/` whatever slashes the prefix has."""
    parts = [prefix.strip("/"), path.lstrip("/")]
    return "/".join(part for part in parts if part)


def validate_endpoint(url: str, resolver: Resolver | None = None) -> None:
    """Reject an endpoint that is not https:// or whose host resolves to a private, loopback or link-local address."""
    if not url.startswith("https://"):
        raise ConfigError("bucket endpoint URL must start with https://")
    host = urlsplit(url).hostname
    if not host:
        raise ConfigError("bucket endpoint URL has no host")
    try:
        addresses = {str(info[4][0]) for info in (resolver or socket.getaddrinfo)(host, None, type=socket.SOCK_STREAM)}
    except OSError as exc:
        raise ConfigError(f"bucket endpoint host {host} does not resolve: {exc}") from exc
    for address in addresses:
        require_public_address(host, address)


def require_public_address(host: str, address: str) -> None:
    """Reject a bucket host address that is private, loopback, link-local or unspecified."""
    ip = ipaddress.ip_address(address.split("%")[0])
    mapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) else None
    if mapped is not None:
        ip = mapped
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        raise ConfigError(f"bucket endpoint host {host} resolves to a private, loopback or link-local address")


class _PublicHTTPSConnection(AWSHTTPSConnection):
    """A bucket connection that is closed, before anything is sent, when its peer address is not public.

    Checked on every new connection, so the bucket host in virtual-hosted style and a DNS answer that changes while
    `serve` runs are covered. Through a proxy the peer is the proxy, which resolves the bucket host itself.
    """

    def _new_conn(self) -> socket.socket:
        sock: socket.socket = super()._new_conn()
        if self._tunnel_host is None:
            try:
                require_public_address(str(self.host), str(sock.getpeername()[0]))
            except ConfigError:
                sock.close()
                raise
        return sock


class _PublicHTTPSConnectionPool(AWSHTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


def _bucket_error(action: str, exc: BotoCoreError | ClientError) -> BucketError:
    cause = exc.kwargs.get("error") if isinstance(exc, HTTPClientError) else None
    if isinstance(cause, ConfigError):
        return BucketError(f"{action} failed: {cause}")
    return BucketError(f"{action} failed: {type(exc).__name__}")


def partition_of(path: str) -> str:
    """The `console/raw/<YYYY-MM>/` folder of a console file path."""
    return path[: len(CONSOLE_PREFIX) + len("YYYY-MM/")]


class Storage:
    def __init__(
        self,
        settings: BucketSettings,
        *,
        proxy: str | None = None,
        ca_bundle: str | None = None,
        validator: EndpointValidator = validate_endpoint,
        check_connections: bool = True,
    ) -> None:
        validator(settings.endpoint_url)
        self._settings = settings
        scheme = urlsplit(settings.endpoint_url).scheme
        config = BotoConfig(
            signature_version="s3v4",
            s3={"addressing_style": "virtual" if settings.virtual_hosted else "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            proxies={scheme: proxy} if proxy else {},
        )
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.endpoint_url,
            region_name=settings.region,
            aws_access_key_id=settings.access_key_id,
            aws_secret_access_key=settings.secret_access_key,
            config=config,
            verify=ca_bundle or True,
        )
        if check_connections:
            # botocore has no public setting for the connection class; its HTTP session keeps the pool classes here.
            http_session = cast(Any, self.client)._endpoint.http_session
            http_session._pool_classes_by_scheme["https"] = _PublicHTTPSConnectionPool

    def _key(self, path: str) -> str:
        return join_key(self._settings.prefix, path)

    def list_console(self, partition: str = CONSOLE_PREFIX) -> list[StoredObject]:
        """List the objects under console/raw/, or under one `console/raw/<YYYY-MM>/` partition; paths are relative
        to the path prefix."""
        if not partition.startswith(CONSOLE_PREFIX):
            raise ValueError(f"the agent lists only {CONSOLE_PREFIX}")
        root = self._key(partition)
        base = self._settings.prefix.strip("/")
        found: list[StoredObject] = []
        token: str | None = None
        try:
            while True:
                if token:
                    page = self.client.list_objects_v2(
                        Bucket=self._settings.bucket, Prefix=root, ContinuationToken=token
                    )
                else:
                    page = self.client.list_objects_v2(Bucket=self._settings.bucket, Prefix=root)
                for item in page.get("Contents", []):
                    relative = item["Key"][len(base) + 1 :] if base else item["Key"]
                    found.append(StoredObject(relative, item["LastModified"]))
                if not page.get("IsTruncated"):
                    return found
                token = page["NextContinuationToken"]
        except (BotoCoreError, ClientError) as exc:
            raise _bucket_error(f"list of {partition}", exc) from exc

    def get(self, path: str) -> bytes:
        if not path.startswith(CONSOLE_PREFIX):
            raise ValueError(f"the agent reads only objects under {CONSOLE_PREFIX}")
        try:
            body: bytes = self.client.get_object(Bucket=self._settings.bucket, Key=self._key(path))["Body"].read()
        except (BotoCoreError, ClientError) as exc:
            raise _bucket_error(f"read of {path}", exc) from exc
        return body

    def put(self, path: str, body: bytes | IO[bytes]) -> None:
        """One PutObject; a file body is read from its current position."""
        if path != STATUS_PATH and not _CONSOLE_OBJECT.match(path):
            raise ValueError(f"the agent writes only {CONSOLE_PREFIX}<YYYY-MM>/ files and {STATUS_PATH}")
        try:
            self.client.put_object(
                Bucket=self._settings.bucket, Key=self._key(path), Body=body, ContentType="application/json"
            )
        except (BotoCoreError, ClientError) as exc:
            raise _bucket_error(f"write of {path}", exc) from exc
