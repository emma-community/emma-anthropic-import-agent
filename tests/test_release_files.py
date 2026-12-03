"""REQ-2162-06, -07, -08, -15: versions, release workflow and CI workflows."""

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.docker_tools import BASH_IMAGE, run_tool

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
CHART = REPO / "deploy" / "helm" / "emma-anthropic-import-agent"
IDENTITY = "https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v"
ISSUER = "https://token.actions.githubusercontent.com"


def _workflow(name: str) -> dict[str, Any]:
    document: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return document


def _triggers(workflow: dict[str, Any]) -> Any:
    return workflow.get("on", workflow.get(True))  # PyYAML reads the key `on` as True


def _steps(workflow: dict[str, Any], job: str) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = workflow["jobs"][job]["steps"]
    return steps


def _step_index(steps: list[dict[str, Any]], needle: str) -> int:
    for index, step in enumerate(steps):
        if (
            needle in str(step.get("run", ""))
            or needle in str(step.get("name", ""))
            or needle in str(step.get("uses", ""))
        ):
            return index
    raise AssertionError(needle)


def test_req_2162_08_versions_agree() -> None:
    version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert version == "1.0.0"
    changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
    assert re.search(rf"^## {re.escape(version)} - \d{{4}}-\d{{2}}-\d{{2}}$", changelog, re.MULTILINE)
    chart = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["version"] == version
    assert chart["appVersion"] == version
    values = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))
    assert values["image"]["tag"] == version
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    references = re.findall(r"emma-anthropic-import-agent:([^\s@]+)", readme)
    assert references
    assert set(references) == {version}
    chart_references = re.findall(r"oci://ghcr\.io/emma-community/charts/emma-anthropic-import-agent(\S*)", readme)
    assert chart_references.count("@sha256:<chart") == 3
    assert not [reference for reference in chart_references if reference.startswith(":")]
    assert not re.search(r"charts/emma-anthropic-import-agent:[^\s@`]+@sha256", readme)
    assert f"install chart version {version} by the digest you verified" in readme
    assert "--version" not in readme
    assert f"refs/tags/v{version}" in readme
    install_script = (REPO / "deploy" / "aws" / "install.sh").read_text(encoding="utf-8")
    assert f'AGENT_VERSION="{version}"' in install_script


def test_req_2162_06_release_workflow_gates() -> None:
    workflow = _workflow("release.yml")
    assert _triggers(workflow) == {"push": {"tags": ["v*"]}}
    steps = _steps(workflow, "release")
    extract = steps[_step_index(steps, "Version from the tag")]
    assert 'version="${GITHUB_REF_NAME#v}"' in extract["run"]
    assert extract["id"] == "version"
    compare = steps[_step_index(steps, "Tag matches pyproject.toml")]
    assert compare["env"]["VERSION"] == "${{ steps.version.outputs.version }}"
    assert '"$project_version" != "$VERSION"' in compare["run"]
    changelog = steps[_step_index(steps, "Changelog has the version")]
    assert 'grep -q "^## ${VERSION} " CHANGELOG.md' in changelog["run"]
    assert workflow["jobs"]["release"]["needs"] == "checks"
    build = steps[_step_index(steps, "docker/build-push-action")]
    assert build["with"]["platforms"] == "linux/amd64,linux/arm64"
    assert build["with"]["push"] is True
    assert build["with"]["tags"] == "${{ env.IMAGE }}:${{ steps.version.outputs.version }}"
    assert workflow["env"]["IMAGE"] == "ghcr.io/emma-community/emma-anthropic-import-agent"
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert not re.search(r"[:@/]latest\b", text)
    assert "steps.version.outputs.version" in text


def test_req_2162_07_release_sets_chart_digest() -> None:
    steps = _steps(_workflow("release.yml"), "release")
    package = steps[_step_index(steps, "Package and push the chart")]
    run = package["run"]
    assert package["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    assert run.index("values.yaml") < run.index("helm package")
    assert 'digest: \\"${DIGEST}\\"' in run


def test_req_2162_07_release_notes_contain_verify_command() -> None:
    workflow = _workflow("release.yml")
    steps = _steps(workflow, "release")
    release = steps[_step_index(steps, "GitHub release")]["run"]
    assert "--certificate-identity ${identity}" in release
    assert (
        'identity="https://github.com/${GITHUB_REPOSITORY}/.github/workflows/release.yml@refs/tags/v${VERSION}"'
        in release
    )
    assert "--certificate-oidc-issuer ${SIGNER_ISSUER}" in release
    assert workflow["env"]["SIGNER_ISSUER"] == ISSUER
    sign_image = steps[_step_index(steps, "Sign the image")]
    assert sign_image["env"]["DIGEST"] == "${{ steps.build.outputs.digest }}"
    assert sign_image["run"] == 'cosign sign --yes "${IMAGE}@${DIGEST}"'
    sign_chart = steps[_step_index(steps, "Sign the chart")]
    assert sign_chart["env"]["DIGEST"] == "${{ steps.chart.outputs.digest }}"
    assert sign_chart["run"] == 'cosign sign --yes "${CHART_REPOSITORY}/${CHART_NAME}@${DIGEST}"'
    assert workflow["env"]["CHART_REPOSITORY"] == "ghcr.io/emma-community/charts"
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert f"--certificate-identity {IDENTITY}1.0.0" in readme
    assert f"--certificate-oidc-issuer {ISSUER}" in readme


def test_req_2162_15_workflows_public_safe() -> None:
    names = sorted(path.name for path in WORKFLOWS.glob("*.yml"))
    assert names == ["build.yml", "release.yml"]
    for name in names:
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        workflow = _workflow(name)
        assert "kubernetes-runner" not in text
        assert "self-hosted" not in text
        assert "shared-workflow" not in text
        assert "pull_request_target" not in text
        assert workflow["permissions"] == {"contents": "read"}
        for job_name, job in workflow["jobs"].items():
            assert job["runs-on"] == "ubuntu-latest"
            if "permissions" in job:
                assert name == "release.yml"
                assert job_name in ("checks", "release")
        for uses in re.findall(r"^\s*(?:- )?uses: (\S+)", text, re.MULTILINE):
            assert re.fullmatch(r"[\w.\-/]+@[0-9a-f]{40}", uses), uses
    release = _workflow("release.yml")
    assert release["jobs"]["checks"]["permissions"] == {"contents": "read"}
    assert release["jobs"]["release"]["permissions"] == {"contents": "write", "packages": "write", "id-token": "write"}
    build = _workflow("build.yml")
    assert "packages" not in str(build)
    assert "id-token" not in str(build)


def test_req_2162_15_gitleaks_step_pinned_with_checksum() -> None:
    workflow = _workflow("build.yml")
    assert workflow["env"]["GITLEAKS_VERSION"] == "8.28.0"
    assert re.fullmatch(r"[0-9a-f]{64}", workflow["env"]["GITLEAKS_SHA256"])
    steps = _steps(workflow, "secret_scan")
    install = steps[_step_index(steps, "Install gitleaks")]["run"]
    assert "releases/download/v${GITLEAKS_VERSION}/" in install
    assert 'echo "${GITLEAKS_SHA256}  gitleaks.tar.gz" | sha256sum -c -' in install
    assert "gitleaks git" in steps[_step_index(steps, "Scan")]["run"]
    triggers = _triggers(workflow)
    assert set(triggers) == {"pull_request", "push", "workflow_dispatch"}


def test_req_2162_21_release_jobs_split_and_hardened() -> None:
    release = _workflow("release.yml")
    assert list(release["jobs"]) == ["checks", "release"]
    checks = release["jobs"]["checks"]
    assert checks["permissions"] == {"contents": "read"}
    assert "needs" not in checks
    check_run = _steps(release, "checks")[_step_index(_steps(release, "checks"), "Checks and tests")]["run"]
    for command in (
        "uv sync --frozen",
        "uv run ruff check .",
        "uv run ruff format --check .",
        "uv run mypy",
        "uv run pytest",
    ):
        assert command in check_run
    job = release["jobs"]["release"]
    assert job["needs"] == "checks"
    assert job["permissions"] == {"contents": "write", "packages": "write", "id-token": "write"}
    release_steps = yaml.safe_dump(job["steps"])
    for forbidden in ("uv sync", "uv run", "pytest", "setup-uv", "actions/cache", "enable-cache"):
        assert forbidden not in release_steps, forbidden


def test_req_2162_21_checkouts_do_not_persist_credentials() -> None:
    checkouts = 0
    for name in ("build.yml", "release.yml"):
        workflow = _workflow(name)
        for job_name in workflow["jobs"]:
            for step in _steps(workflow, job_name):
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    checkouts += 1
                    assert step["with"]["persist-credentials"] is False, (name, job_name)
    assert checkouts == 4


def _chart_step_run() -> str:
    steps = _steps(_workflow("release.yml"), "release")
    run: str = steps[_step_index(steps, "Package and push the chart")]["run"]
    return run


def test_req_2162_21_chart_push_fails_on_errors() -> None:
    run = _chart_step_run()
    assert run.index("set -o pipefail") < run.index('helm push "dist/')
    assert 'helm push "dist/${CHART_NAME}-${VERSION}.tgz" "oci://${CHART_REPOSITORY}" 2>&1 | tee push.log' in run
    digest_sed = run.index('sed -i "s|^  digest:')
    check = run.index('grep -Eqx \'  digest: "sha256:[0-9a-f]{64}"\' "${chart_dir}/values.yaml"')
    assert digest_sed < check < run.index("helm package")
    assert "exit 1" in run[check : run.index("helm package")]


@pytest.mark.integration
@pytest.mark.parametrize(("digest", "exit_code"), [("sha256:" + "ab" * 32, 0), ("", 1), ("sha256:short", 1)])
def test_req_2162_21_chart_step_rejects_missing_digest(docker_daemon: None, digest: str, exit_code: int) -> None:
    run = _chart_step_run()
    up_to_package = run[: run.index("helm lint")]
    files: dict[str, Path | bytes] = {
        "/work/deploy/helm/emma-anthropic-import-agent/values.yaml": CHART / "values.yaml",
        "/work/step.sh": up_to_package.encode(),
    }
    result = run_tool(
        BASH_IMAGE,
        ["bash", "-e", "/work/step.sh"],
        files=files,
        environment={"CHART_NAME": "emma-anthropic-import-agent", "DIGEST": digest, "VERSION": "1.0.0"},
        working_dir="/work",
    )
    assert result.exit_code == exit_code, result.stdout + result.stderr
    if exit_code:
        assert "values.yaml has no image digest after the update" in result.stderr
