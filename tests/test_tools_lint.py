"""REQ-2162-06, -15: actionlint on the workflows, from a pinned image."""

from pathlib import Path

import pytest

from tests.docker_tools import ACTIONLINT_IMAGE, REPO, run_tool

pytestmark = pytest.mark.integration


def test_req_2162_15_actionlint(docker_daemon: None) -> None:
    workflows: list[Path] = sorted((REPO / ".github" / "workflows").glob("*.yml"))
    assert [path.name for path in workflows] == ["build.yml", "release.yml"]
    files: dict[str, Path | bytes] = {f"/repo/.github/workflows/{path.name}": path for path in workflows}
    files["/repo/.git/HEAD"] = b"ref: refs/heads/main\n"  # actionlint looks for the repository root
    result = run_tool(ACTIONLINT_IMAGE, ["-color"], files=files, working_dir="/repo")
    assert result.exit_code == 0, result.stdout + result.stderr
