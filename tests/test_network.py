import datetime
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import boto3
import pytest
from azure.core.exceptions import ClientAuthenticationError
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from moto import mock_aws

from finops_anthropic_import_agent import anthropic, config, secrets, storage
from finops_anthropic_import_agent.anthropic import ME, AnthropicClient
from finops_anthropic_import_agent.config import load_config, proxy_for
from finops_anthropic_import_agent.errors import BucketError, ConfigError, RunError
from finops_anthropic_import_agent.masking import SecretValue
from finops_anthropic_import_agent.run import run_once
from finops_anthropic_import_agent.secrets import KeySource, read_key
from finops_anthropic_import_agent.storage import BucketSettings, Storage
from tests.helpers import (
    BUCKET,
    KEY,
    NOW,
    TODAY,
    FakeAnthropic,
    FakeClock,
    base_env,
    client_factory,
    public_resolver,
)

ROOT = Path(__file__).resolve().parents[1]
DAY = NOW.date()
ANTHROPIC_HOST = "api.anthropic.com"


class ProxyListener:
    """A TCP listener that records the first request line of every connection and answers 502."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._server.getsockname()[1]}"
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._server.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(2)
                try:
                    data = b""
                    while b"\r\n\r\n" not in data:
                        chunk = connection.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    if data:
                        self.lines.append(data.split(b"\r\n", 1)[0].decode())
                        connection.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass

    def connects(self) -> list[str]:
        return sorted(set(self.lines))

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def listener() -> Iterator[ProxyListener]:
    server = ProxyListener()
    yield server
    server.close()


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only loopback resolves, so a client that ignores its proxy setting cannot reach the internet."""
    real = socket.getaddrinfo

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host in ("127.0.0.1", "localhost"):
            return real(host, *args, **kwargs)
        raise socket.gaierror(f"offline: {host}")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("AWS_RETRY_MODE", "standard")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAAMBIENTAMBIENT")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")


def ignored_variables(listener: ProxyListener, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = {
        "ANTHROPIC_BASE_URL": "http://evil.invalid",
        "ALL_PROXY": listener.url,
        "https_proxy": listener.url,
        "SSL_CERT_FILE": "/nonexistent/ca.pem",
        "REQUESTS_CA_BUNDLE": "/nonexistent/ca.pem",
        "AWS_CA_BUNDLE": "/nonexistent/ca.pem",
        "AWS_ENDPOINT_URL": "http://evil.invalid",
        "AWS_ENDPOINT_URL_S3": "http://evil.invalid",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return {name: value for name, value in values.items()}


def proxy_from(env: dict[str, str]) -> Callable[[str], str | None]:
    return lambda url: proxy_for(url, env)


def proxy_cases(listener: ProxyListener) -> dict[str, dict[str, str]]:
    return {
        "ignored": {},
        "proxy": {"HTTPS_PROXY": listener.url},
        "no_proxy": {"HTTPS_PROXY": listener.url, "NO_PROXY": "api.anthropic.com,s3.example.com,.example.org"},
    }


def test_req_2032_14_proxy_for(listener: ProxyListener) -> None:
    env = {
        "HTTPS_PROXY": "http://p:1",
        "HTTP_PROXY": "http://q:2",
        "NO_PROXY": "api.anthropic.com, .internal ,10.0.0.1",
    }
    assert proxy_for("https://s3.example.com", env) == "http://p:1"
    assert proxy_for("http://s3.example.com", env) == "http://q:2"
    assert proxy_for("https://api.anthropic.com", env) is None
    assert proxy_for("https://x.internal", env) is None
    assert proxy_for("https://10.0.0.1", env) is None
    assert proxy_for("https://s3.example.com", {"NO_PROXY": "*", "HTTPS_PROXY": "http://p:1"}) is None
    assert proxy_for("https://s3.example.com", {"https_proxy": "http://p:1", "ALL_PROXY": "http://p:1"}) is None


def test_req_2032_14_proxy_variables_only_anthropic(
    listener: ProxyListener, offline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ignored_variables(listener, monkeypatch)
    cases = proxy_cases(listener)
    for name in ("ignored", "no_proxy"):
        client = AnthropicClient(
            SecretValue(KEY), proxy=proxy_for(anthropic.BASE_URL, cases[name]), sleep=lambda seconds: None
        )
        with pytest.raises(RunError):
            client.fetch(ME, DAY, DAY)
        assert listener.lines == [], name
    client = AnthropicClient(
        SecretValue(KEY), proxy=proxy_for(anthropic.BASE_URL, cases["proxy"]), sleep=lambda seconds: None
    )
    with pytest.raises(RunError):
        client.fetch(ME, DAY, DAY)
    assert listener.connects() == ["CONNECT api.anthropic.com:443 HTTP/1.1"]


def test_req_2032_14_proxy_variables_only_storage(
    listener: ProxyListener, offline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ignored_variables(listener, monkeypatch)
    cases = proxy_cases(listener)
    endpoint = "https://s3.example.com"
    bucket = BucketSettings(endpoint, BUCKET, "AKIATESTTESTTEST", "bucket-secret-value")
    for name in ("ignored", "no_proxy"):
        remote = Storage(bucket, proxy=proxy_for(endpoint, cases[name]), validator=lambda url: None)
        with pytest.raises(RunError):
            remote.list_console()
        assert listener.lines == [], name
    remote = Storage(bucket, proxy=proxy_for(endpoint, cases["proxy"]), validator=lambda url: None)
    with pytest.raises(RunError):
        remote.list_console()
    assert listener.connects() == ["CONNECT s3.example.com:443 HTTP/1.1"]


def test_req_2032_14_proxy_variables_only_aws_secrets_manager(
    listener: ProxyListener, offline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ignored_variables(listener, monkeypatch)
    monkeypatch.delenv("AWS_ENDPOINT_URL")
    cases = proxy_cases(listener)
    source = KeySource("aws-secrets-manager", aws_secret_id="anthropic/admin", aws_region="eu-west-1")
    host = "secretsmanager.eu-west-1.amazonaws.com"
    cases["no_proxy"]["NO_PROXY"] = host
    for name in ("ignored", "no_proxy"):
        env = cases[name]
        assert read_key(source, env=env, proxy_for=proxy_from(env)) is None
        assert listener.lines == [], name
    env = cases["proxy"]
    assert read_key(source, env=env, proxy_for=lambda url: proxy_for(url, env)) is None
    assert listener.connects() == [f"CONNECT {host}:443 HTTP/1.1"]


def test_req_2032_14_proxy_variables_only_azure_key_vault(
    listener: ProxyListener, offline: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ignored_variables(listener, monkeypatch)
    monkeypatch.setenv("AZURE_TOKEN_CREDENTIALS", "EnvironmentCredential")
    monkeypatch.setenv("AZURE_CLIENT_ID", "00000000-0000-0000-0000-000000000000")
    monkeypatch.setenv("AZURE_TENANT_ID", "00000000-0000-0000-0000-000000000001")
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "azure-client-secret")
    source = KeySource("azure-key-vault", azure_vault_url="https://vault.example.net", azure_secret_name="admin-key")
    cases = proxy_cases(listener)
    cases["no_proxy"]["NO_PROXY"] = "login.microsoftonline.com,vault.example.net"
    for name in ("ignored", "no_proxy"):
        env = cases[name]
        assert read_key(source, env=env, proxy_for=proxy_from(env)) is None
        assert listener.lines == [], name
    env = cases["proxy"]
    assert read_key(source, env=env, proxy_for=lambda url: proxy_for(url, env)) is None
    assert listener.connects() == ["CONNECT vault.example.net:443 HTTP/1.1"]
    scope = "https://vault.azure.net/.default"
    proxied = secrets.azure_credential(proxy_from(cases["proxy"]), None)
    with pytest.raises(ClientAuthenticationError):
        proxied.get_token(scope)
    assert "CONNECT login.microsoftonline.com:443 HTTP/1.1" in listener.connects()
    before = len(listener.lines)
    bypassed = secrets.azure_credential(proxy_from(cases["no_proxy"]), None)
    with pytest.raises(ClientAuthenticationError):
        bypassed.get_token(scope)
    assert len(listener.lines) == before


class TlsServer:
    """A local HTTPS server with a self-signed certificate that counts successful and failed handshakes."""

    def __init__(self, directory: Path) -> None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
                ),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        self.ca_path = directory / "ca.pem"
        self.ca_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path = directory / "key.pem"
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
            )
        )
        self._context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._context.load_cert_chain(self.ca_path, key_path)
        self.ok = 0
        self.failed = 0
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self.url = f"https://localhost:{self.port}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                raw, _ = self._server.accept()
            except OSError:
                return
            try:
                connection = self._context.wrap_socket(raw, server_side=True)
            except ssl.SSLError, OSError:
                self.failed += 1
                raw.close()
                continue
            self.ok += 1
            with connection:
                connection.settimeout(2)
                try:
                    connection.recv(65536)
                    connection.sendall(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                except OSError:
                    pass

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def tls(tmp_path: Path) -> Iterator[TlsServer]:
    server = TlsServer(tmp_path)
    yield server
    server.close()


def reach_with_every_client(tls: TlsServer, ca_bundle: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make one request with each client; the responses do not matter, only the TLS handshake does."""
    monkeypatch.setattr(anthropic, "BASE_URL", tls.url)
    client = AnthropicClient(SecretValue(KEY), ca_bundle=ca_bundle, sleep=lambda seconds: None)
    with pytest.raises(RunError):
        client.fetch(ME, DAY, DAY)
    bucket = BucketSettings(tls.url, BUCKET, "AKIATESTTESTTEST", "bucket-secret-value")
    remote = Storage(bucket, ca_bundle=ca_bundle, validator=lambda url: None, check_connections=False)
    with pytest.raises(RunError):
        remote.list_console()
    monkeypatch.setenv("AWS_ENDPOINT_URL_SECRETS_MANAGER", tls.url)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATESTTESTTEST")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-value")
    aws = KeySource("aws-secrets-manager", aws_secret_id="anthropic/admin", aws_region="us-east-1")
    assert read_key(aws, env={}, proxy_for=lambda url: None, ca_bundle=ca_bundle) is None
    azure_source = KeySource("azure-key-vault", azure_vault_url=tls.url, azure_secret_name="admin-key")
    import azure.identity

    class FakeCredential:
        def get_token(self, *scopes: str, **kwargs: Any) -> Any:
            from azure.core.credentials import AccessToken

            return AccessToken("token", int(time.time()) + 3600)

    monkeypatch.setattr(azure.identity, "DefaultAzureCredential", lambda **options: FakeCredential())
    assert read_key(azure_source, env={}, proxy_for=lambda url: None, ca_bundle=ca_bundle) is None


def test_req_2032_14_ca_bundle_setting_is_trusted_by_every_client(
    tls: TlsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    reach_with_every_client(tls, str(tls.ca_path), monkeypatch)
    assert tls.failed == 0
    assert tls.ok >= 4


def test_req_2032_14_ca_environment_variables_are_ignored_by_every_client(
    tls: TlsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "AWS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.setenv(name, str(tls.ca_path))
    reach_with_every_client(tls, None, monkeypatch)
    assert tls.ok == 0
    assert tls.failed >= 4


def test_req_2032_14_ca_bundle_must_be_a_readable_file(tmp_path: Path) -> None:
    env = base_env(AGENT_CA_BUNDLE=str(tmp_path / "missing.pem"))
    with pytest.raises(ConfigError) as error:
        load_config(env, TODAY, resolver=public_resolver)
    assert str(error.value) == "AGENT_CA_BUNDLE must name a readable file"
    ca = tmp_path / "ca.pem"
    ca.write_text("pem")
    assert load_config(base_env(AGENT_CA_BUNDLE=str(ca)), NOW.date(), resolver=public_resolver).ca_bundle == str(ca)


@pytest.mark.parametrize("source", ["env", "file", "aws-secrets-manager"])
def test_req_2032_14_destinations(source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hosts: list[str] = []
    real = boto3.session.Session.client

    def traced(self: Any, *args: Any, **kwargs: Any) -> Any:
        client = real(self, *args, **kwargs)
        client.meta.events.register_first(
            "before-send.*.*", lambda request, **kw: hosts.append(urlsplit(request.url).hostname or "")
        )
        return client

    key_file = tmp_path / "admin.key"
    key_file.write_text(KEY)
    key_file.chmod(0o600)
    env = base_env(
        AGENT_KEY_SOURCE=source,
        AGENT_KEY_FILE=str(key_file),
        AGENT_KEY_AWS_SECRET_ID="anthropic/admin",
        AGENT_KEY_AWS_REGION="us-east-1",
        AGENT_BACKFILL_START_DATE="2026-11-10",
    )
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
        boto3.client("secretsmanager", region_name="us-east-1").create_secret(Name="anthropic/admin", SecretString=KEY)
        monkeypatch.setattr(boto3.session.Session, "client", traced)
        agent_config = load_config(env, TODAY, resolver=public_resolver)
        fake = FakeAnthropic()
        clock = FakeClock()
        result = run_once(
            agent_config,
            Storage(agent_config.bucket, validator=lambda url: None),
            now=clock.now,
            make_client=client_factory(fake, clock),
        )
    assert result.error is None
    assert len(fake.requests) == 6
    expected = {"s3.us-east-1.amazonaws.com"}
    if source == "aws-secrets-manager":
        expected.add("secretsmanager.us-east-1.amazonaws.com")
    assert set(hosts) == expected


def test_req_2032_14_no_telemetry_dependencies_and_no_emma_host() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    names = {re.split(r"[<>=\[ ]", dependency)[0].lower() for dependency in project["project"]["dependencies"]}
    assert names == {"azure-identity", "azure-keyvault-secrets", "boto3", "httpx"}
    forbidden = ("opentelemetry", "sentry", "datadog", "ddtrace", "newrelic", "prometheus", "statsd", "posthog")
    forbidden += ("mixpanel", "segment", "amplitude", "rollbar", "bugsnag", "pip", "packaging")
    assert not [name for name in names if any(word in name for word in forbidden)]
    allowed = {"api.anthropic.com", "login.microsoftonline.com"}
    for path in (ROOT / "src").rglob("*.py"):
        text = path.read_text()
        assert not re.search(r"\bemma\.ms\b|\bemma\.cloud\b|\bemma-cloud\b", text), path
        for url in re.findall(r"https?://([A-Za-z0-9.\-{}]+)", text):
            assert url in allowed or url.startswith(("secretsmanager.", "sts.", "{")), (path, url)
        assert not re.search(r"^\s*(import|from)\s+(opentelemetry|sentry_sdk|datadog|ddtrace|posthog)", text, re.M)


def test_req_2032_14_no_self_update_code() -> None:
    sources = "".join(path.read_text() for path in (ROOT / "src").rglob("*.py"))
    assert not re.search(
        r"pip install|self.update|auto.update|check_for_update|importlib\.metadata\.version\(.*latest", sources
    )
    assert len(re.findall(r"httpx\.Client\(", sources)) == 1
    assert "requests.post" not in sources
    assert json.loads("{}") == {}
    assert config.HTTPS_PROXY == "HTTPS_PROXY"
    assert storage.DEFAULT_REGION == "us-east-1"


def _bucket_at(url: str, virtual: bool = False) -> BucketSettings:
    return BucketSettings(url, BUCKET, "AKIATESTTESTTEST", "bucket-secret-value", virtual_hosted=virtual)


def test_req_2032_12_connection_to_a_private_address_is_refused(
    tls: TlsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    remote = Storage(_bucket_at(tls.url), ca_bundle=str(tls.ca_path), validator=lambda url: None)
    with pytest.raises(BucketError) as error:
        remote.list_console()
    assert error.value.message == (
        "list of console/raw/ failed: bucket endpoint host localhost resolves to a private, loopback or "
        "link-local address"
    )
    assert error.value.code == "BUCKET_WRITE_FAILED"
    assert tls.ok == 0


def test_req_2032_12_virtual_hosted_host_is_the_one_checked(tls: TlsServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    real = socket.getaddrinfo
    asked: list[str] = []

    def resolve(host: Any, *args: Any, **kwargs: Any) -> Any:
        asked.append(str(host))
        return real("127.0.0.1" if str(host).endswith("bucket-host.test") else host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    port = tls.url.rsplit(":", 1)[1]
    remote = Storage(_bucket_at(f"https://bucket-host.test:{port}", virtual=True), validator=lambda url: None)
    with pytest.raises(BucketError) as error:
        remote.put("status/agent.json", b"{}")
    assert error.value.message == (
        f"write of status/agent.json failed: bucket endpoint host {BUCKET}.bucket-host.test resolves to a private, "
        "loopback or link-local address"
    )
    assert f"{BUCKET}.bucket-host.test" in asked
    assert tls.ok == 0


def test_req_2032_12_every_new_connection_is_checked(tls: TlsServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    checked: list[tuple[str, str]] = []
    real_check = storage.require_public_address

    def dns_changes_after_the_first_connection(host: str, address: str) -> None:
        checked.append((host, address))
        if len(checked) > 1:
            real_check(host, address)

    monkeypatch.setattr(storage, "require_public_address", dns_changes_after_the_first_connection)
    remote = Storage(_bucket_at(tls.url), ca_bundle=str(tls.ca_path), validator=lambda url: None)
    with pytest.raises(BucketError) as first:
        remote.list_console()
    assert first.value.message == "list of console/raw/ failed: ClientError"
    with pytest.raises(BucketError) as second:
        remote.list_console()
    assert "resolves to a private, loopback or link-local address" in second.value.message
    assert checked == [("localhost", "127.0.0.1"), ("localhost", "127.0.0.1")]
    assert tls.ok == 1


def test_req_2032_12_through_a_proxy_the_proxy_reaches_the_bucket(
    tls: TlsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_aws_credentials import ConnectProxy

    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    proxy = ConnectProxy()
    try:
        remote = Storage(_bucket_at(tls.url), proxy=proxy.url, ca_bundle=str(tls.ca_path), validator=lambda url: None)
        with pytest.raises(BucketError) as error:
            remote.list_console()
    finally:
        proxy.close()
    assert error.value.message == "list of console/raw/ failed: ClientError"
    assert proxy.targets == [f"localhost:{tls.port}"]
    assert tls.ok == 1


def test_req_2032_12_the_https_connections_are_checked() -> None:
    remote = Storage(_bucket_at("https://s3.us-east-1.amazonaws.com"), validator=lambda url: None)
    pools = remote.client._endpoint.http_session._pool_classes_by_scheme  # type: ignore[attr-defined]  # noqa: SLF001
    assert pools["https"].ConnectionCls.__name__ == "_PublicHTTPSConnection"
    unchecked = Storage(
        _bucket_at("https://s3.us-east-1.amazonaws.com"), validator=lambda url: None, check_connections=False
    )
    pools = unchecked.client._endpoint.http_session._pool_classes_by_scheme  # type: ignore[attr-defined]  # noqa: SLF001
    assert pools["https"].ConnectionCls.__name__ == "AWSHTTPSConnection"
