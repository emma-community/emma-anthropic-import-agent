"""REQ-2162-09, -11, -14, -16: commands and statements in the README."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text(encoding="utf-8")
CHART = REPO / "deploy" / "helm" / "emma-anthropic-import-agent"
IDENTITY = "--certificate-identity https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v1.2.0"
ISSUER = "--certificate-oidc-issuer https://token.actions.githubusercontent.com"


def _code_blocks(text: str) -> list[str]:
    return re.findall(r"```\n(.*?)```", text, re.DOTALL)


def _docker_run_commands() -> list[str]:
    commands = re.findall(r"docker run -[^`\n\\]*(?:\\\n[^`\n\\]*)*", README)
    assert commands
    return commands


def test_req_2162_11_docker_run_pinned() -> None:
    install_block = next(block for block in _code_blocks(README) if block.startswith("docker run -d"))
    assert "--env-file agent.env" in install_block
    assert "--restart unless-stopped" in install_block
    assert install_block.rstrip().endswith("serve")
    for command in _docker_run_commands():
        assert re.search(r"emma-anthropic-import-agent:1\.2\.0@sha256:<digest>", command), command
    assert ":latest" not in README
    first_run = README.index("docker run -")
    verify_commands = [m.start() for m in re.finditer(r"cosign verify", README)]
    assert verify_commands
    assert verify_commands[0] < first_run
    for block in _code_blocks(README):
        if block.startswith("cosign verify"):
            assert IDENTITY in block
            assert ISSUER in block


def test_req_2162_11_chart_signature_check_is_documented() -> None:
    blocks = [block for block in _code_blocks(README) if block.startswith("cosign verify")]
    assert any("ghcr.io/emma-community/charts/emma-anthropic-import-agent@sha256:" in block for block in blocks)
    assert any("ghcr.io/emma-community/emma-anthropic-import-agent@sha256:<digest>" in block for block in blocks)
    helm_section = README.split("### Helm chart")[1].split("### docker run")[0]
    assert "Verify the chart signature" in helm_section


def test_req_2162_14_refetch_each_way() -> None:
    section = README.split("\n## Re-fetch\n")[1].split("\n## ")[0]
    ways = re.findall(r"^\d\. (AWS VM|Helm|`docker run`):", section, re.MULTILINE)
    assert ways == ["AWS VM", "Helm", "`docker run`"]
    items = re.split(r"^\d\. ", section, flags=re.MULTILINE)[1:]
    assert len(items) == 3
    for item in items:
        assert "2026-01-01" in item
    assert "refetch --from 2026-01-01" in items[0]
    assert "refetch.enabled=true --set refetch.from=2026-01-01" in items[1]
    assert "refetch --from 2026-01-01" in items[2]
    assert "Start it again if it was interrupted." in section


def test_req_2162_09_no_autoupdate_text() -> None:
    assert "There is no automatic update." in README
    files = [README, (REPO / "deploy" / "aws" / "install.sh").read_text(encoding="utf-8")]
    files += [path.read_text(encoding="utf-8") for path in CHART.rglob("*") if path.is_file()]
    for text in files:
        lowered = text.lower()
        assert "watchtower" not in lowered
        assert "docker pull" not in lowered
        assert "pull always" not in lowered
        assert "imagepullpolicy: always" not in lowered
        assert not re.search(r"crontab|cron\.d|systemctl enable --now \S*update", lowered)
    assert "never pulls a newer image" in README


def _section(heading: str) -> str:
    return README.split(f"{heading}\n")[1].split("\n#")[0]


def test_req_2162_25_admin_key_secret_not_on_command_line() -> None:
    helm_section = README.split("### Helm chart")[1].split("### docker run")[0]
    [create] = [line for line in helm_section.splitlines() if "create secret generic anthropic-admin-key" in line]
    arguments, _, stdin = create.partition("<<<")
    assert "--from-file=key=/dev/stdin" in arguments
    assert "ADMIN_API_KEY" not in arguments
    assert stdin == '"$ADMIN_API_KEY"'
    assert 'read -r -s -p "Anthropic Admin API key: " ADMIN_API_KEY' in helm_section
    assert "--from-literal=key=" not in README


def test_req_2162_25_helm_installs_the_verified_chart_digest() -> None:
    install = next(block for block in _code_blocks(README) if "helm install" in block)
    reference = "oci://ghcr.io/emma-community/charts/emma-anthropic-import-agent@sha256:<chart digest>"
    assert reference in install
    refetch = README.split("\n## Re-fetch\n")[1].split("\n## ")[0]
    assert reference in refetch
    upgrade = README.split("\n## Upgrade\n")[1].split("\n## ")[0]
    assert f"helm upgrade --reset-then-reuse-values emma-anthropic-import-agent {reference}" in upgrade
    commands = re.findall(r"helm (?:install|upgrade) [^`]*", README)
    assert len(commands) == 3
    for command in commands:
        assert reference in command, command
        assert not re.search(r"emma-anthropic-import-agent:[^\s@]+@sha256", command), command


def test_req_2162_25_bucket_key_secret_not_on_command_line() -> None:
    helm_section = README.split("### Helm chart")[1].split("### docker run")[0]
    command = helm_section.replace("\\\n", " ")
    [create] = [line for line in command.splitlines() if "create secret generic agent-bucket-keys" in line]
    arguments, _, stdin = create.partition("<<<")
    assert "--from-file=secretAccessKey=/dev/stdin" in arguments
    assert "AGENT_KEY_SECRET" not in arguments
    assert stdin == '"$AGENT_KEY_SECRET"'
    assert 'read -r -s -p "Agent secret access key: " AGENT_KEY_SECRET' in helm_section
    assert "--from-literal=secretAccessKey" not in README
    for line in command.splitlines():
        if line.startswith(("kubectl", "helm")):
            assert "SECRET" not in line.partition("<<<")[0], line
            assert "ADMIN_API_KEY" not in line.partition("<<<")[0], line


def test_req_2162_25_install_time_egress_has_release_assets() -> None:
    install_time = _section("### Install-time traffic")
    assert "`github.com` and `release-assets.githubusercontent.com` to download `cosign`" in install_time
    assert "release-assets.githubusercontent.com" not in _section("### Running agent")


def test_req_2162_23_aws_vm_day_two() -> None:
    changing = _section("#### Changing the AWS VM")
    assert "Session Manager" in changing
    assert "Default Host Management Configuration" in changing
    assert "`ENABLE_SSM=true`" in changing
    assert "1. Upgrade:" in changing
    assert "`cosign verify`" in changing
    assert "Do not start the new image when the check fails." in changing
    assert "docker rm -f emma-anthropic-import-agent" in changing
    assert "add `AGENT_RUN_TIME=HH:MM` (UTC) to `/etc/emma-agent/agent.env`" in changing
    assert "--secret-id emma-anthropic-agent/admin-api-key --secret-string file://" in changing
    assert "--secret-id emma-anthropic-agent/agent-bucket-key \\\n    --query SecretString" in changing
    upgrade = README.split("\n## Upgrade\n")[1].split("\n## ")[0]
    assert "[Changing the AWS VM](#changing-the-aws-vm)" in upgrade
    assert "new VM" not in README
    assert "AWS template with the new" not in README
    assert "SSH" not in README
    aws = _section("### AWS template")
    for name in ("`ENABLE_SSM` (`true` or `false`, default `false`)", "`SUBNET_ID`"):
        assert name in aws
    assert "outbound internet access through a public IP or a NAT gateway" in aws
    assert "it must be in `VPC_ID` when both are set" in aws


def test_req_2162_23_ssm_rights_described() -> None:
    aws = _section("### AWS template")
    assert "and nothing else" not in aws
    assert "whose inline policy reads exactly those two secrets" in aws
    for text in (
        "`AmazonSSMManagedInstanceCore`",
        "`ssm:GetParameter*` on every parameter",
        "`ssmmessages:*` and `ec2messages:*`",
        "the agent container can use these rights through the instance metadata service",
        "Default Host Management Configuration",
        "is the narrower option",
    ):
        assert text in aws, text


def test_req_2162_24_vm_docker_run_commands_hardened() -> None:
    vm_commands = [command for command in _docker_run_commands() if "/etc/emma-agent/" in command]
    assert len(vm_commands) == 2
    for command in vm_commands:
        options = command.replace("\\\n", " ").split()
        assert "--read-only" in options
        assert options[options.index("--cap-drop") + 1] == "ALL"
        assert options[options.index("--security-opt") + 1] == "no-new-privileges"
        assert options[options.index("--tmpfs") + 1] == "/tmp:rw,noexec,nosuid,size=512m"
        assert options.count("--tmpfs") == 1
        for forbidden in ("--privileged", "--cap-add", "-v", "--volume", "--mount"):
            assert forbidden not in options


def test_req_2162_10_readme_azure_pod_label() -> None:
    helm_section = README.split("### Helm chart")[1].split("### docker run")[0]
    assert "--set-string 'podLabels.azure\\.workload\\.identity/use=true'" in helm_section
    assert 'azure.workload.identity/use: "true"' in helm_section
    assert "`podLabels` and `podAnnotations` are added to every pod of the chart." in helm_section
    assert "post-install" not in README
    assert "kubectl delete job" not in README
    assert (
        "A `helm upgrade` that changes the pods, such as a new version, `agent.runTime` or `podLabels`, "
        "creates a new first-run Job, which runs `run` once, and Helm removes the old one; an upgrade that changes "
        "nothing in the pods keeps the finished Job and does not run it again." in helm_section
    )


def test_req_2162_23_bucket_env_rotation_is_checked_before_replacing() -> None:
    changing = _section("#### Changing the AWS VM")
    block = next(block for block in _code_blocks(changing) if "agent-bucket-key" in block)
    assert block.splitlines()[0] == 'tmp="$(mktemp /etc/emma-agent/bucket.env.XXXXXX)"'
    assert '--query SecretString --output text >"$tmp"' in block
    assert ">/etc/emma-agent/bucket.env" not in block
    fetch = block.index('>"$tmp"')
    first_check = block.index("grep -q '^AGENT_BUCKET_ACCESS_KEY_ID=.' \"$tmp\"")
    second_check = block.index("grep -q '^AGENT_BUCKET_SECRET_ACCESS_KEY=.' \"$tmp\"")
    replace = block.index('mv "$tmp" /etc/emma-agent/bucket.env && echo "bucket.env replaced"')
    assert fetch < first_check < second_check < replace < block.index("else")
    assert 'rm -f "$tmp"' in block[block.index("else") :]
    assert "docker" not in block
    assert "recreate the container only after `bucket.env replaced` is printed" in changing


def test_req_2162_10_upgrade_reapplies_own_image_values() -> None:
    upgrade = README.split("\n## Upgrade\n")[1].split("\n## ")[0]
    for text in (
        "`--reset-then-reuse-values` starts from the new chart's values and applies your own values again, "
        "including an `image.tag` or `image.digest` you set yourself",
        "upgrade with `--reset-values` and pass all your other values again",
        "Run the command with `--dry-run` first and check that every `image:` line shows the new version and the "
        "image digest from the release notes",
    ):
        assert text in upgrade, text


def test_req_2162_14_runs_do_not_overlap() -> None:
    refetch = README.split("\n## Re-fetch\n")[1].split("\n## ")[0]
    assert "can overlap and write to the same bucket and prefix" in refetch
    jobs = "`kubectl get jobs -l app.kubernetes.io/instance=emma-anthropic-import-agent` shows no Job still running"
    assert jobs in refetch
    assert "`docker stop emma-anthropic-import-agent`" in refetch
    assert "`docker start emma-anthropic-import-agent`" in refetch
    assert refetch.index("can overlap") < refetch.index("1. AWS VM:")


def test_req_2162_25_readme_vpc_needs_subnet_and_input_checks() -> None:
    aws = _section("### AWS template")
    assert "`VPC_ID` (needs `SUBNET_ID`)" in aws
    assert "The path prefix may be any text and the endpoint URL any `https://` URL, each on one line" in aws
    assert "a line break is rejected, because Docker's `--env-file` holds one line per variable" in aws
    assert "with `SKIP_BUCKET_SETUP=true` only no spaces or line breaks" in aws
    assert "ttlSecondsAfterFinished" not in README


def test_data_2232_google_workspace_template_section() -> None:
    import tomllib

    version = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    section = README.split("\n## AWS template for Google Workspace\n")[1].split("\n## ")[0]
    assert f"git clone --branch v{version} https://github.com/emma-community/emma-anthropic-import-agent.git" in section
    assert "deploy/aws/google-workspace.sh" in section
    for name in (
        "AWS_REGION",
        "BUCKET_NAME",
        "BUCKET_PREFIX",
        "BILLING_ACCOUNT_ID",
        "NAME_PREFIX",
        "SKIP_BUCKET_CREATION",
    ):
        assert f"`{name}`" in section or f"{name}=" in section, name
    assert "needs a `NAME_PREFIX` of its own" in section
    for user, policy in (("emma-read", "google-workspace-read"), ("extension-write", "google-workspace-write")):
        commands = [line for line in section.splitlines() if f"--user-name <NAME_PREFIX>-{user}" in line]
        assert [line.split()[2] for line in commands] == [
            "list-access-keys",
            "delete-access-key",
            "delete-user-policy",
            "delete-user",
        ], user
        assert f"--policy-name {policy}" in commands[2]
