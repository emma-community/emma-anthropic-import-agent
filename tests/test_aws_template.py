"""REQ-2162-09, -12, -13: the AWS template, run against a fake `aws` CLI in a pinned bash container."""

import base64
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
    injected: str = ""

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
echo "injected=$(ls /tmp/injected* 2>/dev/null | tr '\\n' ' ')"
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
    injected = re.search(r"injected=(.*)", header)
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
        injected.group(1).strip() if injected else "missing",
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


def _pinned_cosign_checksums() -> dict[str, str]:
    """The cosign checksums pinned in the script, by architecture: what the genuine downloads hash to."""
    text = SCRIPT.read_text(encoding="utf-8")
    return dict(re.findall(r'^COSIGN_SHA256_(AMD64|ARM64)="([0-9a-f]{64})"$', text, re.MULTILINE))


def _user_data_run(
    user_data: str, cosign_exit: int, downloaded_sha256: dict[str, str] | None = None, machine: str = "x86_64"
) -> tuple[ToolResult, list[str], str]:
    driver = """
export PATH=/fakebin:$PATH FAKE_LOG=/work/calls.log
mkdir -p /usr/local/bin && cp /fakebin/cosign /usr/local/bin/cosign
: > /work/calls.log
bash /work/user-data.sh > /work/stdout.txt 2> /work/stderr.txt
echo "exit=$?"
echo "env=$(stat -c '%a %U' /etc/emma-agent/bucket.env 2>/dev/null)"
echo "agentenv=$(base64 /etc/emma-agent/agent.env 2>/dev/null | tr -d '\n')"
echo "agentenvmode=$(stat -c '%a %U' /etc/emma-agent/agent.env 2>/dev/null)"
echo "injected=$(ls /tmp/injected* 2>/dev/null)"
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
        environment={
            "FAKE_COSIGN_EXIT": str(cosign_exit),
            "FAKE_UNAME_M": machine,
            **{
                f"FAKE_SHA256_{arch}": checksum
                for arch, checksum in (downloaded_sha256 or _pinned_cosign_checksums()).items()
            },
        },
    )
    head, _, stderr = result.stdout.partition("==stderr\n")
    exit_code = int(re.search(r"exit=(\d+)", head).group(1))  # type: ignore[union-attr]
    env = re.search(r"env=(.*)", head)
    calls = [
        line for line in head.splitlines() if line.startswith(("cosign ", "docker ", "aws ", "sha256sum ", "curl "))
    ]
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
        "workflows/release.yml@refs/tags/v1.1.0 --certificate-oidc-issuer https://token.actions.githubusercontent.com "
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
    assert run.endswith(f"emma-anthropic-import-agent:1.1.0@{DIGEST} serve")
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


@pytest.mark.integration
def test_req_2162_25_wrong_cosign_checksum_stops_the_install(user_data: str) -> None:
    assert sorted(_pinned_cosign_checksums()) == ["AMD64", "ARM64"]
    result, calls, _ = _user_data_run(user_data, 0, downloaded_sha256={"AMD64": "0" * 64, "ARM64": "0" * 64})
    assert result.exit_code != 0
    assert [c for c in calls if c.startswith("sha256sum ")] == ["sha256sum -c -"]
    assert not [c for c in calls if c.startswith(("cosign ", "docker run"))]
    assert "computed checksum did NOT match" in result.stderr
    passed, passed_calls, _ = _user_data_run(user_data, 0)
    assert passed.exit_code == 0, passed.stderr
    assert [c for c in passed_calls if c.startswith("docker run")]


@pytest.mark.integration
def test_req_2162_24_vm_container_hardened(user_data: str) -> None:
    _, calls, _ = _user_data_run(user_data, 0)
    [run] = [c for c in calls if c.startswith("docker run")]
    options = run.split()
    assert "--read-only" in options
    assert options[options.index("--cap-drop") + 1] == "ALL"
    assert options[options.index("--security-opt") + 1] == "no-new-privileges"
    assert options[options.index("--tmpfs") + 1] == "/tmp:rw,noexec,nosuid,size=512m"
    assert options.count("--tmpfs") == 1
    for forbidden in ("--privileged", "--cap-add", "-v", "--volume", "--mount", "--user"):
        assert forbidden not in options, forbidden
    assert run.endswith(f"emma-anthropic-import-agent:1.1.0@{DIGEST} serve")


@pytest.mark.integration
def test_req_2162_23_ssm_off_by_default(full_run: ScriptRun) -> None:
    assert full_run.find("iam attach-role-policy") == []
    statements = json.loads(full_run.find("iam put-role-policy")[0].option("--policy-document"))["Statement"]
    assert len(statements) == 1


@pytest.mark.integration
def test_req_2162_23_enable_ssm_attaches_core_policy(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "ENABLE_SSM": "true"})
    assert run.result.exit_code == 0, run.result.stderr
    [attach] = run.find("iam attach-role-policy")
    assert attach.option("--role-name") == "emma-anthropic-agent-vm"
    assert attach.option("--policy-arn") == "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
    assert run.index("iam create-role") < run.index("iam attach-role-policy") < run.index("ec2 run-instances")
    policy = json.loads(run.find("iam put-role-policy")[0].option("--policy-document"))
    assert policy["Statement"] == [
        {
            "Effect": "Allow",
            "Action": "secretsmanager:GetSecretValue",
            "Resource": [
                "arn:aws:secretsmanager:eu-central-1:123456789012:secret:emma-anthropic-agent/admin-api-key-AbCdEf",
                "arn:aws:secretsmanager:eu-central-1:123456789012:secret:emma-anthropic-agent/agent-bucket-key-AbCdEf",
            ],
        }
    ]


@pytest.mark.integration
def test_req_2162_25_default_vm_network_and_x86_64_image(full_run: ScriptRun) -> None:
    [types] = full_run.find("ec2 describe-instance-types")
    assert types.option("--instance-types") == "t3.micro"
    assert full_run.index("ec2 describe-instance-types") < full_run.index("s3api create-bucket")
    [parameter] = full_run.find("ssm get-parameter")
    assert parameter.option("--name") == "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
    assert full_run.find("ec2 describe-subnets") == []
    assert full_run.index("ec2 describe-vpcs") < full_run.index("s3api create-bucket")
    assert full_run.find("ec2 create-security-group")[0].option("--vpc-id") == "vpc-123"
    assert "--subnet-id" not in full_run.find("ec2 run-instances")[0].args


@pytest.mark.integration
@pytest.mark.parametrize(
    ("instance_type", "architecture"), [("t4g.small", "arm64"), ("t2.micro", "x86_64"), ("m7g.large", "arm64")]
)
def test_req_2162_25_image_matches_instance_architecture(
    docker_daemon: None, instance_type: str, architecture: str
) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "INSTANCE_TYPE": instance_type})
    assert run.result.exit_code == 0, run.result.stderr
    parameter = run.find("ssm get-parameter")[0].option("--name")
    assert parameter == f"/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-{architecture}"
    assert run.find("ec2 run-instances")[0].option("--instance-type") == instance_type


@pytest.mark.integration
def test_req_2162_25_subnet_override(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "SUBNET_ID": "subnet-789"})
    assert run.result.exit_code == 0, run.result.stderr
    assert run.find("ec2 describe-subnets")[0].option("--subnet-ids") == "subnet-789"
    assert run.index("ec2 describe-subnets") < run.index("s3api create-bucket")
    assert run.find("ec2 describe-vpcs") == []
    assert run.find("ec2 create-security-group")[0].option("--vpc-id") == "vpc-456"
    assert run.find("ec2 run-instances")[0].option("--subnet-id") == "subnet-789"
    same_vpc = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "SUBNET_ID": "subnet-789", "VPC_ID": "vpc-456"})
    assert same_vpc.result.exit_code == 0, same_vpc.result.stderr
    assert same_vpc.find("ec2 create-security-group")[0].option("--vpc-id") == "vpc-456"


def _created_nothing(run: ScriptRun) -> None:
    assert [call.command for call in run.calls if call.args[1].startswith(("describe-", "get-"))] == [
        call.command for call in run.calls
    ]


@pytest.mark.integration
def test_req_2162_25_region_without_default_vpc_fails_before_anything_is_created(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "FAKE_DEFAULT_VPC": "None"})
    assert run.result.exit_code != 0
    assert "eu-central-1 has no default VPC: set SUBNET_ID" in run.result.stderr
    assert [call.command for call in run.calls] == ["ec2 describe-instance-types", "ec2 describe-vpcs"]
    _created_nothing(run)


@pytest.mark.integration
def test_req_2162_25_subnet_outside_vpc_fails_before_anything_is_created(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "SUBNET_ID": "subnet-789", "VPC_ID": "vpc-999"})
    assert run.result.exit_code != 0
    assert "SUBNET_ID subnet-789 is in vpc-456, not in VPC_ID vpc-999" in run.result.stderr
    assert [call.command for call in run.calls] == ["ec2 describe-instance-types", "ec2 describe-subnets"]
    _created_nothing(run)


@pytest.mark.integration
@pytest.mark.parametrize("value", ["yes", "TRUE", "1", ""])
def test_req_2162_23_enable_ssm_only_true_or_false(docker_daemon: None, value: str) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "ENABLE_SSM": value})
    if value == "":
        assert run.result.exit_code == 0, run.result.stderr
        assert run.find("iam attach-role-policy") == []
        return
    assert run.result.exit_code != 0
    assert f"ENABLE_SSM must be true or false, not '{value}'" in run.result.stderr
    assert run.calls == []


@pytest.mark.integration
@pytest.mark.parametrize(("machine", "arch"), [("x86_64", "amd64"), ("aarch64", "arm64")])
def test_req_2162_25_cosign_checksum_of_the_downloaded_architecture(user_data: str, machine: str, arch: str) -> None:
    pinned = _pinned_cosign_checksums()
    result, calls, _ = _user_data_run(user_data, 0, machine=machine)
    assert result.exit_code == 0, result.stderr
    [download] = [c for c in calls if c.startswith("curl ")]
    assert download.endswith(f"/cosign-linux-{arch}")
    assert [c for c in calls if c.startswith("docker run")]
    swapped = {"AMD64": pinned["ARM64"], "ARM64": pinned["AMD64"]}
    failed, failed_calls, _ = _user_data_run(user_data, 0, downloaded_sha256=swapped, machine=machine)
    assert failed.exit_code != 0
    assert not [c for c in failed_calls if c.startswith(("cosign ", "docker run"))]


def _agent_env(result: ToolResult) -> bytes:
    found = re.search(r"^agentenv=(.*)$", result.stdout, re.MULTILINE)
    assert found, result.stdout
    return base64.b64decode(found.group(1))


def _expected_agent_env(
    prefix: str, endpoint: str = "https://s3.eu-central-1.amazonaws.com", bucket: str = "emma-agent-bucket"
) -> bytes:
    lines = [
        "AGENT_KEY_SOURCE=aws-secrets-manager",
        "AGENT_KEY_AWS_SECRET_ID=emma-anthropic-agent/admin-api-key",
        "AGENT_KEY_AWS_REGION=eu-central-1",
        f"AGENT_BUCKET_ENDPOINT_URL={endpoint}",
        "AGENT_BUCKET_REGION=eu-central-1",
        f"AGENT_BUCKET_NAME={bucket}",
        f"AGENT_BUCKET_PREFIX={prefix}",
        "AGENT_BACKFILL_START_DATE=2026-01-01",
    ]
    return "".join(f"{line}\n" for line in lines).encode()


@pytest.mark.integration
def test_req_2162_25_agent_env_written_from_encoded_content(user_data: str) -> None:
    result, _, _ = _user_data_run(user_data, 0)
    assert _agent_env(result) == _expected_agent_env("emma/prod")
    assert "agentenvmode=600 root" in result.stdout
    assert "AGENT_BUCKET_PREFIX" not in user_data
    assert "<<'ENVFILE'" not in user_data


def _docker_env_file(content: bytes) -> dict[str, str]:
    """Variables as `docker run --env-file` reads them: one per line, split at the first `=`."""
    variables: dict[str, str] = {}
    for line in content.decode().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, _, value = line.lstrip().partition("=")
            assert name not in variables, name
            variables[name] = value
    return variables


@pytest.mark.integration
def test_req_2162_25_free_text_reaches_agent_env_byte_for_byte(docker_daemon: None) -> None:
    prefix = "team a $(touch /tmp/injected-prefix) `touch /tmp/injected-tick` 'q' \"d\" x\\y #note AGENT_KEY_SOURCE=env"
    endpoint = "https://s3.example.com/$(touch /tmp/injected-endpoint)?a=b&AGENT_BUCKET_NAME=other #x"
    run = _run_script(
        f"{ADMIN_KEY}\nAKIAHANDMADE\nhandmade-secret\n",
        {
            **BASE_ENV,
            "SKIP_BUCKET_SETUP": "true",
            "AGENT_BUCKET_PREFIX": f"/{prefix}/",
            "BUCKET_ENDPOINT_URL": endpoint,
        },
    )
    assert run.result.exit_code == 0, run.result.stderr
    assert run.temp_files_left == ""
    assert run.injected == ""
    result, calls, _ = _user_data_run(run.find("ec2 run-instances")[0].option("--user-data"), 0)
    assert result.exit_code == 0, result.stderr
    content = _agent_env(result)
    assert content == _expected_agent_env(prefix, endpoint)
    assert re.search(r"^injected=$", result.stdout, re.MULTILINE), result.stdout
    assert [c for c in calls if c.startswith("docker run")]
    variables = _docker_env_file(content)
    assert variables["AGENT_KEY_SOURCE"] == "aws-secrets-manager"
    assert variables["AGENT_BUCKET_NAME"] == "emma-agent-bucket"
    assert variables["AGENT_BUCKET_PREFIX"] == prefix
    assert variables["AGENT_BUCKET_ENDPOINT_URL"] == endpoint
    assert len(variables) == 8


@pytest.mark.integration
@pytest.mark.parametrize("name", ["AGENT_BUCKET_PREFIX", "BUCKET_ENDPOINT_URL"])
@pytest.mark.parametrize("line_break", ["\n", "\r", "\r\n"])
def test_req_2162_25_line_break_in_free_text_exits_before_any_call(
    docker_daemon: None, name: str, line_break: str
) -> None:
    value = f"https://s3.example.com/a{line_break}AGENT_KEY_SOURCE=env"
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, name: value})
    assert run.result.exit_code != 0
    assert (
        f"{name} must be one line: it may not contain a line break (Docker --env-file holds one line per variable)"
        in run.result.stderr
    )
    assert run.calls == []


@pytest.mark.integration
@pytest.mark.parametrize(
    "bucket", ["Existing_Bucket", "ab", "xn--bucket", "bucket-s3alias", "a" * 70, "bucket..name", "my=bucket"]
)
def test_req_2162_25_existing_bucket_skips_aws_naming_rules(docker_daemon: None, bucket: str) -> None:
    run = _run_script(
        f"{ADMIN_KEY}\nAKIAHANDMADE\nhandmade-secret\n",
        {**BASE_ENV, "SKIP_BUCKET_SETUP": "true", "BUCKET_NAME": bucket},
    )
    assert run.result.exit_code == 0, run.result.stderr
    assert f"Bucket name: {bucket}\n" in run.result.stdout
    result, _, _ = _user_data_run(run.find("ec2 run-instances")[0].option("--user-data"), 0)
    assert _agent_env(result) == _expected_agent_env("", "https://s3.eu-central-1.amazonaws.com", bucket)


@pytest.mark.integration
@pytest.mark.parametrize("bucket", ["", "my bucket", "my\tbucket", "my\nbucket", "bucket\r"])
def test_req_2162_25_existing_bucket_name_needs_one_word(docker_daemon: None, bucket: str) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "SKIP_BUCKET_SETUP": "true", "BUCKET_NAME": bucket})
    assert run.result.exit_code != 0
    message = "set BUCKET_NAME" if bucket == "" else "BUCKET_NAME must be a bucket name without spaces or line breaks"
    assert message in run.result.stderr
    assert run.calls == []


@pytest.mark.integration
@pytest.mark.parametrize("bucket", ["Existing_Bucket", "xn--bucket", "bucket-s3alias", "a" * 70])
def test_req_2162_25_created_bucket_keeps_aws_naming_rules(docker_daemon: None, bucket: str) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "BUCKET_NAME": bucket})
    assert run.result.exit_code != 0
    assert "BUCKET_NAME" in run.result.stderr
    assert run.calls == []


@pytest.mark.integration
def test_req_2162_25_prefix_is_literal_in_policies(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "AGENT_BUCKET_PREFIX": 'a*b?c"d$e\\f'})
    assert run.result.exit_code == 0, run.result.stderr
    literal = 'a${*}b${?}c"d${$}e\\f/'
    bucket = "arn:aws:s3:::emma-agent-bucket"
    agent = run.policy("iam put-user-policy", "--user-name", "-agent")
    assert agent["Statement"][0]["Resource"] == bucket
    assert agent["Statement"][0]["Condition"] == {"StringLike": {"s3:prefix": [f"{literal}console/*"]}}
    assert agent["Statement"][1]["Resource"] == f"{bucket}/{literal}console/*"
    assert agent["Statement"][2]["Resource"] == f"{bucket}/{literal}status/agent.json"
    emma = run.policy("iam put-user-policy", "--user-name", "-emma-read")
    assert emma["Statement"][0]["Condition"] == {
        "StringLike": {"s3:prefix": [f"{literal}console/*", f"{literal}status/*"]}
    }
    assert emma["Statement"][1]["Resource"] == [
        f"{bucket}/{literal}console/raw/*",
        f"{bucket}/{literal}status/agent.json",
    ]
    assert 'Path prefix: a*b?c"d$e\\f\n' in run.result.stdout


@pytest.mark.integration
def test_req_2162_25_vpc_without_subnet_fails_before_any_call(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "VPC_ID": "vpc-456"})
    assert run.result.exit_code != 0
    assert "VPC_ID needs SUBNET_ID: set SUBNET_ID to a subnet of vpc-456 for the VM" in run.result.stderr
    assert run.calls == []


@pytest.mark.integration
@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("AWS_REGION", "eu central 1", "AWS_REGION must be an AWS region"),
        ("AWS_REGION", "eu-central-1;id", "AWS_REGION must be an AWS region"),
        ("AGENT_BACKFILL_START_DATE", "2026-13-01", "AGENT_BACKFILL_START_DATE must be a date YYYY-MM-DD"),
        ("AGENT_BACKFILL_START_DATE", "2026-01-01\n", "AGENT_BACKFILL_START_DATE must be a date YYYY-MM-DD"),
        ("BUCKET_NAME", "Emma_Bucket", "BUCKET_NAME must be an S3 bucket name"),
        ("BUCKET_NAME", "ab", "BUCKET_NAME must be an S3 bucket name"),
        ("BUCKET_NAME", "emma..bucket", "BUCKET_NAME must not contain '..' or look like an IP address"),
        ("BUCKET_NAME", "192.168.1.1", "BUCKET_NAME must not contain '..' or look like an IP address"),
        ("BUCKET_NAME", "xn--emma", "BUCKET_NAME uses a prefix or suffix that S3 reserves"),
        ("INSTANCE_TYPE", "t3.micro $(id)", "INSTANCE_TYPE must be an EC2 instance type"),
        ("NAME_PREFIX", "emma/agent", "NAME_PREFIX must be 1-54 characters"),
        ("NAME_PREFIX", "e" * 55, "NAME_PREFIX must be 1-54 characters"),
        ("AGENT_IMAGE_DIGEST", "sha256:" + "G" * 64, "AGENT_IMAGE_DIGEST must be sha256:<64 hex characters>"),
        ("BUCKET_ENDPOINT_URL", "http://s3.example.com", "BUCKET_ENDPOINT_URL must be an https:// URL"),
        ("SKIP_BUCKET_SETUP", "yes", "SKIP_BUCKET_SETUP must be true or false"),
        ("SUBNET_ID", "subnet-xyz", "SUBNET_ID must be a subnet id"),
        ("VPC_ID", "default", "VPC_ID must be a VPC id"),
    ],
)
def test_req_2162_25_invalid_structured_value_exits_before_any_call(
    docker_daemon: None, name: str, value: str, message: str
) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "SUBNET_ID": "subnet-789", name: value})
    assert run.result.exit_code != 0
    assert message in run.result.stderr
    assert run.calls == []


PROFILE_NOT_VISIBLE = (
    "aws: [ERROR]: An error occurred (InvalidParameterValue) when calling the RunInstances operation: "
    "Value (emma-anthropic-agent-vm) for parameter iamInstanceProfile.name is invalid. "
    "Invalid IAM Instance Profile name"
)


@pytest.mark.integration
def test_req_2162_12_run_instances_retried_until_the_profile_is_visible(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "FAKE_RUN_INSTANCES_ERRORS": f"{PROFILE_NOT_VISIBLE}\n" * 2})
    assert run.result.exit_code == 0, run.result.stderr
    assert len(run.find("ec2 run-instances")) == 3
    assert run.result.stderr.count("retrying in 5 s") == 2
    assert run.result.stdout.startswith("i-123\n")
    assert "Access Key ID: AKIAEMMA" in run.result.stdout


@pytest.mark.integration
def test_req_2162_12_run_instances_other_error_not_retried(docker_daemon: None) -> None:
    error = "aws: [ERROR]: An error occurred (UnauthorizedOperation) when calling the RunInstances operation: denied"
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "FAKE_RUN_INSTANCES_ERRORS": error})
    assert run.result.exit_code == 1
    assert len(run.find("ec2 run-instances")) == 1
    assert error in run.result.stderr
    assert "Access Key ID" not in run.result.stdout


@pytest.mark.integration
def test_req_2162_12_run_instances_gives_up_after_twelve_attempts(docker_daemon: None) -> None:
    run = _run_script(f"{ADMIN_KEY}\n", {**BASE_ENV, "FAKE_RUN_INSTANCES_ERRORS": f"{PROFILE_NOT_VISIBLE}\n" * 20})
    assert run.result.exit_code == 1
    assert len(run.find("ec2 run-instances")) == 12
    assert PROFILE_NOT_VISIBLE in run.result.stderr
