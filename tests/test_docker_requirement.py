"""REQ-2162-21: the release checks fail instead of skipping the integration tests when Docker is missing."""

import pytest

from tests import docker_tools


class _NoDaemon:
    @property
    def client(self) -> object:
        raise ConnectionError("no daemon")


@pytest.fixture
def no_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tests.docker_tools.DockerClient", _NoDaemon)


@pytest.mark.parametrize("environ", [{}, {"REQUIRE_DOCKER": "0"}, {"REQUIRE_DOCKER": ""}])
def test_req_2162_21_missing_docker_skips_locally(no_daemon: None, environ: dict[str, str]) -> None:
    with pytest.raises(pytest.skip.Exception) as outcome:
        docker_tools.require_docker_daemon(environ)
    assert str(outcome.value) == "Docker is not available (ConnectionError); run the integration tests with Docker"


def test_req_2162_21_missing_docker_fails_when_required(no_daemon: None) -> None:
    with pytest.raises(pytest.fail.Exception) as outcome:
        docker_tools.require_docker_daemon({"REQUIRE_DOCKER": "1"})
    assert str(outcome.value) == (
        "Docker is not available (ConnectionError); REQUIRE_DOCKER=1 requires the integration tests to run"
    )


def test_req_2162_21_available_docker_neither_skips_nor_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Daemon:
        class client:  # noqa: N801
            @staticmethod
            def ping() -> bool:
                return True

    monkeypatch.setattr("tests.docker_tools.DockerClient", _Daemon)
    docker_tools.require_docker_daemon({"REQUIRE_DOCKER": "1"})
