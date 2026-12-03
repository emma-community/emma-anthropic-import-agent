"""REQ-2162-09, -10, -14, -16: the Helm chart, rendered by helm from a pinned image."""

import hashlib
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.docker_tools import HELM_IMAGE, ToolResult, run_tool

REPO = Path(__file__).resolve().parent.parent
CHART = REPO / "deploy" / "helm" / "emma-anthropic-import-agent"
DIGEST = "sha256:" + "ab" * 32
ENDPOINT = "https://s3.eu-central-1.amazonaws.com"
BUCKET = "emma-agent-bucket"
REQUIRED = {
    "image.digest": DIGEST,
    "agent.backfillStartDate": "2026-01-01",
    "agent.key.existingSecret": "anthropic-admin-key",
    "agent.bucket.existingSecret": "agent-bucket-keys",
    "agent.bucket.endpointUrl": ENDPOINT,
    "agent.bucket.name": BUCKET,
}


def helm(
    command: str,
    overrides: dict[str, str] | None = None,
    drop: tuple[str, ...] = (),
    release: str = "release",
    typed: dict[str, str] | None = None,
) -> ToolResult:
    """`typed` values are passed with --set, so `true` or `5` arrive as a boolean or a number, not a string."""
    values = {key: value for key, value in {**REQUIRED, **(overrides or {})}.items() if key not in drop}
    arguments = [command, release, "/chart"] if command == "template" else [command, "/chart"]
    for key, value in values.items():
        arguments += ["--set-string", f"{key}={value}"]
    for key, value in (typed or {}).items():
        arguments += ["--set", f"{key}={value}"]
    files: dict[str, Path | bytes] = {"/chart": CHART}
    return run_tool(HELM_IMAGE, arguments, files=files)


class _NoDuplicateKeys(yaml.SafeLoader):
    """A YAML loader that fails on a repeated mapping key, which PyYAML would otherwise overwrite silently."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        duplicates = {key for key in keys if keys.count(key) > 1}
        if duplicates:
            raise AssertionError(f"duplicate YAML keys {sorted(map(str, duplicates))}")
        return super().construct_mapping(node, deep=deep)


def render(
    overrides: dict[str, str] | None = None,
    drop: tuple[str, ...] = (),
    release: str = "release",
    typed: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    result = helm("template", overrides, drop, release, typed)
    assert result.exit_code == 0, result.stderr
    return [document for document in yaml.load_all(result.stdout, Loader=_NoDuplicateKeys) if document]  # noqa: S506


def _kind(documents: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [document for document in documents if document["kind"] == kind]


def _env(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["name"]: item for item in container["env"]}


def _cron_container(documents: list[dict[str, Any]]) -> dict[str, Any]:
    container: dict[str, Any] = _kind(documents, "CronJob")[0]["spec"]["jobTemplate"]["spec"]["template"]["spec"][
        "containers"
    ][0]
    return container


def expected_schedule(endpoint: str, bucket: str, prefix: str) -> str:
    """The agent's own formula: sha256 of endpoint, bucket and prefix, first 4 bytes big-endian, modulo 360 minutes."""
    digest = hashlib.sha256(f"{endpoint}\n{bucket}\n{prefix}".encode()).digest()
    minute_of_day = int.from_bytes(digest[:4], "big") % 360
    return f"{minute_of_day % 60} {minute_of_day // 60} * * *"


@pytest.mark.integration
def test_req_2162_10_helm_lint(docker_daemon: None) -> None:
    result = helm("lint")
    assert result.exit_code == 0, result.stdout + result.stderr


@pytest.mark.integration
def test_req_2162_10_render_defaults(docker_daemon: None) -> None:
    documents = render()
    assert sorted(document["kind"] for document in documents) == ["CronJob", "Job", "ServiceAccount"]
    cron = _kind(documents, "CronJob")[0]
    assert cron["spec"]["timeZone"] == "Etc/UTC"
    assert cron["spec"]["concurrencyPolicy"] == "Forbid"
    minute, hour = cron["spec"]["schedule"].split()[:2]
    assert 0 <= int(minute) <= 59
    assert 0 <= int(hour) <= 5
    job = _kind(documents, "Job")[0]
    assert re.fullmatch(r"release-first-run-[0-9a-f]{8}", job["metadata"]["name"])
    for container in (_cron_container(documents), job["spec"]["template"]["spec"]["containers"][0]):
        assert container["args"] == ["run"]
        assert container["image"] == f"ghcr.io/emma-community/emma-anthropic-import-agent:1.0.0@{DIGEST}"
        assert container["imagePullPolicy"] == "IfNotPresent"
        assert container["securityContext"] == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        }
        assert container["resources"]["requests"] == {"cpu": "1", "memory": "512Mi"}
        env = _env(container)
        assert "AGENT_RUN_TIME" not in env
        assert env["ANTHROPIC_ADMIN_API_KEY"]["valueFrom"]["secretKeyRef"] == {
            "name": "anthropic-admin-key",
            "key": "key",
        }
        assert env["AGENT_BUCKET_ACCESS_KEY_ID"]["valueFrom"]["secretKeyRef"] == {
            "name": "agent-bucket-keys",
            "key": "accessKeyId",
        }
    pod = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001
    assert pod["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}]
    for template in _pod_templates(documents).values():
        assert template["spec"]["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}]
        assert template["spec"]["containers"][0]["volumeMounts"] == [{"name": "tmp", "mountPath": "/tmp"}]


@pytest.mark.integration
def test_req_2162_10_render_schedule_derived(docker_daemon: None) -> None:
    def schedule(overrides: dict[str, str] | None = None) -> str:
        return str(_kind(render(overrides), "CronJob")[0]["spec"]["schedule"])

    assert schedule() == schedule() == expected_schedule(ENDPOINT, BUCKET, "")
    other = {"agent.bucket.name": "another-bucket", "agent.bucket.prefix": "emma/prod"}
    assert schedule(other) == expected_schedule(ENDPOINT, "another-bucket", "emma/prod")
    assert schedule({"agent.runTime": "03:15"}) == "15 3 * * *"
    for hour in schedule().split()[1:2]:
        assert 0 <= int(hour) <= 5


@pytest.mark.integration
def test_req_2162_09_render_no_digest_fails(docker_daemon: None) -> None:
    result = helm("template", drop=("image.digest",))
    assert result.exit_code != 0
    assert "image.digest is required: set it to the sha256 digest of the released image" in result.stderr
    malformed = helm("template", {"image.digest": "latest"})
    assert malformed.exit_code != 0
    assert "image.digest must look like sha256:<64 hex characters>" in malformed.stderr


@pytest.mark.integration
def test_req_2162_10_render_run_time_settable(docker_daemon: None) -> None:
    documents = render({"agent.runTime": "03:15"})
    assert _env(_cron_container(documents))["AGENT_RUN_TIME"]["value"] == "03:15"
    assert _kind(documents, "CronJob")[0]["spec"]["schedule"] == "15 3 * * *"
    invalid = helm("template", {"agent.runTime": "25:00"})
    assert invalid.exit_code != 0
    assert "agent.runTime must be HH:MM (UTC)" in invalid.stderr


@pytest.mark.integration
def test_req_2162_10_render_key_sources(docker_daemon: None) -> None:
    aws = _env(
        _cron_container(
            render(
                {
                    "agent.key.source": "aws-secrets-manager",
                    "agent.key.awsSecretId": "emma/admin-key",
                    "agent.key.awsRegion": "eu-central-1",
                },
                drop=("agent.key.existingSecret",),
            )
        )
    )
    assert aws["AGENT_KEY_SOURCE"]["value"] == "aws-secrets-manager"
    assert aws["AGENT_KEY_AWS_SECRET_ID"]["value"] == "emma/admin-key"
    assert aws["AGENT_KEY_AWS_REGION"]["value"] == "eu-central-1"
    assert "ANTHROPIC_ADMIN_API_KEY" not in aws
    azure = _env(
        _cron_container(
            render(
                {
                    "agent.key.source": "azure-key-vault",
                    "agent.key.azureVaultUrl": "https://vault.example.net",
                    "agent.key.azureSecretName": "admin-key",
                },
                drop=("agent.key.existingSecret",),
            )
        )
    )
    assert azure["AGENT_KEY_SOURCE"]["value"] == "azure-key-vault"
    assert azure["AGENT_KEY_AZURE_VAULT_URL"]["value"] == "https://vault.example.net"
    assert azure["AGENT_KEY_AZURE_SECRET_NAME"]["value"] == "admin-key"
    env = _env(_cron_container(render()))
    assert env["AGENT_KEY_SOURCE"]["value"] == "env"
    assert env["AGENT_KEY_ENV_VAR"]["value"] == "ANTHROPIC_ADMIN_API_KEY"
    invalid = helm("template", {"agent.key.source": "file"})
    assert invalid.exit_code != 0
    assert "agent.key.source must be env, aws-secrets-manager or azure-key-vault" in invalid.stderr


@pytest.mark.integration
def test_req_2162_14_render_refetch_job(docker_daemon: None) -> None:
    assert len(_kind(render(), "Job")) == 1
    documents = render({"refetch.enabled": "true", "refetch.from": "2026-01-01"})
    jobs = _kind(documents, "Job")
    assert len(jobs) == 2
    refetch = next(job for job in jobs if job["metadata"]["name"] == "release-refetch-2026-01-01")
    assert refetch["spec"]["template"]["spec"]["containers"][0]["args"] == ["refetch", "--from", "2026-01-01"]
    missing = helm("template", {"refetch.enabled": "true"})
    assert missing.exit_code != 0
    assert "refetch.from is required (YYYY-MM-DD)" in missing.stderr


@pytest.mark.integration
def test_req_2162_09_no_updater(docker_daemon: None) -> None:
    documents = render({"refetch.enabled": "true", "refetch.from": "2026-01-01"})
    assert len(_kind(documents, "CronJob")) == 1
    assert _cron_container(documents)["args"] == ["run"]
    text = yaml.safe_dump(documents)
    assert "latest" not in text
    assert "pull" not in text.replace("imagePullPolicy", "")
    pods = [cron["spec"]["jobTemplate"]["spec"]["template"]["spec"] for cron in _kind(documents, "CronJob")]
    pods += [job["spec"]["template"]["spec"] for job in _kind(documents, "Job")]
    for pod in pods:
        assert len(pod["containers"]) == 1
        assert re.fullmatch(r"\S+:1\.0\.0@sha256:[0-9a-f]{64}", pod["containers"][0]["image"])
        assert pod["containers"][0]["imagePullPolicy"] == "IfNotPresent"


@pytest.mark.integration
def test_req_2162_16_destinations_unchanged(docker_daemon: None) -> None:
    env = _env(_cron_container(render()))
    assert sorted(env) == sorted(
        [
            "AGENT_KEY_SOURCE",
            "AGENT_KEY_ENV_VAR",
            "ANTHROPIC_ADMIN_API_KEY",
            "AGENT_BUCKET_ENDPOINT_URL",
            "AGENT_BUCKET_REGION",
            "AGENT_BUCKET_VIRTUAL_HOSTED",
            "AGENT_BUCKET_NAME",
            "AGENT_BUCKET_ACCESS_KEY_ID",
            "AGENT_BUCKET_SECRET_ACCESS_KEY",
            "AGENT_BACKFILL_START_DATE",
        ]
    )
    for proxy in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "AGENT_CA_BUNDLE"):
        assert proxy not in env
    with_proxy = _env(
        _cron_container(render({"agent.proxy.https": "http://proxy.example:3128", "agent.caBundle": "/ca/ca.pem"}))
    )
    assert with_proxy["HTTPS_PROXY"]["value"] == "http://proxy.example:3128"
    assert with_proxy["AGENT_CA_BUNDLE"]["value"] == "/ca/ca.pem"


def test_req_2162_10_chart_env_covers_readme_variables() -> None:
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    configuration = readme.split("## Configuration")[1].split("\n## ")[0]
    variables = set(re.findall(r"^\| `((?:AGENT|HTTPS?|NO)_[A-Z_]+)`", configuration, re.MULTILINE))
    variables |= {"HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"}
    templates = "".join(path.read_text(encoding="utf-8") for path in (CHART / "templates").iterdir())
    missing = {name for name in variables if name not in templates}
    assert missing == {"AGENT_KEY_FILE"}
    assert "AGENT_KEY_FILE" in readme


def _pod_templates(documents: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    templates = {
        cron["metadata"]["name"]: cron["spec"]["jobTemplate"]["spec"]["template"]
        for cron in _kind(documents, "CronJob")
    }
    templates |= {job["metadata"]["name"]: job["spec"]["template"] for job in _kind(documents, "Job")}
    return templates


@pytest.mark.integration
def test_req_2162_10_first_run_is_an_ordinary_job(docker_daemon: None) -> None:
    documents = render()
    [job] = _kind(documents, "Job")
    assert re.fullmatch(r"release-first-run-[0-9a-f]{8}", job["metadata"]["name"])
    assert job["spec"]["backoffLimit"] == 2
    for document in documents:
        annotations = document["metadata"].get("annotations") or {}
        assert not [name for name in annotations if name.startswith("helm.sh/hook")], document["metadata"]["name"]
    cron = _kind(documents, "CronJob")[0]
    assert cron["spec"]["jobTemplate"]["spec"]["backoffLimit"] == 0
    assert "ttlSecondsAfterFinished" not in cron["spec"]["jobTemplate"]["spec"]
    for any_job in _kind(render({"refetch.enabled": "true", "refetch.from": "2026-01-01"}), "Job"):
        assert "ttlSecondsAfterFinished" not in any_job["spec"]
    assert job["spec"]["template"]["spec"]["containers"][0]["args"] == ["run"]


@pytest.mark.integration
def test_req_2162_10_pod_labels_and_annotations_on_every_pod(docker_daemon: None) -> None:
    defaults = _pod_templates(render({"refetch.enabled": "true", "refetch.from": "2026-01-01"}))
    for name, template in defaults.items():
        assert "annotations" not in template["metadata"], name
        assert "azure.workload.identity/use" not in template["metadata"]["labels"], name
    documents = render(
        {
            "refetch.enabled": "true",
            "refetch.from": "2026-01-01",
            "podLabels.azure\\.workload\\.identity/use": "true",
            "podAnnotations.example\\.com/team": "finops",
        }
    )
    templates = _pod_templates(documents)
    assert len(templates) == 3
    assert {"release", "release-refetch-2026-01-01"} < set(templates)
    for name, template in templates.items():
        labels = template["metadata"]["labels"]
        assert labels["azure.workload.identity/use"] == "true", name
        assert labels["app.kubernetes.io/name"] == "emma-anthropic-import-agent", name
        assert template["metadata"]["annotations"] == {"example.com/team": "finops"}, name
    for document in documents:
        if document["kind"] in ("CronJob", "Job"):
            assert "azure.workload.identity/use" not in document["metadata"]["labels"]


def _first_run_name(overrides: dict[str, str] | None = None, release: str = "release") -> str:
    [job] = [
        job for job in _kind(render(overrides, release=release), "Job") if "-first-run-" in job["metadata"]["name"]
    ]
    name: str = job["metadata"]["name"]
    return name


@pytest.mark.integration
def test_req_2162_10_first_run_name_follows_the_pod_template(docker_daemon: None) -> None:
    name = _first_run_name()
    assert re.fullmatch(r"release-first-run-[0-9a-f]{8}", name)
    assert _first_run_name() == name
    assert _first_run_name({"refetch.enabled": "true", "refetch.from": "2026-01-01"}) == name
    changed = [
        _first_run_name({"image.digest": "sha256:" + "cd" * 32}),
        _first_run_name({"agent.runTime": "03:15"}),
        _first_run_name({"podLabels.team": "finops"}),
    ]
    assert len({name, *changed}) == 4
    for other in changed:
        assert re.fullmatch(r"release-first-run-[0-9a-f]{8}", other)


@pytest.mark.integration
def test_req_2162_10_first_run_name_fits_with_a_long_release_name(docker_daemon: None) -> None:
    release = "r" * 53
    name = _first_run_name(release=release)
    assert len(name) <= 63
    assert re.fullmatch(r"r{44}-first-run-[0-9a-f]{8}", name)


@pytest.mark.integration
def test_req_2162_10_pod_labels_merge_with_chart_labels(docker_daemon: None) -> None:
    documents = render(
        {"podLabels.app\\.kubernetes\\.io/name": "other", "podLabels.team": "finops"},
        typed={"podLabels.azure\\.workload\\.identity/use": "true", "podAnnotations.example\\.com/replicas": "5"},
    )
    for name, template in _pod_templates(documents).items():
        labels = template["metadata"]["labels"]
        assert labels["app.kubernetes.io/name"] == "emma-anthropic-import-agent", name
        assert labels["team"] == "finops", name
        assert labels["azure.workload.identity/use"] == "true", name
        assert template["metadata"]["annotations"] == {"example.com/replicas": "5"}, name
    rendered = helm("template", typed={"podLabels.azure\\.workload\\.identity/use": "true"}, release="release").stdout
    assert 'azure.workload.identity/use": "true"' in rendered
    assert 'azure.workload.identity/use": true' not in rendered


@pytest.mark.integration
def test_req_2162_10_duplicate_label_renders_once(docker_daemon: None) -> None:
    result = helm("template", {"podLabels.app\\.kubernetes\\.io/instance": "other"})
    assert result.exit_code == 0, result.stderr
    first_run = result.stdout.split("# Source: emma-anthropic-import-agent/templates/job-install.yaml")[1]
    template = first_run.split("  template:")[1].split("    spec:")[0]
    assert template.count("app.kubernetes.io/instance") == 1
    assert '"app.kubernetes.io/instance": "release"' in template


@pytest.mark.integration
@pytest.mark.parametrize("release", ["yes", "1e3", "0x1f", "null"])
def test_req_2162_10_release_name_stays_a_string(docker_daemon: None, release: str) -> None:
    documents = render(release=release)
    for document in documents:
        assert document["metadata"]["labels"]["app.kubernetes.io/instance"] == release
    for name, template in _pod_templates(documents).items():
        labels = template["metadata"]["labels"]
        assert labels["app.kubernetes.io/instance"] == release, name
        assert labels["app.kubernetes.io/managed-by"] == "Helm", name
        assert labels["helm.sh/chart"] == "emma-anthropic-import-agent-1.0.0", name
