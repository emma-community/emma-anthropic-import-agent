"""REQ-2162-07, -13: sign and verify mechanics with a throwaway key pair against a local registry.

The release signs keyless in GitHub Actions; here the same `cosign verify` mechanics run with a key instead, against a
plain-HTTP registry container, so a signed digest verifies and an unsigned or different one does not.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest
from docker.errors import ImageNotFound
from testcontainers.core.container import DockerContainer
from testcontainers.core.docker_client import DockerClient
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests.docker_tools import COSIGN_IMAGE, REGISTRY_IMAGE
from tests.helpers import PYTHON_IMAGE

pytestmark = pytest.mark.integration

REPOSITORY = "emma-anthropic-import-agent"
MANIFEST_TYPES = ",".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
    ]
)
SIGN_FLAGS = "--key cosign.key --allow-insecure-registry --tlog-upload=false --yes"
VERIFY_FLAGS = "--key cosign.pub --allow-insecure-registry --insecure-ignore-tlog"


@dataclass(frozen=True)
class Registry:
    cosign: DockerContainer
    signed_digest: str
    other_digest: str
    unsigned_digest: str

    def run(self, command: str) -> tuple[int, str]:
        result = self.cosign.exec(["sh", "-c", f"cd /tmp && {command}"])
        return result.exit_code or 0, result.output.decode(errors="replace")

    def reference(self, digest: str, name: str = REPOSITORY) -> str:
        return f"localhost:5000/{name}@{digest}"


def _digest(host: str, port: str, name: str, tag: str) -> str:
    response = httpx.head(f"http://{host}:{port}/v2/{name}/manifests/{tag}", headers={"Accept": MANIFEST_TYPES})
    response.raise_for_status()
    digest = response.headers["Docker-Content-Digest"]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    return digest


def _push(local_image: str, host: str, port: str, name: str, tag: str) -> str:
    client = DockerClient().client
    try:
        image = client.images.get(local_image)
    except ImageNotFound:
        image = client.images.pull(local_image)
    repository = f"{host}:{port}/{name}"
    image.tag(repository, tag=tag)
    client.images.push(repository, tag=tag)
    return _digest(host, port, name, tag)


@pytest.fixture(scope="module")
def registry(agent_image: str) -> Iterator[Registry]:
    registry = (
        DockerContainer(REGISTRY_IMAGE)
        .with_exposed_ports(5000)
        .waiting_for(LogMessageWaitStrategy("listening on").with_startup_timeout(60))
    )
    with registry:
        # cosign shares the registry's network namespace, so it reaches the registry as localhost:5000 over plain HTTP.
        cosign = (
            DockerContainer(COSIGN_IMAGE)
            .with_kwargs(entrypoint=["sleep"], network_mode=f"container:{registry.get_wrapped_container().id}")
            .with_command("600")
            .with_env("COSIGN_PASSWORD", "")
        )
        with cosign:
            host, port = registry.get_container_host_ip(), str(registry.get_exposed_port(5000))
            signed = _push(agent_image, host, port, REPOSITORY, "1.0.0")
            other = _push(PYTHON_IMAGE, host, port, REPOSITORY, "1.0.0")
            unsigned = _push(PYTHON_IMAGE, host, port, "unsigned", "1.0.0")
            assert len({signed, other}) == 2
            fixture = Registry(cosign, signed, other, unsigned)
            code, output = fixture.run("cosign generate-key-pair")
            assert code == 0, output
            code, output = fixture.run(f"cosign sign {SIGN_FLAGS} {fixture.reference(signed)}")
            assert code == 0, output
            yield fixture


def test_req_2162_07_sign_and_verify(registry: Registry) -> None:
    code, output = registry.run(f"cosign verify {VERIFY_FLAGS} {registry.reference(registry.signed_digest)}")
    assert code == 0, output


def test_req_2162_13_tampered_image_fails_verification(registry: Registry) -> None:
    """A different image pushed under the same tag has another digest, which carries no signature."""
    code, output = registry.run(f"cosign verify {VERIFY_FLAGS} {registry.reference(registry.other_digest)}")
    assert code != 0
    assert "Error: no signatures found" in output


def test_req_2162_07_unsigned_image_fails_verification(registry: Registry) -> None:
    code, output = registry.run(
        f"cosign verify {VERIFY_FLAGS} {registry.reference(registry.unsigned_digest, 'unsigned')}"
    )
    assert code != 0
    assert "Error: no signatures found" in output
