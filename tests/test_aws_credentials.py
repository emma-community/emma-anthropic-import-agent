"""REQ-2032-14: the STS calls of the AWS credential providers use AGENT_CA_BUNDLE and the proxy settings.

A local HTTPS server plays STS (AssumeRoleWithWebIdentity, as with IRSA) and Secrets Manager; a local CONNECT proxy
records the tunnels it opens.
"""

import datetime
import ipaddress
import json
import socket
import ssl
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from finops_anthropic_import_agent.secrets import KeySource, read_key
from tests.helpers import KEY

STS_ACCESS_KEY = "ASIASTSISSUEDKEY0001"
STS_RESPONSE = f"""<AssumeRoleWithWebIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
<AssumeRoleWithWebIdentityResult><Credentials><AccessKeyId>{STS_ACCESS_KEY}</AccessKeyId>
<SecretAccessKey>sts-secret</SecretAccessKey><SessionToken>sts-token</SessionToken>
<Expiration>2099-01-01T00:00:00Z</Expiration></Credentials>
<SubjectFromWebIdentityToken>system:serviceaccount:emma:agent</SubjectFromWebIdentityToken>
<AssumedRoleUser><Arn>arn:aws:sts::123456789012:assumed-role/agent/session</Arn>
<AssumedRoleId>AROAEXAMPLE:session</AssumedRoleId></AssumedRoleUser></AssumeRoleWithWebIdentityResult>
<ResponseMetadata><RequestId>1</RequestId></ResponseMetadata></AssumeRoleWithWebIdentityResponse>""".encode()


class AwsServer:
    """HTTPS server with a self-signed certificate for localhost that answers STS and Secrets Manager."""

    def __init__(self, directory: Path) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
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
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        self.requests: list[tuple[str, str]] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                authorization = self.headers.get("Authorization", "")
                if b"Action=AssumeRoleWithWebIdentity" in body:
                    server.requests.append(("sts", authorization))
                    self._answer(STS_RESPONSE, "text/xml")
                elif self.headers.get("X-Amz-Target") == "secretsmanager.GetSecretValue":
                    server.requests.append(("secretsmanager", authorization))
                    answer = {"ARN": "arn:aws:secretsmanager:eu-west-1:123456789012:secret:x", "SecretString": KEY}
                    self._answer(json.dumps(answer).encode(), "application/x-amz-json-1.1")
                else:
                    self.send_error(400)

            def _answer(self, payload: bytes, content_type: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: Any) -> None:
                pass

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.ca_path, key_path)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        self.url = f"https://localhost:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class ConnectProxy:
    """A CONNECT proxy on 127.0.0.1 that records each target and tunnels it."""

    def __init__(self) -> None:
        self.targets: list[str] = []
        self._server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._server.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._tunnel, args=(client,), daemon=True).start()

    def _tunnel(self, client: socket.socket) -> None:
        request = b""
        while b"\r\n\r\n" not in request:
            chunk = client.recv(4096)
            if not chunk:
                return
            request += chunk
        target = request.split(b" ")[1].decode()
        self.targets.append(target)
        host, port = target.rsplit(":", 1)
        upstream = socket.create_connection((host, int(port)))
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

        def pipe(source: socket.socket, destination: socket.socket) -> None:
            try:
                while data := source.recv(65536):
                    destination.sendall(data)
            except OSError:
                pass
            finally:
                destination.close()

        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
        pipe(client, upstream)

    def close(self) -> None:
        self._server.close()


@pytest.fixture
def aws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[AwsServer]:
    server = AwsServer(tmp_path)
    token = tmp_path / "token"
    token.write_text("eyJhbGciOiJSUzI1NiJ9.web-identity.token")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    for name in ("AWS_CA_BUNDLE", "REQUESTS_CA_BUNDLE", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::123456789012:role/agent")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(token))
    monkeypatch.setenv("AWS_ENDPOINT_URL_STS", server.url)
    monkeypatch.setenv("AWS_ENDPOINT_URL_SECRETS_MANAGER", server.url)
    yield server
    server.close()


SOURCE = KeySource("aws-secrets-manager", aws_secret_id="anthropic/admin", aws_region="eu-west-1")


def test_req_2032_14_web_identity_sts_uses_the_ca_bundle(aws: AwsServer) -> None:
    key = read_key(SOURCE, env={}, proxy_for=lambda url: None, ca_bundle=str(aws.ca_path))
    assert key is not None
    assert key.reveal() == KEY
    assert [service for service, _ in aws.requests] == ["sts", "secretsmanager"]
    assert f"Credential={STS_ACCESS_KEY}/" in aws.requests[1][1]


def test_req_2032_14_web_identity_sts_ignores_aws_ca_bundle(
    aws: AwsServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AWS_CA_BUNDLE", str(aws.ca_path))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(aws.ca_path))
    assert read_key(SOURCE, env={}, proxy_for=lambda url: None) is None
    assert aws.requests == []
    assert "SSL" in caplog.text or "certificate" in caplog.text.lower()


def test_req_2032_14_web_identity_sts_goes_through_the_proxy(aws: AwsServer, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = ConnectProxy()
    asked: list[str] = []

    def proxy_for(url: str) -> str:
        asked.append(url)
        return proxy.url

    try:
        key = read_key(SOURCE, env={}, proxy_for=proxy_for, ca_bundle=str(aws.ca_path))
    finally:
        proxy.close()
    assert key is not None
    assert key.reveal() == KEY
    assert [service for service, _ in aws.requests] == ["sts", "secretsmanager"]
    port = aws.url.rsplit(":", 1)[1]
    assert proxy.targets == [f"localhost:{port}", f"localhost:{port}"]
    assert sorted(asked) == ["https://secretsmanager.eu-west-1.amazonaws.com", "https://sts.eu-west-1.amazonaws.com"]


def test_req_2032_14_environment_proxy_is_not_used_for_sts(aws: AwsServer, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = ConnectProxy()
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(name, proxy.url)
    try:
        key = read_key(SOURCE, env={}, proxy_for=lambda url: None, ca_bundle=str(aws.ca_path))
    finally:
        proxy.close()
    assert key is not None
    assert proxy.targets == []
    assert [service for service, _ in aws.requests] == ["sts", "secretsmanager"]
