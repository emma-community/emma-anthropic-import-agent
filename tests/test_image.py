"""Black-box test of the shipped image: built from the Dockerfile and run unchanged with `run`.

The agent container, a TLS MinIO standing in for the bucket at bucket.example.com, a fake Anthropic API at
api.anthropic.com and a CONNECT proxy share one Docker network. The agent reaches both hosts only through the proxy.
"""

import ipaddress
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import pytest
from botocore.config import Config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from jsonschema import Draft202012Validator
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.wait_strategies import HttpWaitStrategy, LogMessageWaitStrategy

from tests.docker_tools import wait_for_exit
from tests.helpers import ALL_ENDPOINTS, BUCKET, KEY, MINIO_IMAGE, PYTHON_IMAGE, default_body
from tests.schemas import (
    AGENT_STATUS,
    CONSOLE_FILE,
    ENDPOINT_ENUM,
    PUBLISHED_AGENT_STATUS,
    PUBLISHED_CONSOLE_FILE,
)

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parent.parent
SERVERS = Path(__file__).resolve().parent / "image_servers"
BUCKET_HOST = "bucket.example.com"
ANTHROPIC_HOST = "api.anthropic.com"
GLOBAL_ADDRESS = "93.184.216.34"
MINIO_USER, MINIO_PASSWORD = "minioadmin", "minioadmin-secret"
PROXY_URL = "http://proxy:3128"
STARTUP_TIMEOUT = 60
RUN_TIMEOUT = 180


@dataclass(frozen=True)
class Pki:
    ca: bytes
    anthropic_cert: bytes
    anthropic_key: bytes
    bucket_cert: bytes
    bucket_key: bytes


@dataclass(frozen=True)
class RunOutcome:
    exit_code: int
    agent_logs: str
    proxy_targets: set[str]
    anthropic_paths: list[str]
    objects: dict[str, bytes]
    status: dict[str, Any]


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


def _certificate(
    subject: str, issuer: x509.Name, public_key: Any, signing_key: Any, *, ca: bool, sans: list[x509.GeneralName]
) -> x509.Certificate:
    """Python's default verification is strict: it needs the key identifiers and, for a CA, the key usage."""
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(issuer)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signing_key.public_key()), critical=False)
    )
    if ca:
        builder = builder.add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
    if sans:
        builder = builder.add_extension(x509.SubjectAlternativeName(sans), critical=False)
    return builder.sign(signing_key, hashes.SHA256())


def _server_certificate(ca_key: Any, ca_cert: x509.Certificate, sans: list[x509.GeneralName]) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    cert = _certificate("server", ca_cert.subject, key.public_key(), ca_key, ca=False, sans=sans)
    return cert.public_bytes(serialization.Encoding.PEM), _pem_key(key)


@pytest.fixture(scope="module")
def pki() -> Pki:
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = _certificate("agent test CA", _name("agent test CA"), ca_key.public_key(), ca_key, ca=True, sans=[])
    anthropic_cert, anthropic_key = _server_certificate(ca_key, ca_cert, [x509.DNSName(ANTHROPIC_HOST)])
    bucket_sans: list[x509.GeneralName] = [
        x509.DNSName(BUCKET_HOST),
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
    ]
    bucket_cert, bucket_key = _server_certificate(ca_key, ca_cert, bucket_sans)
    return Pki(ca_cert.public_bytes(serialization.Encoding.PEM), anthropic_cert, anthropic_key, bucket_cert, bucket_key)


def _helper(network: Network, alias: str, script: str) -> DockerContainer:
    return (
        DockerContainer(PYTHON_IMAGE)
        .with_network(network)
        .with_network_aliases(alias)
        .with_copy_into_container(SERVERS / script, f"/app/{script}")
        .with_command(["python", "-u", f"/app/{script}"])
        .waiting_for(LogMessageWaitStrategy("listening").with_startup_timeout(STARTUP_TIMEOUT))
    )


def _recent_start_date() -> date:
    return datetime.now(UTC).date() - timedelta(days=3)


@contextmanager
def _agent_run(pki: Pki, tmp_path: Path, agent_image: str, anthropic_status: int | None) -> Iterator[RunOutcome]:
    responses = json.dumps({path: default_body(path) for path in ALL_ENDPOINTS}).encode()
    ca_file = tmp_path / "ca.crt"
    ca_file.write_bytes(pki.ca)
    with Network() as network:
        minio = (
            DockerContainer(MINIO_IMAGE)
            .with_network(network)
            .with_network_aliases("minio")
            .with_exposed_ports(9000)
            .with_env("MINIO_ROOT_USER", MINIO_USER)
            .with_env("MINIO_ROOT_PASSWORD", MINIO_PASSWORD)
            .with_copy_into_container(pki.bucket_cert, "/certs/public.crt")
            .with_copy_into_container(pki.bucket_key, "/certs/private.key")
            .with_command(["server", "/data", "--certs-dir", "/certs"])
            .waiting_for(HttpWaitStrategy(9000, "/minio/health/live").using_tls(insecure=True))
        )
        anthropic = (
            _helper(network, "anthropic", "fake_anthropic.py")
            .with_copy_into_container(responses, "/app/responses.json")
            .with_copy_into_container(pki.anthropic_cert, "/certs/server.crt")
            .with_copy_into_container(pki.anthropic_key, "/certs/server.key")
            .with_env("EXPECTED_KEY", KEY)
        )
        if anthropic_status:
            anthropic.with_env("FAKE_STATUS", str(anthropic_status))
        proxy = _helper(network, "proxy", "connect_proxy.py").with_env(
            "ROUTES", f"{ANTHROPIC_HOST}:443=anthropic:443,{BUCKET_HOST}:443=minio:9000"
        )
        agent = (
            DockerContainer(agent_image)
            .with_network(network)
            .with_kwargs(extra_hosts={BUCKET_HOST: GLOBAL_ADDRESS})
            .with_copy_into_container(pki.ca, "/certs/ca.crt")
            .with_envs(
                AGENT_KEY_SOURCE="env",
                ANTHROPIC_ADMIN_API_KEY=KEY,
                AGENT_BUCKET_ENDPOINT_URL=f"https://{BUCKET_HOST}",
                AGENT_BUCKET_NAME=BUCKET,
                AGENT_BUCKET_VIRTUAL_HOSTED="false",
                AGENT_BUCKET_ACCESS_KEY_ID=MINIO_USER,
                AGENT_BUCKET_SECRET_ACCESS_KEY=MINIO_PASSWORD,
                AGENT_BACKFILL_START_DATE=_recent_start_date().isoformat(),
                AGENT_CA_BUNDLE="/certs/ca.crt",
                HTTPS_PROXY=PROXY_URL,
            )
            .with_command(["run"])
        )
        with minio, anthropic, proxy:
            host_s3 = boto3.client(
                "s3",
                endpoint_url=f"https://127.0.0.1:{minio.get_exposed_port(9000)}",
                region_name="us-east-1",
                aws_access_key_id=MINIO_USER,
                aws_secret_access_key=MINIO_PASSWORD,
                verify=str(ca_file),
                config=Config(s3={"addressing_style": "path"}),
            )
            host_s3.create_bucket(Bucket=BUCKET)
            with agent:
                exit_code = wait_for_exit(agent.get_wrapped_container(), RUN_TIMEOUT)
                agent_logs = b"".join(agent.get_logs()).decode(errors="replace")
            listed = host_s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])
            objects = {
                item["Key"]: host_s3.get_object(Bucket=BUCKET, Key=item["Key"])["Body"].read() for item in listed
            }
            proxy_logs = proxy.get_logs()[0].decode()
            anthropic_logs = anthropic.get_logs()[0].decode()
        yield RunOutcome(
            exit_code=exit_code,
            agent_logs=agent_logs,
            proxy_targets=set(re.findall(r"^CONNECT (.*)$", proxy_logs, re.MULTILINE)),
            anthropic_paths=re.findall(r"^GET (.*)$", anthropic_logs, re.MULTILINE),
            objects=objects,
            status=json.loads(objects["status/agent.json"]) if "status/agent.json" in objects else {},
        )


@pytest.fixture(scope="module")
def success_run(pki: Pki, agent_image: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RunOutcome]:
    with _agent_run(pki, tmp_path_factory.mktemp("success"), agent_image, None) as outcome:
        yield outcome


@pytest.fixture(scope="module")
def rejected_run(pki: Pki, agent_image: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[RunOutcome]:
    with _agent_run(pki, tmp_path_factory.mktemp("rejected"), agent_image, 401) as outcome:
        yield outcome


def _expected_console_files() -> list[re.Pattern[str]]:
    """One backfill file per calendar month from the start date to yesterday (UTC), oldest first."""
    start, end = _recent_start_date(), datetime.now(UTC).date() - timedelta(days=1)
    days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    months: dict[str, list[date]] = {}
    for day in days:
        months.setdefault(day.strftime("%Y-%m"), []).append(day)
    return [
        re.compile(rf"^console/raw/{month}/{group[0]}_{group[-1]}_\d{{8}}T\d{{6}}Z\.json$")
        for month, group in months.items()
    ]


def _console_names(outcome: RunOutcome) -> list[str]:
    return sorted(name for name in outcome.objects if name.startswith("console/"))


def test_req_2032_15_image_runs_from_environment_settings(success_run: RunOutcome) -> None:
    assert success_run.exit_code == 0, success_run.agent_logs


def test_req_2032_12_image_writes_console_files_to_the_tls_bucket(success_run: RunOutcome) -> None:
    names = _console_names(success_run)
    patterns = _expected_console_files()
    assert len(names) == len(patterns)
    for name, pattern in zip(names, patterns, strict=True):
        assert pattern.match(name), name
    validator = Draft202012Validator(CONSOLE_FILE)
    published = Draft202012Validator(PUBLISHED_CONSOLE_FILE)
    documents = [json.loads(success_run.objects[name]) for name in names]
    for document in documents:
        validator.validate(document)
        published.validate(document)
        assert document["kind"] == "BACKFILL"
        assert document["organizationId"] == default_body("/v1/organizations/me")["id"]
        assert [item["endpoint"] for item in document["requests"]] == ENDPOINT_ENUM
    assert [document["backfillComplete"] for document in documents] == [False] * (len(documents) - 1) + [True]
    assert KEY not in b"".join(success_run.objects.values()).decode()


def test_req_2032_10_image_success_status(success_run: RunOutcome) -> None:
    Draft202012Validator(AGENT_STATUS).validate(success_run.status)
    Draft202012Validator(PUBLISHED_AGENT_STATUS).validate(success_run.status)
    assert success_run.status["keyCheck"] == "OK"
    assert success_run.status["lastError"] is None
    assert success_run.status["organizationId"] == "org-1"
    assert success_run.status["backfillStartDate"] == _recent_start_date().isoformat()


def test_req_2032_14_image_connects_only_to_anthropic_and_the_bucket(success_run: RunOutcome) -> None:
    assert success_run.proxy_targets == {f"{ANTHROPIC_HOST}:443", f"{BUCKET_HOST}:443"}
    assert len(success_run.anthropic_paths) == len(_console_names(success_run)) * 6


def test_req_2032_10_image_rejected_key(rejected_run: RunOutcome) -> None:
    assert rejected_run.exit_code != 0
    assert _console_names(rejected_run) == []
    assert rejected_run.status["keyCheck"] == "REJECTED"
    assert rejected_run.status["lastError"]["code"] == "ANTHROPIC_KEY_REJECTED"
    Draft202012Validator(AGENT_STATUS).validate(rejected_run.status)
    Draft202012Validator(PUBLISHED_AGENT_STATUS).validate(rejected_run.status)
    assert KEY not in rejected_run.agent_logs
    assert KEY not in json.dumps(rejected_run.status)


def test_req_2032_14_image_rejected_run_connects_only_to_anthropic_and_the_bucket(rejected_run: RunOutcome) -> None:
    assert rejected_run.proxy_targets == {f"{ANTHROPIC_HOST}:443", f"{BUCKET_HOST}:443"}
