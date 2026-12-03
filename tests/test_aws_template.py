"""REQ-2162-09, -12, -13: the AWS template, run against a fake `aws` CLI in a pinned bash container."""

import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests.docker_tools import BASH_IMAGE, REPO, SHELLCHECK_IMAGE, ToolResult, run_tool

SCRIPT = REPO / "deploy" / "aws" / "install.sh"
FAKES = Path(__file__).resolve().parent / "aws_fakes"

ADMIN_KEY = "sk-ant-test-123"
AGENT_SECRET = "agent-secret-test-456"
EMMA_SECRET = "emma-secret-test-789"
DIGEST = "sha256:" + "ab" * 32
IMAGE = f"ghcr.io/emma-community/emma-anthropic-import-agent@{DIGEST}"
READ_ONLY_NOTE = (
    "Use the read-only key you created for emma, or create one with the rights in FR-4.4 and rotate it if unsure"
)
CONNECT_FORM_LABELS = [
    "Endpoint URL",
    "Region",
    "Virtual-hosted-style addressing",
    "Bucket name",
    "Path prefix",
    "Access Key ID",
    "Secret Access Key",
]
FIELD, RECORD = "\x1f", "\x1e"


@dataclass(frozen=True)
class Call:
    args: list[str]

    @property
    def command(self) -> str:
        return " ".join(self.args[:2])

    def option(self, name: str) -> str:
        return self.args[self.args.index(name) + 1]


@dataclass(frozen=True)
class ScriptRun:
    result: ToolResult
    calls: list[Call]
    secret_files: list[dict[str, str]]
    temp_files_left: str

    def find(self, command: str) -> list[Call]:
        return [call for call in self.calls if call.command == command]

    def index(self, command: str) -> int:
        return next(i for i, call in enumerate(self.calls) if call.command == command)

    def policy(self, command: str, name_option: str, name_suffix: str) -> dict[str, Any]:
        call = next(c for c in self.find(command) if c.option(name_option).endswith(name_suffix))
        policy: dict[str, Any] = json.loads(call.option("--policy-document"))
        return policy


def _fakes() -> dict[str, Path | bytes]:
    files: dict[str, Path | bytes] = {f"/fakebin/{path.name}": path for path in FAKES.iterdir() if path.is_file()}
    return files


def _fake_modes() -> dict[str, int]:
    return {f"/fakebin/{path.name}": 0o755 for path in FAKES.iterdir() if path.is_file()}


def _parse_log(text: str) -> list[Call]:
    return [Call(record.split(FIELD)[:-1]) for record in text.split(RECORD) if record.strip(FIELD + "\n")]


def _run_script(stdin: str, environment: dict[str, str]) -> ScriptRun:
    driver = f"""
export PATH=/fakebin:$PATH FAKE_AWS_LOG=/work/calls.log FAKE_SECRET_LOG=/work/secrets.log
: > /work/calls.log
: > /work/secrets.log
printf '%s' {shlex.quote(stdin)} | bash /work/install.sh > /work/stdout.txt 2> /work/stderr.txt
echo "exit=$?"
echo "left=$(for f in $(cut -f1 /work/secrets.log); do test -e "$f" && echo "$f"; done)"
"""
    files: dict[str, Path | bytes] = {**_fakes(), "/work/install.sh": SCRIPT, "/work/driver.sh": driver.encode()}
    result = run_tool(
        BASH_IMAGE,
        [
            "bash",
            "-c",
            'bash /work/driver.sh; for f in stdout stderr calls secrets; do echo "==$f"; cat /work/$f.*; echo; done',
        ],
        files=files,
        modes=_fake_modes(),
        environment={"AWS_REGION": "eu-central-1", **environment},
    )
    sections = dict(re.findall(r"^==(\w+)\n(.*?)(?=^==\w+\n|\Z)", result.stdout, re.DOTALL | re.MULTILINE))
    header = result.stdout.split("==stdout")[0]
    exit_code = int(re.search(r"exit=(\d+)", header).group(1))  # type: ignore[union-attr]
    left = re.search(r"left=(.*)", header)
    secrets = [
        dict(zip(("path", "mode", "content"), line.split("\t", 2), strict=False))
        for line in sections.get("secrets", "").splitlines()
        if line
    ]
    return ScriptRun(
        ToolResult(exit_code, sections.get("stdout", ""), sections.get("stderr", "")),
        _parse_log(sections.get("calls", "")),
        secrets,
        left.group(1).strip() if left else "",
    )


BASE_ENV = {"BUCKET_NAME": "emma-agent-bucket", "AGENT_BACKFILL_START_DATE": "2026-01-01", "AGENT_IMAGE_DIGEST": DIGEST}


@pytest.fixture(scope="module")
def full_run(docker_daemon: None) -> ScriptRun:
    return _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "AGENT_BUCKET_PREFIX": "/emma/prod/"})


@pytest.fixture(scope="module")
def empty_prefix_run(docker_daemon: None) -> ScriptRun:
    return _run_script(f"{ADMIN_KEY}\n", BASE_ENV)


@pytest.fixture(scope="module")
def skip_run(docker_daemon: None) -> ScriptRun:
    return _run_script(
        f"{ADMIN_KEY}\nAKIAHANDMADE\nhandmade-secret\n",
        {**BASE_ENV, "SKIP_BUCKET_SETUP": "true", "BUCKET_ENDPOINT_URL": "https://storage.example.com"},
    )


@pytest.fixture(scope="module")
def user_data(full_run: ScriptRun) -> str:
    return full_run.find("ec2 run-instances")[0].option("--user-data")


@pytest.mark.integration
def test_req_2162_12_script_runs(full_run: ScriptRun) -> None:
    assert full_run.result.exit_code == 0, full_run.result.stderr


@pytest.mark.integration
def test_req_2162_12_shellcheck(docker_daemon: None) -> None:
    result = run_tool(SHELLCHECK_IMAGE, ["--shell=bash", "/work/install.sh"], files={"/work/install.sh": SCRIPT})
    assert result.exit_code == 0, result.stdout + result.stderr


@pytest.mark.integration
def test_req_2162_12_full_run_calls(full_run: ScriptRun) -> None:
    order = [
        "s3api create-bucket",
        "s3api put-public-access-block",
        "iam create-user",
        "iam put-user-policy",
        "iam create-user",
        "iam put-user-policy",
        "iam create-access-key",
        "iam create-access-key",
        "secretsmanager create-secret",
        "secretsmanager create-secret",
        "iam create-role",
        "iam put-role-policy",
        "iam create-instance-profile",
        "ec2 run-instances",
    ]
    commands = [call.command for call in full_run.calls]
    position = -1
    for command in order:
        position = commands.index(command, position + 1)
    assert commands.count("iam create-user") == 2
    assert commands.count("iam put-user-policy") == 2
    assert commands.count("iam create-access-key") == 2
    assert commands.count("secretsmanager create-secret") == 2
    block = full_run.find("s3api put-public-access-block")[0].option("--public-access-block-configuration")
    assert block == "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
    for call in full_run.find("secretsmanager create-secret"):
        assert call.option("--secret-string").startswith("file://")
    run = full_run.find("ec2 run-instances")[0]
    assert run.option("--metadata-options") == "HttpTokens=required,HttpPutResponseHopLimit=2,HttpEndpoint=enabled"
    assert "authorize-security-group-ingress" not in " ".join(commands)
    output = full_run.result.stdout
    assert [label for label in CONNECT_FORM_LABELS if f"{label}: " in output] == CONNECT_FORM_LABELS
    assert "Endpoint URL: https://s3.eu-central-1.amazonaws.com" in output
    assert "Region: eu-central-1" in output
    assert "Virtual-hosted-style addressing: off" in output
    assert "Bucket name: emma-agent-bucket" in output
    assert "Path prefix: emma/prod" in output
    assert "Access Key ID: AKIAEMMA" in output
    assert f"Secret Access Key: {EMMA_SECRET}" in output
    create_bucket = full_run.find("s3api create-bucket")[0]
    assert create_bucket.option("--create-bucket-configuration") == "LocationConstraint=eu-central-1"


@pytest.mark.integration
def test_req_2162_12_agent_policy(full_run: ScriptRun) -> None:
    policy = full_run.policy("iam put-user-policy", "--user-name", "-agent")
    statements = policy["Statement"]
    assert [s["Effect"] for s in statements] == ["Allow"] * 3
    listing, objects, status = statements
    assert listing["Action"] == "s3:ListBucket"
    assert listing["Resource"] == "arn:aws:s3:::emma-agent-bucket"
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["emma/prod/console/*"]}}
    assert objects["Action"] == ["s3:GetObject", "s3:PutObject"]
    assert objects["Resource"] == "arn:aws:s3:::emma-agent-bucket/emma/prod/console/*"
    assert status["Action"] == "s3:PutObject"
    assert status["Resource"] == "arn:aws:s3:::emma-agent-bucket/emma/prod/status/agent.json"
    text = json.dumps(policy)
    assert "s3:DeleteObject" not in text
    assert "s3:*" not in text


@pytest.mark.integration
def test_req_2162_12_emma_policy(full_run: ScriptRun) -> None:
    policy = full_run.policy("iam put-user-policy", "--user-name", "-emma-read")
    listing, objects = policy["Statement"]
    assert listing["Action"] == "s3:ListBucket"
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["emma/prod/console/*", "emma/prod/status/*"]}}
    assert objects["Action"] == "s3:GetObject"
    assert objects["Resource"] == [
        "arn:aws:s3:::emma-agent-bucket/emma/prod/console/raw/*",
        "arn:aws:s3:::emma-agent-bucket/emma/prod/status/agent.json",
    ]
    text = json.dumps(policy)
    assert "s3:PutObject" not in text
    assert "s3:DeleteObject" not in text


@pytest.mark.integration
def test_req_2162_12_instance_role_policy(full_run: ScriptRun) -> None:
    policy = json.loads(full_run.find("iam put-role-policy")[0].option("--policy-document"))
    assert len(policy["Statement"]) == 1
    statement = policy["Statement"][0]
    assert statement["Action"] == "secretsmanager:GetSecretValue"
    assert statement["Resource"] == [
        "arn:aws:secretsmanager:eu-central-1:123456789012:secret:emma-anthropic-agent/admin-api-key-AbCdEf",
        "arn:aws:secretsmanager:eu-central-1:123456789012:secret:emma-anthropic-agent/agent-bucket-key-AbCdEf",
    ]
    assert "s3:" not in json.dumps(policy)


@pytest.mark.integration
def test_req_2162_12_secret_not_on_command_line(full_run: ScriptRun) -> None:
    recorded = FIELD.join(FIELD.join(call.args) for call in full_run.calls)
    for secret in (ADMIN_KEY, AGENT_SECRET):
        assert secret not in recorded
        assert secret not in full_run.result.stdout
        assert secret not in full_run.result.stderr
    assert len(full_run.secret_files) == 2
    admin, bucket = full_run.secret_files
    assert admin["content"] == f"{ADMIN_KEY}\\n"
    assert admin["mode"] == "600"
    assert bucket["mode"] == "600"
    assert bucket["content"] == (
        f"AGENT_BUCKET_ACCESS_KEY_ID=AKIAAGENT\\nAGENT_BUCKET_SECRET_ACCESS_KEY={AGENT_SECRET}\\n"
    )
    assert full_run.temp_files_left == ""


@pytest.mark.integration
def test_req_2162_12_skip_existing_bucket(skip_run: ScriptRun) -> None:
    assert skip_run.result.exit_code == 0, skip_run.result.stderr
    commands = [call.command for call in skip_run.calls]
    for absent in ("s3api create-bucket", "iam create-user", "iam create-access-key", "s3api put-public-access-block"):
        assert absent not in commands
    assert commands.count("secretsmanager create-secret") == 2
    assert "ec2 run-instances" in commands
    output = skip_run.result.stdout
    assert [label for label in CONNECT_FORM_LABELS if f"{label}: " in output] == CONNECT_FORM_LABELS
    assert f"Access Key ID: {READ_ONLY_NOTE}" in output
    assert f"Secret Access Key: {READ_ONLY_NOTE}" in output
    assert "Endpoint URL: https://storage.example.com" in output
    assert skip_run.secret_files[1]["content"] == (
        "AGENT_BUCKET_ACCESS_KEY_ID=AKIAHANDMADE\\nAGENT_BUCKET_SECRET_ACCESS_KEY=handmade-secret\\n"
    )


@pytest.mark.integration
def test_req_2162_12_policies_empty_prefix(empty_prefix_run: ScriptRun) -> None:
    agent = empty_prefix_run.policy("iam put-user-policy", "--user-name", "-agent")
    emma = empty_prefix_run.policy("iam put-user-policy", "--user-name", "-emma-read")
    resources: list[str] = []
    for policy in (agent, emma):
        for statement in policy["Statement"]:
            found = statement["Resource"]
            resources += [found] if isinstance(found, str) else found
    for resource in resources:
        path = resource.removeprefix("arn:aws:s3:::emma-agent-bucket")
        assert path == "" or path.startswith("/console/") or path.startswith("/status/")
        assert "//" not in path
    assert agent["Statement"][0]["Condition"] == {"StringLike": {"s3:prefix": ["console/*"]}}
    assert emma["Statement"][0]["Condition"] == {"StringLike": {"s3:prefix": ["console/*", "status/*"]}}
    assert "Path prefix: \n" in empty_prefix_run.result.stdout


def _user_data_run(user_data: str, cosign_exit: int) -> tuple[ToolResult, list[str], str]:
    driver = """
export PATH=/fakebin:$PATH FAKE_LOG=/work/calls.log
mkdir -p /usr/local/bin && cp /fakebin/cosign /usr/local/bin/cosign
: > /work/calls.log
bash /work/user-data.sh > /work/stdout.txt 2> /work/stderr.txt
echo "exit=$?"
echo "env=$(stat -c '%a %U' /etc/emma-agent/bucket.env 2>/dev/null)"
cat /work/calls.log
"""
    files: dict[str, Path | bytes] = {
        **_fakes(),
        "/work/driver.sh": driver.encode(),
        "/work/user-data.sh": user_data.encode(),
    }
    result = run_tool(
        BASH_IMAGE,
        ["bash", "-c", "bash /work/driver.sh; echo ==stderr; cat /work/stderr.txt"],
        files=files,
        modes=_fake_modes(),
        environment={"FAKE_COSIGN_EXIT": str(cosign_exit)},
    )
    head, _, stderr = result.stdout.partition("==stderr\n")
    exit_code = int(re.search(r"exit=(\d+)", head).group(1))  # type: ignore[union-attr]
    env = re.search(r"env=(.*)", head)
    calls = [line for line in head.splitlines() if line.startswith(("cosign ", "docker ", "aws "))]
    return ToolResult(exit_code, head, stderr), calls, env.group(1) if env else ""


@pytest.mark.integration
def test_req_2162_13_user_data_verifies_before_start(user_data: str) -> None:
    result, calls, _ = _user_data_run(user_data, 0)
    assert result.exit_code == 0, result.stderr
    verify = next(i for i, c in enumerate(calls) if c.startswith("cosign verify"))
    start = next(i for i, c in enumerate(calls) if c.startswith("docker run"))
    assert verify < start
    expected = (
        "cosign verify --certificate-identity https://github.com/emma-community/emma-anthropic-import-agent/.github/"
        "workflows/release.yml@refs/tags/v1.0.0 --certificate-oidc-issuer https://token.actions.githubusercontent.com "
        f"{IMAGE}"
    )
    assert calls[verify] == expected


@pytest.mark.integration
def test_req_2162_13_failed_verification_does_not_start_the_agent(user_data: str) -> None:
    result, calls, _ = _user_data_run(user_data, 1)
    assert result.exit_code != 0
    assert not [c for c in calls if c.startswith("docker run")]
    assert f"emma-agent: signature check failed for {IMAGE}; the agent is not started" in result.stderr


@pytest.mark.integration
def test_req_2162_12_user_data_bucket_key_file(user_data: str) -> None:
    result, calls, env_file = _user_data_run(user_data, 0)
    assert env_file == "600 root"
    run = next(c for c in calls if c.startswith("docker run"))
    assert "--env-file /etc/emma-agent/bucket.env" in run
    assert "--env-file /etc/emma-agent/agent.env" in run
    assert run.endswith(f"emma-anthropic-import-agent:1.0.0@{DIGEST} serve")
    assert "AKIAAGENT" not in run
    assert AGENT_SECRET not in run
    assert AGENT_SECRET not in user_data


def test_req_2162_12_no_run_time_override() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "AGENT_RUN_TIME" not in text
    assert not re.search(r"[:@/]latest\b", text)
    assert ': "${AGENT_IMAGE_DIGEST:?set AGENT_IMAGE_DIGEST' in text
    assert "${IMAGE_REPOSITORY}:${AGENT_VERSION}@${AGENT_IMAGE_DIGEST}" in text


@pytest.mark.integration
def test_req_2162_12_missing_digest_fails(docker_daemon: None) -> None:
    environment = {key: value for key, value in BASE_ENV.items() if key != "AGENT_IMAGE_DIGEST"}
    run = _run_script(f"{ADMIN_KEY}\n", environment)
    assert run.result.exit_code != 0
    assert "AGENT_IMAGE_DIGEST" in run.result.stderr
    assert run.calls == []


def test_req_2162_13_cosign_install_pinned() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'COSIGN_VERSION="v2.5.3"' in text
    assert "releases/download/${COSIGN_VERSION}/cosign-linux-" in text
    assert 'echo "\\${cosign_sha256}  /usr/local/bin/cosign" | sha256sum -c -' in text
    assert re.search(r"COSIGN_SHA256_AMD64=\"[0-9a-f]{64}\"", text)
    assert re.search(r"COSIGN_SHA256_ARM64=\"[0-9a-f]{64}\"", text)
    assert "releases/latest" not in text


def test_req_2162_09_install_template_uses_pinned_image() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'IMAGE_REPOSITORY="ghcr.io/emma-community/emma-anthropic-import-agent"' in text
    assert "--restart unless-stopped" in text
    assert "docker pull" not in text
