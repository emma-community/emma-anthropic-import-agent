"""DATA-2232: the Google Workspace AWS template, run against a fake `aws` CLI in a pinned bash container."""

import re
from typing import Any

import pytest

from tests.docker_tools import BASH_IMAGE, REPO, SHELLCHECK_IMAGE, ToolResult, run_tool
from tests.test_aws_template import ScriptRun, _fake_modes, _fakes, _parse_log

pytestmark = pytest.mark.integration

SCRIPT = REPO / "deploy" / "aws" / "google-workspace.sh"
BASE_ENV = {"BUCKET_NAME": "emma-gw-bucket", "BUCKET_PREFIX": "/emma/gw/"}
BUCKET = "arn:aws:s3:::emma-gw-bucket"


def _run(environment: dict[str, str]) -> ScriptRun:
    driver = """
export PATH=/fakebin:$PATH FAKE_AWS_LOG=/work/calls.log
: > /work/calls.log
bash /work/google-workspace.sh > /work/stdout.txt 2> /work/stderr.txt < /dev/null
echo "exit=$?"
"""
    result = run_tool(
        BASH_IMAGE,
        [
            "bash",
            "-c",
            'bash /work/driver.sh; for f in stdout stderr calls; do echo "==$f"; cat /work/$f.*; echo; done',
        ],
        files={**_fakes(), "/work/google-workspace.sh": SCRIPT, "/work/driver.sh": driver.encode()},
        modes=_fake_modes(),
        environment={"AWS_REGION": "eu-central-1", **environment},
    )
    sections = dict(re.findall(r"^==(\w+)\n(.*?)(?=^==\w+\n|\Z)", result.stdout, re.DOTALL | re.MULTILINE))
    exit_code = int(re.search(r"exit=(\d+)", result.stdout.split("==stdout")[0]).group(1))  # type: ignore[union-attr]
    return ScriptRun(
        ToolResult(exit_code, sections.get("stdout", ""), sections.get("stderr", "")),
        _parse_log(sections.get("calls", "")),
        [],
        "",
    )


@pytest.fixture(scope="module")
def full_run(docker_daemon: None) -> ScriptRun:
    return _run({**BASE_ENV, "BILLING_ACCOUNT_ID": "1234-5678-9012-3456", "FAKE_CLI_OUTPUT": "1"})


def _policy(run: ScriptRun, user_suffix: str) -> dict[str, Any]:
    return run.policy("iam put-user-policy", "--user-name", user_suffix)


def test_shellcheck(docker_daemon: None) -> None:
    result = run_tool(SHELLCHECK_IMAGE, ["--shell=bash", "/work/gw.sh"], files={"/work/gw.sh": SCRIPT})
    assert result.exit_code == 0, result.stdout + result.stderr


def test_full_run_creates_the_bucket_then_the_two_keys(full_run: ScriptRun) -> None:
    assert full_run.result.exit_code == 0, full_run.result.stderr
    assert [call.command for call in full_run.calls] == [
        "sts get-caller-identity",
        "s3api head-bucket",
        "iam get-user",
        "iam get-user",
        "s3api create-bucket",
        "s3api put-public-access-block",
        "iam create-user",
        "iam put-user-policy",
        "iam create-user",
        "iam put-user-policy",
        "iam create-access-key",
        "iam create-access-key",
    ]
    create = full_run.find("s3api create-bucket")[0]
    assert create.option("--create-bucket-configuration") == "LocationConstraint=eu-central-1"
    block = full_run.find("s3api put-public-access-block")[0].option("--public-access-block-configuration")
    assert block == "BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true"
    assert [call.option("--user-name") for call in full_run.find("iam create-user")] == [
        "emma-google-workspace-emma-read",
        "emma-google-workspace-extension-write",
    ]


def test_read_key_lists_and_reads_invoices_and_reads_the_status_file(full_run: ScriptRun) -> None:
    """FR-2.5: list and read `invoices/`, list `status/`, read `status/extension.json`; no write, no delete."""
    assert _policy(full_run, "-emma-read") == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": BUCKET,
                "Condition": {"StringLike": {"s3:prefix": ["emma/gw/invoices/*", "emma/gw/status/*"]}},
            },
            {
                "Effect": "Allow",
                "Action": "s3:GetObject",
                "Resource": [f"{BUCKET}/emma/gw/invoices/*", f"{BUCKET}/emma/gw/status/extension.json"],
            },
        ],
    }


def test_write_key_lists_and_writes_invoices_and_writes_the_status_file(full_run: ScriptRun) -> None:
    """FR-6.1: list and write `invoices/`, write `status/extension.json`; no read, no delete."""
    assert _policy(full_run, "-extension-write") == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": BUCKET,
                "Condition": {"StringLike": {"s3:prefix": ["emma/gw/invoices/*"]}},
            },
            {
                "Effect": "Allow",
                "Action": "s3:PutObject",
                "Resource": [f"{BUCKET}/emma/gw/invoices/*", f"{BUCKET}/emma/gw/status/extension.json"],
            },
        ],
    }


def test_output_has_the_connect_form_and_the_extension_values(full_run: ScriptRun) -> None:
    """FR-6.2: the values for the connect form (FR-2.2, read key) and the extension connection (write key)."""
    emma, extension = full_run.result.stdout.strip().split("\n\n")
    location = [
        "Billing account ID: 1234-5678-9012-3456",
        "Endpoint URL: https://s3.eu-central-1.amazonaws.com",
        "Region: eu-central-1",
        "Virtual-hosted-style addressing: off",
        "Bucket name: emma-gw-bucket",
        "Path prefix: emma/gw",
    ]
    assert emma.splitlines() == [
        "emma connect form, Google Workspace:",
        *location,
        "Access Key ID: AKIAEMMA",
        "Secret Access Key: emma-secret-test-789",
    ]
    assert extension.splitlines() == [
        "Browser extension connection, Google Workspace:",
        *location,
        "Access Key ID: AKIAWRITE",
        "Secret Access Key: write-secret-test-012",
    ]


def test_secrets_are_never_on_a_command_line(full_run: ScriptRun) -> None:
    for call in full_run.calls:
        assert not any("secret-test" in arg for arg in call.args), call.args


def test_without_a_billing_account_the_output_says_where_to_find_it(docker_daemon: None) -> None:
    run = _run(BASE_ENV)
    assert run.result.exit_code == 0, run.result.stderr
    assert "Billing account ID: the Payment account ID from the Google Admin console" in run.result.stdout


def test_us_east_1_bucket_has_no_location_constraint(docker_daemon: None) -> None:
    run = _run({**BASE_ENV, "AWS_REGION": "us-east-1"})
    assert run.result.exit_code == 0, run.result.stderr
    assert "--create-bucket-configuration" not in run.find("s3api create-bucket")[0].args
    assert "Endpoint URL: https://s3.us-east-1.amazonaws.com" in run.result.stdout


@pytest.mark.parametrize("region", ["eu-central-1", "us-east-1"])
def test_existing_bucket_skips_only_the_bucket_commands(docker_daemon: None, region: str) -> None:
    """FR-6.2: the bucket command may be skipped; the keys are still created for the existing bucket."""
    run = _run({**BASE_ENV, "AWS_REGION": region, "SKIP_BUCKET_CREATION": "true", "FAKE_BUCKET_REGION": region})
    assert run.result.exit_code == 0, run.result.stderr
    assert [call.command for call in run.calls] == [
        "sts get-caller-identity",
        "s3api head-bucket",
        "iam get-user",
        "iam get-user",
        "iam create-user",
        "iam put-user-policy",
        "iam create-user",
        "iam put-user-policy",
        "iam create-access-key",
        "iam create-access-key",
    ]


def test_existing_bucket_in_another_region_stops_before_anything_is_created(docker_daemon: None) -> None:
    run = _run({**BASE_ENV, "SKIP_BUCKET_CREATION": "true", "FAKE_BUCKET_REGION": "us-west-2"})
    assert run.result.exit_code == 1
    assert [call.command for call in run.calls] == ["sts get-caller-identity", "s3api head-bucket"]
    assert "set AWS_REGION=us-west-2" in run.result.stderr


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"FAKE_BUCKET_REGION": "eu-central-1"}, "already exists: to create the keys for it"),
        (
            {"SKIP_BUCKET_CREATION": "true", "FAKE_BUCKET_REGION": "us-east-1", "FAKE_BUCKET_OWNER": "999999999999"},
            "belongs to another AWS account or cannot be checked",
        ),
        ({"SKIP_BUCKET_CREATION": "true"}, "does not exist: unset SKIP_BUCKET_CREATION"),
    ],
)
def test_bucket_check_stops_before_anything_is_created(
    docker_daemon: None, override: dict[str, str], message: str
) -> None:
    """In us-east-1 CreateBucket answers 200 for a bucket the account owns, so an existing bucket is refused first."""
    run = _run({**BASE_ENV, "AWS_REGION": "us-east-1", **override})
    assert run.result.exit_code == 1
    assert [call.command for call in run.calls] == ["sts get-caller-identity", "s3api head-bucket"]
    assert message in run.result.stderr


def test_bucket_commands_expect_the_callers_account(full_run: ScriptRun) -> None:
    for command in ("s3api head-bucket", "s3api put-public-access-block"):
        assert full_run.find(command)[0].option("--expected-bucket-owner") == "123456789012", command


@pytest.mark.parametrize(
    ("region", "extra"),
    [
        ("eu-west-1", {"FAKE_BUCKET_REGION": "None", "FAKE_BUCKET_LOCATION": "EU"}),
        ("us-east-1", {"FAKE_BUCKET_REGION": "None", "FAKE_BUCKET_LOCATION": "None"}),
        ("eu-central-1", {"FAKE_BUCKET_REGION": "eu-central-1", "FAKE_CR": "\r"}),
        ("eu-central-1", {"FAKE_BUCKET_REGION": "eu-central-1", "FAKE_STDERR_WARNING": "warning: deprecated"}),
    ],
)
def test_existing_bucket_region_survives_old_cli_crlf_and_warnings(
    docker_daemon: None, region: str, extra: dict[str, str]
) -> None:
    """CLI v2 before BucketRegion prints None, aws.exe under Git Bash adds a CR, and stderr stays out of the value."""
    run = _run({**BASE_ENV, "AWS_REGION": region, "SKIP_BUCKET_CREATION": "true", **extra})
    assert run.result.exit_code == 0, run.result.stderr
    assert len(run.find("iam create-access-key")) == 2
    assert bool(run.find("s3api get-bucket-location")) == (extra["FAKE_BUCKET_REGION"] == "None")


def test_existing_iam_user_stops_before_anything_is_created(docker_daemon: None) -> None:
    """A second data source with the default NAME_PREFIX must not reach the bucket or the first source's users."""
    run = _run({**BASE_ENV, "FAKE_EXISTING_USERS": "emma-google-workspace-extension-write"})
    assert run.result.exit_code == 1
    assert [call.command for call in run.calls] == [
        "sts get-caller-identity",
        "s3api head-bucket",
        "iam get-user",
        "iam get-user",
    ]
    assert "IAM user emma-google-workspace-extension-write already exists" in run.result.stderr
    assert "set a NAME_PREFIX of its own" in run.result.stderr


def test_prefix_is_literal_in_the_policies(docker_daemon: None) -> None:
    run = _run({**BASE_ENV, "BUCKET_PREFIX": "a*b?c$d"})
    assert run.result.exit_code == 0, run.result.stderr
    statement = _policy(run, "-emma-read")["Statement"]
    assert statement[0]["Condition"]["StringLike"]["s3:prefix"][0] == "a${*}b${?}c${$}d/invoices/*"
    assert "Path prefix: a*b?c$d" in run.result.stdout


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"BUCKET_PREFIX": "/"}, "BUCKET_PREFIX must not be empty"),
        ({"BUCKET_PREFIX": "a\nb"}, "BUCKET_PREFIX must be one line"),
        ({"BILLING_ACCOUNT_ID": "1234567890123456"}, "BILLING_ACCOUNT_ID must be in the format XXXX-XXXX-XXXX-XXXX"),
        ({"BUCKET_NAME": "Bad_Bucket"}, "BUCKET_NAME must be an S3 bucket name"),
        ({"AWS_REGION": "europe"}, "AWS_REGION must be an AWS region"),
        ({"SKIP_BUCKET_CREATION": "yes"}, "SKIP_BUCKET_CREATION must be true or false"),
        ({"NAME_PREFIX": "x" * 49}, "NAME_PREFIX must be 1-48 characters"),
        ({"AWS_REGION": "us-gov-west-1"}, "is in the China, GovCloud or ISO partition"),
        ({"AWS_REGION": "cn-north-1"}, "is in the China, GovCloud or ISO partition"),
        ({"BUCKET_PREFIX": "счета"}, "BUCKET_PREFIX must contain only printable ASCII characters"),
        ({"BUCKET_PREFIX": "p" * 450}, "an IAM policy would have"),
        ({"BUCKET_PREFIX": "emma/gw "}, "BUCKET_PREFIX must not start or end with a space"),
        ({"BUCKET_PREFIX": " emma/gw"}, "BUCKET_PREFIX must not start or end with a space"),
        ({"BUCKET_PREFIX": "emma/gw /"}, "BUCKET_PREFIX must not start or end with a space"),
    ],
)
def test_invalid_setting_exits_before_any_call(docker_daemon: None, override: dict[str, str], message: str) -> None:
    run = _run({**BASE_ENV, **override})
    assert run.result.exit_code == 1
    assert run.calls == []
    assert message in run.result.stderr


@pytest.mark.parametrize("missing", ["BUCKET_NAME", "BUCKET_PREFIX"])
def test_required_setting_missing_exits_before_any_call(docker_daemon: None, missing: str) -> None:
    run = _run({key: value for key, value in BASE_ENV.items() if key != missing})
    assert run.result.exit_code != 0
    assert run.calls == []
    assert f"set {missing}" in run.result.stderr


def test_a_failed_call_stops_the_script(docker_daemon: None) -> None:
    run = _run({**BASE_ENV, "FAKE_FAIL_CALL": "iam put-user-policy"})
    assert run.result.exit_code != 0
    assert [call.command for call in run.calls][-1] == "iam put-user-policy"
    assert run.find("iam create-access-key") == []
    assert "Secret Access Key" not in run.result.stdout


def test_missing_region_exits_before_any_call(docker_daemon: None) -> None:
    run = _run({**BASE_ENV, "AWS_REGION": ""})
    assert run.result.exit_code != 0
    assert run.calls == []
    assert "set AWS_REGION" in run.result.stderr


def test_quote_and_backslash_in_the_prefix_keep_the_policies_valid_json(docker_daemon: None) -> None:
    run = _run({**BASE_ENV, "BUCKET_PREFIX": 'a"b\\c'})
    assert run.result.exit_code == 0, run.result.stderr
    for suffix in ("-emma-read", "-extension-write"):
        statements = _policy(run, suffix)["Statement"]
        assert statements[0]["Condition"]["StringLike"]["s3:prefix"][0] == 'a"b\\c/invoices/*'
        assert statements[1]["Resource"][0] == f'{BUCKET}/a"b\\c/invoices/*'
