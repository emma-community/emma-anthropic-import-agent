"""The AWS Fargate template, run against a fake `aws` CLI in a pinned bash container."""

import base64
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.docker_tools import BASH_IMAGE, REPO, SHELLCHECK_IMAGE, ToolResult, run_tool
from tests.test_aws_template import Call, _parse_log

INSTALL = REPO / "deploy" / "aws-fargate" / "install.sh"
UNINSTALL = REPO / "deploy" / "aws-fargate" / "uninstall.sh"
TESTS = Path(__file__).resolve().parent
FAKES = [TESTS / "aws_fargate_fakes" / "aws", TESTS / "aws_fakes" / "cosign", TESTS / "aws_fakes" / "sleep"]

ADMIN_KEY = "sk-ant-test-123"
DIGEST = "sha256:" + "ab" * 32
IMAGE = f"ghcr.io/emma-community/emma-anthropic-import-agent@{DIGEST}"
ACCOUNT = "123456789012"
PREFIX = "emma-anthropic-agent"
BASE_ENV = {"BUCKET_NAME": "emma-agent-bucket", "AGENT_BACKFILL_START_DATE": "2026-01-01", "AGENT_IMAGE_DIGEST": DIGEST}
CREATES = (
    "s3api create-bucket",
    "iam create-user",
    "secretsmanager create-secret",
    "logs create-log-group",
    "iam create-role",
    "ecs create-cluster",
    "ec2 create-security-group",
    "ecs register-task-definition",
    "scheduler create-schedule",
    "ecs run-task",
)


DUMP = 'for f in stdout stderr calls files; do echo "==$f"; cat /work/$f.*; echo; done'


@dataclass(frozen=True)
class Run:
    result: ToolResult
    calls: list[Call]
    files: list[tuple[str, str, bytes]]

    @property
    def commands(self) -> list[str]:
        return [call.command for call in self.calls]

    def find(self, command: str) -> list[Call]:
        return [call for call in self.calls if call.command == command]

    def file(self, option: str, index: int = 0) -> bytes:
        return [content for opt, _, content in self.files if opt == option][index]

    def role_policy(self, role_suffix: str) -> dict[str, Any]:
        call = next(c for c in self.find("iam put-role-policy") if c.option("--role-name") == f"{PREFIX}-{role_suffix}")
        policy: dict[str, Any] = json.loads(call.option("--policy-document"))
        return policy


def _run(script: Path, stdin: str, environment: dict[str, str]) -> Run:
    driver = f"""
export PATH=/fakebin:$PATH FAKE_AWS_LOG=/work/calls.log FAKE_FILE_LOG=/work/files.log
: > /work/calls.log
: > /work/files.log
printf '%s' {shlex.quote(stdin)} | bash /work/script.sh > /work/stdout.txt 2> /work/stderr.txt
echo "exit=$?"
"""
    files: dict[str, Path | bytes] = {f"/fakebin/{fake.name}": fake for fake in FAKES}
    files |= {"/work/script.sh": script, "/work/driver.sh": driver.encode()}
    result = run_tool(
        BASH_IMAGE,
        ["bash", "-c", f"bash /work/driver.sh; {DUMP}"],
        files=files,
        modes={f"/fakebin/{fake.name}": 0o755 for fake in FAKES},
        environment={"AWS_REGION": "eu-central-1", **environment},
    )
    sections = dict(re.findall(r"^==(\w+)\n(.*?)(?=^==\w+\n|\Z)", result.stdout, re.DOTALL | re.MULTILINE))
    exit_code = int(re.search(r"exit=(\d+)", result.stdout.split("==stdout")[0]).group(1))  # type: ignore[union-attr]
    recorded = [line.split("\t", 2) for line in sections.get("files", "").splitlines() if line]
    return Run(
        ToolResult(exit_code, sections.get("stdout", ""), sections.get("stderr", "")),
        _parse_log(sections.get("calls", "")),
        [(option, mode, base64.b64decode(content)) for option, mode, content in recorded],
    )


def _install(environment: dict[str, str] | None = None) -> Run:
    return _run(INSTALL, f"{ADMIN_KEY}\n", {**BASE_ENV, **(environment or {})})


@pytest.fixture(scope="module")
def full_run(docker_daemon: None) -> Run:
    return _install({"AGENT_BUCKET_PREFIX": "/emma/prod/", "AGENT_RUN_TIME": "03:07"})


@pytest.fixture(scope="module")
def rerun(docker_daemon: None) -> Run:
    return _install({"FAKE_EXISTING": "true"})


@pytest.mark.integration
@pytest.mark.parametrize("script", [INSTALL, UNINSTALL], ids=["install", "uninstall"])
def test_shellcheck(docker_daemon: None, script: Path) -> None:
    result = run_tool(SHELLCHECK_IMAGE, ["--shell=bash", "/work/script.sh"], files={"/work/script.sh": script})
    assert result.exit_code == 0, result.stdout + result.stderr


@pytest.mark.integration
def test_full_run_creates_in_order(full_run: Run) -> None:
    assert full_run.result.exit_code == 0, full_run.result.stderr
    position = -1
    for command in ("sts get-caller-identity", "ec2 describe-subnets", *CREATES):
        position = full_run.commands.index(command, position + 1)
    assert full_run.commands.count("iam create-role") == 3
    assert full_run.commands.count("iam create-access-key") == 2
    assert "ec2 authorize-security-group-ingress" not in full_run.commands
    assert "first run finished without an error" in full_run.result.stderr


@pytest.mark.integration
def test_signature_checked_before_anything_is_created(docker_daemon: None) -> None:
    run = _install({"FAKE_COSIGN_EXIT": "1"})
    assert run.result.exit_code == 1
    assert "signature check failed" in run.result.stderr
    assert not set(CREATES) & set(run.commands)


@pytest.mark.integration
def test_region_without_default_vpc_fails_before_anything_is_created(docker_daemon: None) -> None:
    run = _install({"FAKE_DEFAULT_VPC": "None"})
    assert run.result.exit_code == 1
    assert "has no default VPC" in run.result.stderr
    assert not set(CREATES) & set(run.commands)


@pytest.mark.integration
def test_task_definition(full_run: Run) -> None:
    definition = json.loads(full_run.file("--cli-input-json"))
    assert definition["family"] == PREFIX
    assert definition["requiresCompatibilities"] == ["FARGATE"]
    assert definition["runtimePlatform"]["cpuArchitecture"] == "ARM64"
    assert definition["executionRoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-task-exec"
    assert definition["taskRoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-task"
    (container,) = definition["containerDefinitions"]
    assert container["image"] == IMAGE
    assert container["command"] == ["run"]
    assert container["readonlyRootFilesystem"] is True
    assert container["linuxParameters"]["capabilities"]["drop"] == ["ALL"]
    assert container["mountPoints"] == [{"sourceVolume": "tmp", "containerPath": "/tmp"}]
    environment = {entry["name"]: entry["value"] for entry in container["environment"]}
    assert environment["AGENT_KEY_SOURCE"] == "aws-secrets-manager"
    assert environment["AGENT_KEY_AWS_SECRET_ID"].endswith(f":secret:{PREFIX}/admin-api-key-AbCdEf")
    assert environment["AGENT_BUCKET_PREFIX"] == "emma/prod"
    assert environment["AGENT_BUCKET_ENDPOINT_URL"] == "https://s3.eu-central-1.amazonaws.com"
    assert "AGENT_RUN_TIME" not in environment
    secrets = {entry["name"]: entry["valueFrom"] for entry in container["secrets"]}
    for name in ("AGENT_BUCKET_ACCESS_KEY_ID", "AGENT_BUCKET_SECRET_ACCESS_KEY"):
        assert secrets[name].endswith(f":secret:{PREFIX}/agent-bucket-key-AbCdEf:{name}::")


@pytest.mark.integration
def test_schedule(full_run: Run) -> None:
    call = full_run.find("scheduler create-schedule")[0]
    assert call.option("--schedule-expression") == "cron(7 3 * * ? *)"
    assert call.option("--schedule-expression-timezone") == "UTC"
    target = json.loads(full_run.file("--target"))
    assert target["Arn"] == f"arn:aws:ecs:eu-central-1:{ACCOUNT}:cluster/{PREFIX}"
    assert target["RoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-scheduler"
    network = target["EcsParameters"]["NetworkConfiguration"]["awsvpcConfiguration"]
    assert network["Subnets"] == ["subnet-aaa", "subnet-bbb"]
    assert network["SecurityGroups"] == ["sg-123"]
    assert network["AssignPublicIp"] == "ENABLED"


@pytest.mark.integration
def test_role_policies_are_scoped(full_run: Run) -> None:
    task = full_run.role_policy("task")["Statement"]
    assert task == [
        {
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": f"arn:aws:secretsmanager:eu-central-1:{ACCOUNT}:secret:{PREFIX}/admin-api-key-AbCdEf",
        }
    ]
    execution = full_run.role_policy("task-exec")["Statement"]
    assert execution[0]["Resource"].endswith(f":secret:{PREFIX}/agent-bucket-key-AbCdEf")
    assert execution[1]["Resource"] == f"arn:aws:logs:eu-central-1:{ACCOUNT}:log-group:/ecs/{PREFIX}:*"
    run_task, pass_role = full_run.role_policy("scheduler")["Statement"]
    assert run_task["Action"] == "ecs:RunTask"
    cluster = f"arn:aws:ecs:eu-central-1:{ACCOUNT}:cluster/{PREFIX}"
    assert run_task["Condition"] == {"ArnEquals": {"ecs:cluster": cluster}}
    assert pass_role["Condition"] == {"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}}
    for call in full_run.find("iam create-role"):
        trust = json.loads(call.option("--assume-role-policy-document"))
        assert trust["Statement"][0]["Condition"] == {"StringEquals": {"aws:SourceAccount": ACCOUNT}}


@pytest.mark.integration
def test_secrets_only_through_files(full_run: Run) -> None:
    arguments = " ".join(" ".join(call.args) for call in full_run.calls)
    for secret in (ADMIN_KEY, "agent-secret-test-456"):
        assert secret not in arguments
    secrets = [(mode, content) for option, mode, content in full_run.files if option == "--secret-string"]
    assert [mode for mode, _ in secrets] == ["600", "600"]
    assert secrets[0][1] == ADMIN_KEY.encode()
    assert json.loads(secrets[1][1]) == {
        "AGENT_BUCKET_ACCESS_KEY_ID": "AKIAAGENT",
        "AGENT_BUCKET_SECRET_ACCESS_KEY": "agent-secret-test-456",
    }
    assert "Secret Access Key: emma-secret-test-789" in full_run.result.stdout


@pytest.mark.integration
def test_rerun_reuses_resources_and_replaces_keys(rerun: Run) -> None:
    assert rerun.result.exit_code == 0, rerun.result.stderr
    for command in (
        "s3api create-bucket",
        "iam create-user",
        "logs create-log-group",
        "iam create-role",
        "ec2 create-security-group",
        "scheduler create-schedule",
    ):
        assert command not in rerun.commands, command
    deleted = [call.option("--access-key-id") for call in rerun.find("iam delete-access-key")]
    assert deleted == [f"AKIAOLD-{PREFIX}-agent", f"AKIAOLD-{PREFIX}-emma-read"]
    assert rerun.commands.count("iam create-access-key") == 2
    assert rerun.commands.count("iam update-assume-role-policy") == 3
    assert rerun.commands.count("secretsmanager put-secret-value") == 2
    assert len(rerun.find("scheduler update-schedule")) == 1
    target = json.loads(rerun.file("--target"))
    assert target["EcsParameters"]["NetworkConfiguration"]["awsvpcConfiguration"]["SecurityGroups"] == ["sg-old"]


@pytest.mark.integration
def test_failed_first_run_is_reported(docker_daemon: None) -> None:
    run = _install({"FAKE_EXIT_CODE": "1"})
    assert run.result.exit_code == 0, run.result.stderr
    assert "first run failed (exit code 1" in run.result.stderr


@pytest.mark.integration
def test_uninstall_needs_the_prefix_typed(docker_daemon: None) -> None:
    run = _run(UNINSTALL, "wrong\n", {})
    assert run.result.exit_code == 1
    assert run.calls == []


@pytest.mark.integration
def test_uninstall_removes_everything_but_the_bucket(docker_daemon: None) -> None:
    run = _run(UNINSTALL, f"{PREFIX}\n", {"FAKE_EXISTING": "true"})
    assert run.result.exit_code == 0, run.result.stderr
    position = -1
    for command in (
        "scheduler delete-schedule",
        "ecs delete-cluster",
        "ecs deregister-task-definition",
        "logs delete-log-group",
        "ec2 delete-security-group",
        "iam delete-role",
        "secretsmanager delete-secret",
        "iam delete-access-key",
        "iam delete-user",
    ):
        position = run.commands.index(command, position + 1)
    assert run.commands.count("iam delete-role") == 3
    assert run.commands.count("iam delete-user") == 2
    assert "s3 rb" not in run.commands
