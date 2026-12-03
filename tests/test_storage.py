import dataclasses
import socket
import time
from collections.abc import Iterator
from typing import Any

import boto3
import pytest
from botocore.config import Config
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy

from finops_anthropic_import_agent.config import load_config
from finops_anthropic_import_agent.errors import ConfigError
from finops_anthropic_import_agent.run import run_once
from finops_anthropic_import_agent.storage import BucketSettings, Storage, join_key, validate_endpoint
from tests.helpers import (
    BUCKET,
    ENDPOINT,
    MINIO_IMAGE,
    TODAY,
    FakeAnthropic,
    FakeClock,
    base_env,
    client_factory,
    make_config,
    public_resolver,
)

MINIO_USER, MINIO_PASSWORD = "minioadmin", "minioadmin-secret"


class CapturedError(Exception):
    def __init__(self, request: Any) -> None:
        self.request = request


def capture(storage: Storage, operation: str) -> None:
    def hook(request: Any, **kwargs: Any) -> None:
        raise CapturedError(request)

    storage.client.meta.events.register_first(f"before-send.s3.{operation}", hook)


def settings(**overrides: Any) -> BucketSettings:
    values: dict[str, Any] = {
        "endpoint_url": ENDPOINT,
        "bucket": BUCKET,
        "access_key_id": "AKIATESTTESTTEST",
        "secret_access_key": "bucket-secret-value",
    }
    values.update(overrides)
    return BucketSettings(**values)


def header_map(request: Any) -> dict[str, str]:
    return {
        name.lower(): value.decode() if isinstance(value, bytes) else value for name, value in request.headers.items()
    }


def captured_put(storage: Storage) -> Any:
    capture(storage, "PutObject")
    with pytest.raises(CapturedError) as caught:
        storage.put("status/agent.json", b"{}")
    return caught.value.request


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("a/b", "a/b/console/raw/x.json"),
        ("/a/b/", "a/b/console/raw/x.json"),
        ("//a/b//", "a/b/console/raw/x.json"),
        ("", "console/raw/x.json"),
    ],
)
def test_req_2032_13_prefix_joining(prefix: str, expected: str) -> None:
    assert join_key(prefix, "console/raw/x.json") == expected


def test_req_2032_13_prefix_in_requests(storage: Storage) -> None:
    prefixed = Storage(settings(prefix="//a/b//"), validator=lambda url: None)
    request = captured_put(prefixed)
    assert request.url == f"{ENDPOINT}/{BUCKET}/a/b/status/agent.json"
    capture(prefixed, "ListObjectsV2")
    with pytest.raises(CapturedError) as caught:
        prefixed.list_console()
    assert "prefix=a%2Fb%2Fconsole%2F" in caught.value.request.url


def test_req_2032_13_listing_is_relative_to_prefix(s3: None) -> None:
    prefixed = Storage(settings(prefix="a/b"), validator=lambda url: None)
    prefixed.put("console/raw/2026-10/2026-10-01_2026-10-31_20261124T020304Z.json", b"{}")
    assert [item.path for item in prefixed.list_console()] == [
        "console/raw/2026-10/2026-10-01_2026-10-31_20261124T020304Z.json"
    ]


def test_req_2032_13_only_layout_paths(storage: Storage) -> None:
    with pytest.raises(ValueError):
        storage.put("console/other/x.json", b"{}")
    with pytest.raises(ValueError):
        storage.put("status/other.json", b"{}")
    with pytest.raises(ValueError):
        storage.get("status/agent.json")
    assert not [name for name in dir(storage) if "delete" in name]


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://s3.example.com", "bucket endpoint URL must start with https://"),
        ("https://127.0.0.1", "bucket endpoint host 127.0.0.1 resolves to a private, loopback or link-local address"),
        ("https://10.0.0.5", "bucket endpoint host 10.0.0.5 resolves to a private, loopback or link-local address"),
        (
            "https://169.254.169.254",
            "bucket endpoint host 169.254.169.254 resolves to a private, loopback or link-local address",
        ),
        ("https://[::1]", "bucket endpoint host ::1 resolves to a private, loopback or link-local address"),
    ],
)
def test_req_2032_12_endpoint_rejected(url: str, message: str) -> None:
    with pytest.raises(ConfigError) as error:
        validate_endpoint(url)
    assert str(error.value) == message


def test_req_2032_12_hostname_resolving_to_private_address_rejected() -> None:
    def private(host: str, port: Any, **kwargs: Any) -> list[Any]:
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    with pytest.raises(ConfigError) as error:
        validate_endpoint("https://s3.internal.example", private)
    assert str(error.value) == (
        "bucket endpoint host s3.internal.example resolves to a private, loopback or link-local address"
    )
    validate_endpoint("https://s3.example.com", public_resolver)


def test_req_2032_12_endpoint_rejected_before_any_request() -> None:
    env = base_env(AGENT_BUCKET_ENDPOINT_URL="http://localhost:9000")
    insecure = settings(endpoint_url="http://localhost:9000")
    with pytest.raises(ConfigError):
        load_config(env, TODAY, resolver=public_resolver)
    with pytest.raises(ConfigError):
        Storage(insecure)


def test_req_2032_12_no_switch_relaxes_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from finops_anthropic_import_agent import cli, config

    for name, value in {
        "AWS_ENDPOINT_URL": "http://localhost:9000",
        "AWS_ENDPOINT_URL_S3": "http://localhost:9000",
        "HTTPS_PROXY": "http://127.0.0.1:3128",
        "AGENT_ALLOW_INSECURE": "1",
        "AGENT_SKIP_VERIFY": "1",
    }.items():
        monkeypatch.setenv(name, value)
    env = base_env(AGENT_BUCKET_ENDPOINT_URL="http://localhost:9000", AGENT_ALLOW_INSECURE="1", AGENT_SKIP_VERIFY="1")
    with pytest.raises(ConfigError):
        load_config(env, TODAY, resolver=public_resolver)
    names = [value for key, value in vars(config).items() if key.isupper() and isinstance(value, str)]
    assert not [name for name in names if any(word in name for word in ("INSECURE", "ALLOW", "VERIFY", "SKIP"))]
    options = [option for action in cli._parser()._actions for option in action.option_strings]  # noqa: SLF001
    assert sorted(options) == ["--help", "-h"]
    configured = Storage(make_config().bucket, validator=lambda url: None)
    assert configured.client.meta.endpoint_url == ENDPOINT


def test_req_2032_12_defaults() -> None:
    config = make_config()
    assert config.bucket.region == "us-east-1"
    assert config.bucket.virtual_hosted is False
    request = captured_put(Storage(config.bucket, validator=lambda url: None))
    assert request.url == f"{ENDPOINT}/{BUCKET}/status/agent.json"


def test_req_2032_12_virtual_hosted_style() -> None:
    virtual = Storage(settings(endpoint_url="https://s3.example.com", virtual_hosted=True), validator=lambda url: None)
    assert captured_put(virtual).url == f"https://{BUCKET}.s3.example.com/status/agent.json"


def test_req_2032_12_sigv4_and_no_checksum_header() -> None:
    request = captured_put(Storage(settings(), validator=lambda url: None))
    headers = header_map(request)
    assert headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
    assert "/us-east-1/s3/aws4_request" in headers["authorization"]
    assert not [name for name in headers if name.startswith("x-amz-checksum")]
    assert "x-amz-sdk-checksum-algorithm" not in headers
    assert "x-amz-trailer" not in headers


def test_req_2032_12_checksum_when_the_call_requires_it(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = Storage(settings(), validator=lambda url: None)
    config: Any = storage.client.meta.config
    assert config.request_checksum_calculation == "when_required"
    assert config.response_checksum_validation == "when_required"
    put_checksum = storage.client.meta.service_model.operation_model("PutObject")._operation_model["httpChecksum"]  # noqa: SLF001
    monkeypatch.setitem(put_checksum, "requestChecksumRequired", True)
    headers = header_map(captured_put(storage))
    assert "x-amz-checksum-crc32" in headers or "x-amz-trailer" in headers


def test_req_2032_12_listing_follows_continuation_tokens(s3: None) -> None:
    storage = Storage(settings(), validator=lambda url: None)
    for day in range(1, 4):
        storage.put(f"console/raw/2026-10/2026-10-0{day}_2026-10-0{day}_20261124T020304Z.json", b"{}")
    real = storage.client.list_objects_v2

    def small_pages(**kwargs: Any) -> Any:
        return real(MaxKeys=1, **kwargs)

    storage.client.list_objects_v2 = small_pages  # type: ignore[method-assign]
    assert len(storage.list_console()) == 3


def start_minio(domain: str | None) -> Iterator[int]:
    container = (
        DockerContainer(MINIO_IMAGE)
        .with_exposed_ports(9000)
        .with_env("MINIO_ROOT_USER", MINIO_USER)
        .with_env("MINIO_ROOT_PASSWORD", MINIO_PASSWORD)
        .with_command(["server", "/data"])
        .waiting_for(HttpWaitStrategy(9000, "/minio/health/live"))
    )
    if domain:
        container.with_env("MINIO_DOMAIN", domain)
    with container:
        yield int(container.get_exposed_port(9000))


def test_req_2162_26_secret_access_key_not_in_repr() -> None:
    bucket_settings = BucketSettings(ENDPOINT, BUCKET, "AKIATESTTESTTEST", "bucket-secret-value")
    text = repr(bucket_settings)
    assert "bucket-secret-value" not in text
    assert "secret_access_key" not in text
    assert "access_key_id='AKIATESTTESTTEST'" in text
    assert bucket_settings.secret_access_key == "bucket-secret-value"


@pytest.fixture(scope="module")
def minio_path_style(docker_daemon: None) -> Iterator[int]:
    yield from start_minio(None)


@pytest.fixture(scope="module")
def minio_virtual(docker_daemon: None) -> Iterator[int]:
    yield from start_minio("minio.test")


def create_bucket(endpoint: str) -> None:
    admin = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=MINIO_USER,
        aws_secret_access_key=MINIO_PASSWORD,
        config=Config(s3={"addressing_style": "path"}),
    )
    for _ in range(20):
        try:
            admin.create_bucket(Bucket=BUCKET)
            return
        except Exception:  # MinIO may still be starting
            time.sleep(0.5)
    admin.create_bucket(Bucket=BUCKET)


def run_against(endpoint: str, virtual: bool) -> tuple[Storage, list[Any]]:
    bucket = BucketSettings(endpoint, BUCKET, MINIO_USER, MINIO_PASSWORD, virtual_hosted=virtual, prefix="agent/in")
    storage = Storage(bucket, validator=lambda url: None)
    sent: list[Any] = []
    storage.client.meta.events.register_first(
        "before-send.s3.*", lambda request, **kwargs: sent.append((request.method, request.url, header_map(request)))
    )
    config = dataclasses.replace(make_config(AGENT_BACKFILL_START_DATE="2026-11-10"), bucket=bucket)
    clock = FakeClock()
    run_once(config, storage, now=clock.now, make_client=client_factory(FakeAnthropic(), clock))
    return storage, sent


def assert_full_run(storage: Storage, sent: list[Any], host_prefix: str) -> None:
    objects = [item.path for item in storage.list_console()]
    assert objects == ["console/raw/2026-11/2026-11-10_2026-11-23_20261124T020304Z.json"]
    status = storage.client.get_object(Bucket=BUCKET, Key="agent/in/status/agent.json")["Body"].read()
    assert b'"keyCheck": "OK"' in status
    puts = [item for item in sent if item[0] == "PUT"]
    assert len(puts) == 2
    for method, url, headers in sent:
        assert url.startswith(host_prefix)
        assert headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert not [name for name in headers if name.startswith("x-amz-checksum")], (method, url)


@pytest.mark.integration
def test_req_2032_12_minio_path_style(minio_path_style: int) -> None:
    endpoint = f"http://127.0.0.1:{minio_path_style}"
    create_bucket(endpoint)
    storage, sent = run_against(endpoint, virtual=False)
    assert_full_run(storage, sent, f"{endpoint}/{BUCKET}")


@pytest.mark.integration
def test_req_2032_12_minio_virtual_hosted(minio_virtual: int, monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.getaddrinfo

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host in ("minio.test", f"{BUCKET}.minio.test"):
            host = "127.0.0.1"
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    create_bucket(f"http://127.0.0.1:{minio_virtual}")
    storage, sent = run_against(f"http://minio.test:{minio_virtual}", virtual=True)
    assert_full_run(storage, sent, f"http://{BUCKET}.minio.test:{minio_virtual}")
