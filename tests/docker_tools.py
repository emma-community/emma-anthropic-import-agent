"""Runs checking tools (helm, shellcheck, actionlint, bash) from pinned container images, with files copied in."""

import io
import tarfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
from docker.errors import ImageNotFound
from docker.models.containers import Container
from testcontainers.core.docker_client import DockerClient

HELM_IMAGE = "alpine/helm@sha256:d899e6316789fec04ee95300a18e454b7942539cbb3d89bde3e0655d6ca2e895"
SHELLCHECK_IMAGE = "koalaman/shellcheck@sha256:2097951f02e735b613f4a34de20c40f937a6c8f18ecb170612c88c34517221fb"
ACTIONLINT_IMAGE = "rhysd/actionlint@sha256:887a259a5a534f3c4f36cb02dca341673c6089431057242cdc931e9f133147e9"
REGISTRY_IMAGE = "registry@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
COSIGN_IMAGE = "ghcr.io/sigstore/cosign/cosign@sha256:fe84ab87222b60d2d87f5efcb8ef3cfd895897c088fbeb973280689c81aedff1"
BASH_IMAGE = "bash@sha256:2cf7ddaf5f6369c16a0359e3bd48e54ada211a2e4e90d87532ad2958d642bdd5"

REPO = Path(__file__).resolve().parent.parent
REQUIRE_DOCKER = "REQUIRE_DOCKER"


def require_docker_daemon(environ: Mapping[str, str]) -> None:
    """Skips the calling test when no Docker daemon answers, or fails it when REQUIRE_DOCKER=1 (the release checks)."""
    try:
        DockerClient().client.ping()
    except Exception as exc:  # no docker package socket, no daemon, wrong DOCKER_HOST
        reason = f"Docker is not available ({type(exc).__name__})"
        if environ.get(REQUIRE_DOCKER) == "1":
            pytest.fail(f"{reason}; {REQUIRE_DOCKER}=1 requires the integration tests to run")
        pytest.skip(f"{reason}; run the integration tests with Docker")


@dataclass(frozen=True)
class ToolResult:
    exit_code: int
    stdout: str
    stderr: str


def _archive(files: dict[str, Path | bytes], modes: dict[str, int]) -> bytes:
    """A tar archive with each source at its path inside the container; a directory is added with its content."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for destination, source in files.items():
            name = destination.lstrip("/")
            if isinstance(source, bytes):
                info = tarfile.TarInfo(name)
                info.size = len(source)
                info.mode = modes.get(destination, 0o644)
                tar.addfile(info, io.BytesIO(source))
            elif Path(source).is_dir():
                tar.add(source, arcname=name, filter=_without_owner)
            else:
                info = tar.gettarinfo(str(source), arcname=name)
                info.mode = modes.get(destination, 0o644)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                with source.open("rb") as handle:
                    tar.addfile(info, handle)
    return buffer.getvalue()


def _without_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    return info


def run_tool(
    image: str,
    command: list[str],
    *,
    files: dict[str, Path | bytes] | None = None,
    modes: dict[str, int] | None = None,
    entrypoint: list[str] | None = None,
    environment: dict[str, str] | None = None,
    working_dir: str | None = None,
    timeout: int = 300,
) -> ToolResult:
    """Creates the container, copies the files in, runs it to the end and returns its exit code and output."""
    client = DockerClient().client
    try:
        client.images.get(image)
    except ImageNotFound:
        client.images.pull(image)
    container: Container = client.containers.create(
        image, command, entrypoint=entrypoint, environment=environment, working_dir=working_dir
    )
    try:
        if files:
            container.put_archive("/", _archive(files, modes or {}))
        container.start()
        exit_code = wait_for_exit(container, timeout)
        stdout = container.logs(stdout=True, stderr=False).decode(errors="replace")
        stderr = container.logs(stdout=False, stderr=True).decode(errors="replace")
        return ToolResult(exit_code, stdout, stderr)
    finally:
        container.remove(force=True)


def wait_for_exit(container: Container, timeout: int) -> int:
    """Polls the container state instead of the blocking wait call.

    Docker Desktop sometimes never answers a wait request for a container that has already exited,
    so a blocking wait can hang until its timeout even though the tool finished.
    """
    deadline = time.monotonic() + timeout
    while True:
        container.reload()
        state = container.attrs["State"]
        if state["Status"] in ("exited", "dead"):
            return int(state["ExitCode"])
        if time.monotonic() > deadline:
            raise TimeoutError(f"container {container.short_id} still {state['Status']} after {timeout} s")
        time.sleep(0.1)
