from collections.abc import Iterator
from pathlib import Path

import boto3
import pytest
from moto import mock_aws
from testcontainers.core.docker_client import DockerClient
from testcontainers.core.image import DockerImage

from finops_anthropic_import_agent.masking import install_log_masking
from finops_anthropic_import_agent.storage import Storage
from tests.helpers import BUCKET, FakeClock, make_config, make_storage


@pytest.fixture(autouse=True)
def _masking() -> None:
    install_log_masking()


@pytest.fixture
def s3() -> Iterator[None]:
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=BUCKET)
        yield


@pytest.fixture
def storage(s3: None) -> Storage:
    return make_storage(make_config().bucket)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket

    from tests.helpers import public_resolver

    monkeypatch.setattr(socket, "getaddrinfo", public_resolver)


@pytest.fixture(scope="session")
def docker_daemon() -> None:
    """Skips the integration tests, with the reason, when no Docker daemon answers."""
    try:
        DockerClient().client.ping()
    except Exception as exc:  # no docker package socket, no daemon, wrong DOCKER_HOST
        pytest.skip(f"Docker is not available ({type(exc).__name__}); run the integration tests with Docker")


@pytest.fixture(scope="session")
def agent_image(docker_daemon: None) -> Iterator[str]:
    """The image built from the Dockerfile, built once per test session."""
    with DockerImage(
        path=Path(__file__).resolve().parent.parent, tag="finops-anthropic-import-agent:integration-test"
    ) as image:
        yield str(image.tag)
