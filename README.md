# finops-anthropic-import-agent
emma agent: reads the Anthropic Admin API in the customer's environment and writes raw files to the customer's S3-compatible bucket

The agent takes no instructions from emma and never calls emma. Every day it reads six Anthropic Admin API endpoints with the customer's Admin API key and writes the raw responses and `status/agent.json` to the customer bucket, as described by the bucket contract v1.1.

## What the agent does

1. Requests (all `GET`, base URL `https://api.anthropic.com`, fixed in code; no setting adds a request or a write): `/v1/organizations/cost_report`, `/v1/organizations/usage_report/messages`, `/v1/organizations/users`, `/v1/organizations/api_keys`, `/v1/organizations/me`, `/v1/organizations/workspaces`. Usage is requested in parts, because `usage_report/messages` accepts at most five `group_by[]` dimensions: one request grouped by service tier, context window, speed and inference geo, then one request filtered to each combination it returned; when the parts do not add up to the first request, the period is fetched once more, and if they still do not, the run fails and writes nothing. Every page of every request is read. A request rejected with HTTP 429 or failed with HTTP 5xx or a network error is re-attempted up to 3 times, after the `Retry-After` value or 60 seconds.
2. Files: one file per period, `console/raw/<YYYY-MM>/<start>_<end>_<fetchedAt>.json`, written with one `PutObject` only when all six requests succeeded with all their pages. `status/agent.json` is written after every run. Plain JSON, UTF-8, UTC.
3. Periods: the first run backfills from the backfill start date to yesterday, one calendar month per file, oldest month first. A run finds finished months by listing `console/raw/` (file names only); there is no other checkpoint. An interrupted backfill resumes from the first missing month and continues as `BACKFILL` files up to yesterday, even inside the re-import window; it counts as finished once a file ends on the day before its own fetch date. After that, every run writes the 30 days ending yesterday as one `REIMPORT` file, and first backfills any month missing before that window. The last `BACKFILL` file of a run has `backfillComplete` true.
4. The agent reads and lists only `console/`, writes only `console/raw/` files and `status/agent.json`, and never deletes.

## Versions and signatures

Every release is a version tag `vX.Y.Z` with a changelog entry in [CHANGELOG.md](CHANGELOG.md). The release workflow publishes the image `ghcr.io/emma-community/emma-anthropic-import-agent` under the exact version tag and the Helm chart `oci://ghcr.io/emma-community/charts/emma-anthropic-import-agent` (chart version = agent version), signs both with cosign (keyless, GitHub Actions identity) and lists the image digest and the verification commands in the GitHub release notes. There is no `latest` tag and no floating `1` or `1.0` tag.

Install an exact version and digest, `1.1.0@sha256:<digest>`; take the digest from the release notes of that version. Verify the signature before the first install of a version:

```
cosign verify \
  --certificate-identity https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v1.1.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/emma-community/emma-anthropic-import-agent@sha256:<digest>
```

The Helm chart is signed the same way; verify it with the digest from the release notes:

```
cosign verify \
  --certificate-identity https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v1.1.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ghcr.io/emma-community/charts/emma-anthropic-import-agent@sha256:<chart digest>
```

The certificate identity names the version tag, so use the tag of the version you install.

## Install

The deployment ways, in this order:

### emma application

If you install the agent from the emma application catalog, see emma documentation.

### AWS template

[`deploy/aws/install.sh`](deploy/aws/install.sh) runs AWS CLI v2 commands (AWS CloudShell or any bash with AWS CLI v2 and permission to create these resources) that create, in your account and the region you choose:

1. An S3 bucket with all four public-access-block settings on.
2. Two IAM users with inline policies scoped to the path prefix: the agent access key (list, read and write `console/`, write `status/agent.json`, no delete) and emma's read-only access key (list and read `console/` and `status/`, no write, no delete).
3. Two secrets in AWS Secrets Manager: the Admin API key and the agent access key. The keys are read without echo and passed to the AWS CLI through files that are removed at exit; they never appear on a command line.
4. An IAM role for the VM whose inline policy reads exactly those two secrets (`secretsmanager:GetSecretValue`), no S3 rights. By default the role has nothing else. With `ENABLE_SSM=true` the role also gets the AWS managed policy `AmazonSSMManagedInstanceCore`, so that AWS Systems Manager can reach the VM; that policy also allows `ssm:GetParameter*` on every parameter of the account and region, and `ssmmessages:*` and `ec2messages:*`, and the agent container can use these rights through the instance metadata service. Default Host Management Configuration (see [Changing the AWS VM](#changing-the-aws-vm)) is the narrower option.
5. A VM (Amazon Linux 2023 for the instance type's architecture, x86_64 or arm64; `t3.micro` by default) with IMDSv2 required (hop limit 2, so the container reaches it) and no inbound rule. On first boot the VM installs `docker` and `cosign` (pinned version, SHA-256 checked), fetches the agent access key into a root-only file, runs `cosign verify` on the pinned digest and starts the agent with `serve` only when the signature verifies. The container has a read-only root filesystem, no capabilities and `no-new-privileges`. When the check fails the agent is not started and the reason is written to the VM console log.
6. The values for the connect form in emma, printed at the end: Endpoint URL, Region, Virtual-hosted-style addressing, Bucket name, Path prefix, Access Key ID and Secret Access Key (emma's read-only key; shown once).

```
git clone --branch v1.1.0 https://github.com/emma-community/emma-anthropic-import-agent.git
cd emma-anthropic-import-agent
AWS_REGION=eu-central-1 BUCKET_NAME=my-emma-agent-bucket AGENT_BACKFILL_START_DATE=2026-01-01 \
  AGENT_IMAGE_DIGEST=sha256:<digest> deploy/aws/install.sh
```

The script asks for the Admin API key. Optional variables: `AGENT_BUCKET_PREFIX`, `BUCKET_ENDPOINT_URL`, `NAME_PREFIX` (default `emma-anthropic-agent`), `INSTANCE_TYPE` (default `t3.micro`), `AMI_SSM_PARAMETER` (default: the Amazon Linux 2023 parameter for the instance type's architecture), `VPC_ID` (needs `SUBNET_ID`), `SUBNET_ID` (the VM's subnet; it must be in `VPC_ID` when both are set, and without `VPC_ID` the security group goes into the subnet's VPC; default: the default subnet of the default VPC, and the script stops before it creates anything when the region has no default VPC; the subnet needs outbound internet access through a public IP or a NAT gateway), `ENABLE_SSM` (`true` or `false`, default `false`). Before it creates anything, the script checks the format of the region, bucket name (S3 naming rules; with `SKIP_BUCKET_SETUP=true` only no spaces or line breaks, since other S3-compatible storage may name buckets differently), start date, instance type, `NAME_PREFIX` (letters, digits and `+=.@_-`), image digest and the VPC and subnet ids. The path prefix may be any text and the endpoint URL any `https://` URL, each on one line: a line break is rejected, because Docker's `--env-file` holds one line per variable. The VM runs the agent at start and then once a day at a per-installation minute between 00:00 and 05:59 UTC; the script does not set `AGENT_RUN_TIME`.

To use an existing bucket in any S3-compatible storage with keys you created by hand, set `SKIP_BUCKET_SETUP=true` and `BUCKET_NAME`, `BUCKET_ENDPOINT_URL`. The script then creates no bucket and no user, asks for the agent access key id and secret, still creates the secrets, role and VM, and prints a note instead of emma's read-only key: create that key yourself with the rights above.

The script is not re-runnable: if a step fails, delete the resources the earlier steps created (users, secrets, role, instance profile, security group) and run it again.

#### Changing the AWS VM

The VM has no inbound rule; connect with AWS Systems Manager Session Manager. That needs either Default Host Management Configuration turned on in Systems Manager for the account and region, or the VM role from `ENABLE_SSM=true`, and outbound HTTPS from the VM to the Systems Manager endpoints. Run the commands below as root (`sudo -i`). The settings are in `/etc/emma-agent/agent.env` and `/etc/emma-agent/bucket.env`; the agent reads them when its container is created, so recreate the container after a change:

```
docker rm -f emma-anthropic-import-agent
docker run -d --name emma-anthropic-import-agent --restart unless-stopped --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=512m --cap-drop ALL --security-opt no-new-privileges --env-file /etc/emma-agent/agent.env --env-file /etc/emma-agent/bucket.env \
  ghcr.io/emma-community/emma-anthropic-import-agent:1.1.0@sha256:<digest> serve
```

1. Upgrade: take the new version and its image digest from the release notes, run the `cosign verify` command of that version on the VM (see [Versions and signatures](#versions-and-signatures)), and recreate the container with the new version and digest in the image reference. Do not start the new image when the check fails.
2. Run time: add `AGENT_RUN_TIME=HH:MM` (UTC) to `/etc/emma-agent/agent.env` and recreate the container.
3. Admin API key: store the new key in the secret `<NAME_PREFIX>/admin-api-key` (AWS console, or `aws secretsmanager put-secret-value --secret-id emma-anthropic-agent/admin-api-key --secret-string file://<file with the key>`). The agent reads the secret at every run; nothing on the VM changes.
4. Agent access key: store `AGENT_BUCKET_ACCESS_KEY_ID=<id>` and `AGENT_BUCKET_SECRET_ACCESS_KEY=<secret>` (one per line) in the secret `<NAME_PREFIX>/agent-bucket-key` the same way. On the VM, fetch it into a root-only temporary file and replace `bucket.env` only when both entries are there; recreate the container only after `bucket.env replaced` is printed:

```
tmp="$(mktemp /etc/emma-agent/bucket.env.XXXXXX)"
if aws secretsmanager get-secret-value --region <region> --secret-id emma-anthropic-agent/agent-bucket-key \
    --query SecretString --output text >"$tmp" \
  && grep -q '^AGENT_BUCKET_ACCESS_KEY_ID=.' "$tmp" && grep -q '^AGENT_BUCKET_SECRET_ACCESS_KEY=.' "$tmp"; then
  mv "$tmp" /etc/emma-agent/bucket.env && echo "bucket.env replaced"
else
  rm -f "$tmp"
  echo "bucket.env not changed: check the secret" >&2
fi
```

### AWS Fargate template

[`deploy/aws-fargate/install.sh`](deploy/aws-fargate/install.sh) installs the agent without a VM: EventBridge Scheduler starts an ECS Fargate task once a day, the task runs `run` and stops. It needs AWS CLI v2 and `cosign` (in AWS CloudShell the script downloads the pinned `cosign` and checks its SHA-256). Before it creates anything it checks the inputs, finds the subnets and runs `cosign verify` on the pinned digest; it stops when the signature does not verify. It then creates, in your account and the region you choose:

1. The S3 bucket and the two IAM users with their access keys, as the [AWS template](#aws-template) does.
2. Two secrets in AWS Secrets Manager: the Admin API key, and the agent access key as JSON (`AGENT_BUCKET_ACCESS_KEY_ID`, `AGENT_BUCKET_SECRET_ACCESS_KEY`) so that ECS injects each field into the task.
3. A CloudWatch Logs log group `/ecs/<NAME_PREFIX>` (retention `LOG_RETENTION_DAYS`, default 30).
4. Three IAM roles, each trusted by its service for this account only: `<NAME_PREFIX>-task-exec` (ECS reads the agent access key and writes the logs), `<NAME_PREFIX>-task` (the agent reads the Admin API key at every run; no S3 rights) and `<NAME_PREFIX>-scheduler` (starts this task family in this cluster and passes the two task roles, nothing else).
5. An ECS cluster, a security group with no inbound rule, and a task definition: the image by digest, command `run`, read-only root filesystem, all capabilities dropped, a writable `/tmp` volume. Fargate does not offer `no-new-privileges`.
6. A schedule that starts the task every day at `AGENT_RUN_TIME` (UTC; default a per-installation minute between 00:00 and 05:59), retried up to 3 times within an hour when the start fails.
7. One run of the task right away, which starts the backfill; the script waits up to 30 minutes for it and prints the exit code. A first run that does not finish is continued by the daily runs.
8. The values for the connect form in emma, printed at the end, as the [AWS template](#aws-template) prints them.

From a clone of a version that has `deploy/aws-fargate/`:

```
AWS_REGION=eu-central-1 BUCKET_NAME=my-emma-agent-bucket AGENT_BACKFILL_START_DATE=2026-01-01 \
  AGENT_IMAGE_DIGEST=sha256:<digest> deploy/aws-fargate/install.sh
```

The script asks for the Admin API key. Optional variables: `AGENT_BUCKET_PREFIX`, `BUCKET_ENDPOINT_URL`, `SKIP_BUCKET_SETUP` (as in the AWS template), `NAME_PREFIX` (default `emma-anthropic-agent`; 1-40 characters of letters, digits, `_` and `-`), `SUBNET_ID` and `VPC_ID` (default: the default subnets of the default VPC; the script stops before it creates anything when the region has none; the subnet needs outbound internet access through a public IP or a NAT gateway), `ASSIGN_PUBLIC_IP` (default `true`; set `false` behind a NAT gateway), `TASK_ARCHITECTURE` (`ARM64` or `X86_64`, default `ARM64`), `TASK_CPU` and `TASK_MEMORY` (default 1024 and 2048), `LOG_RETENTION_DAYS`, `AGENT_RUN_TIME` and `SKIP_FIRST_RUN` (default `false`).

The script can be run again with the same `NAME_PREFIX`: it reuses the bucket, users, log group, roles, security group and schedule it finds, updates their policies and the task definition, and replaces both users' access keys, so emma's read-only key printed at the end is a new one each time. Logs: `aws logs tail /ecs/emma-anthropic-agent --region <region>`. To change the Admin API key, store it in the secret `<NAME_PREFIX>/admin-api-key`; the next run reads it. To upgrade, run the `install.sh` of the new version with its digest.

[`deploy/aws-fargate/uninstall.sh`](deploy/aws-fargate/uninstall.sh) removes the schedule, cluster, task definitions, log group, security group, roles, secrets and users after you type the `NAME_PREFIX`. It keeps the bucket and its files unless `DELETE_BUCKET=true` and `BUCKET_NAME` are set. Revoke the Admin API key in the Claude Console if it was made only for the agent.

### Helm chart

Verify the chart signature (see [Versions and signatures](#versions-and-signatures)) and install chart version 1.1.0 by the digest you verified (Helm checks a digest-only reference; with a tag in front of the digest it pulls the tag). Create a Secret with the Admin API key and a Secret with the agent bucket keys, both read from the terminal and passed on stdin, so no secret is on a command line, then install; the published chart already carries the image digest of its version. The commands are for bash:

```
read -r -s -p "Anthropic Admin API key: " ADMIN_API_KEY && echo
kubectl create secret generic anthropic-admin-key --from-file=key=/dev/stdin <<<"$ADMIN_API_KEY"
unset ADMIN_API_KEY
read -r -p "Agent access key id: " AGENT_KEY_ID
read -r -s -p "Agent secret access key: " AGENT_KEY_SECRET && echo
kubectl create secret generic agent-bucket-keys --from-literal=accessKeyId="$AGENT_KEY_ID" \
  --from-file=secretAccessKey=/dev/stdin <<<"$AGENT_KEY_SECRET"
unset AGENT_KEY_SECRET
helm install emma-anthropic-import-agent \
  oci://ghcr.io/emma-community/charts/emma-anthropic-import-agent@sha256:<chart digest> \
  --set agent.backfillStartDate=2026-01-01 \
  --set agent.key.existingSecret=anthropic-admin-key \
  --set agent.bucket.existingSecret=agent-bucket-keys \
  --set agent.bucket.endpointUrl=https://s3.eu-central-1.amazonaws.com \
  --set agent.bucket.name=my-emma-agent-bucket
```

The chart creates a `CronJob` that runs `run` once a day (`Etc/UTC`, no overlapping runs) and a `Job` (`<release>-first-run-<hash of its pod template>`, up to 2 retries) that runs `run` once at install. A `helm upgrade` that changes the pods, such as a new version, `agent.runTime` or `podLabels`, creates a new first-run Job, which runs `run` once, and Helm removes the old one; an upgrade that changes nothing in the pods keeps the finished Job and does not run it again. The default daily minute, between 00:00 and 05:59 UTC, is derived from the endpoint URL, bucket and prefix; set `agent.runTime=HH:MM` to change it. `podLabels` and `podAnnotations` are added to every pod of the chart. Other key sources: `agent.key.source=aws-secrets-manager` or `azure-key-vault` with the values in [`values.yaml`](deploy/helm/emma-anthropic-import-agent/values.yaml) and the cloud's workload identity annotation on the service account. Azure Workload Identity also needs a pod label: `--set serviceAccount.annotations.azure\.workload\.identity/client-id=<client id> --set-string 'podLabels.azure\.workload\.identity/use=true'`, which renders `azure.workload.identity/use: "true"`. Proxy and CA bundle settings are values and unset by default. The pods run as user 10001 with a read-only root filesystem and no capabilities, and request 1 vCPU and 512 MiB; `/tmp` is a writable `emptyDir` of at most `tmpSizeLimit` (default `1Gi`). `imagePullPolicy` is `IfNotPresent`; the chart never pulls a newer image. A cluster admission policy that enforces the signature is optional and not part of the chart.

### docker run

Verify the image signature (see [Versions and signatures](#versions-and-signatures)). Put the settings of the [Configuration](#configuration) table in `agent.env` (mode 0600, one `NAME=value` per line), then:

```
docker run -d --name emma-anthropic-import-agent --restart unless-stopped --env-file agent.env \
  ghcr.io/emma-community/emma-anthropic-import-agent:1.1.0@sha256:<digest> serve
```

`--restart unless-stopped` restarts the same image; it never pulls a new one.

## Upgrade

There is no automatic update. To upgrade, read the changelog, pick the new version and its digests from the release notes, verify the signature and change the pinned version and digest of the deployment:

1. AWS VM: recreate the container with the new image, see [Changing the AWS VM](#changing-the-aws-vm).
2. Helm: `helm upgrade --reset-then-reuse-values emma-anthropic-import-agent oci://ghcr.io/emma-community/charts/emma-anthropic-import-agent@sha256:<chart digest>` with the chart digest of the new version (`--reuse-values` would keep the old chart's image digest). `--reset-then-reuse-values` starts from the new chart's values and applies your own values again, including an `image.tag` or `image.digest` you set yourself, which would keep the old image: to drop them, upgrade with `--reset-values` and pass all your other values again. Run the command with `--dry-run` first and check that every `image:` line shows the new version and the image digest from the release notes. The upgrade creates a new first-run Job, which runs `run` once.
3. `docker run`: remove the container and start it with the new version and digest.

## Re-fetch

`refetch --from YYYY-MM-DD` is a one-off run that fetches every month from that date to yesterday again. Start it again if it was interrupted.

A re-fetch, the first-run Job of an upgrade and the daily run can overlap and write to the same bucket and prefix. Start a re-fetch or an upgrade only when no agent run is going on: for Helm, when `kubectl get jobs -l app.kubernetes.io/instance=emma-anthropic-import-agent` shows no Job still running, and not close to the daily run time; on the AWS VM and with `docker run`, stop the agent container first (`docker stop emma-anthropic-import-agent`) and start it again when the re-fetch has ended (`docker start emma-anthropic-import-agent`, which also runs the agent once). A stopped run leaves no partial file; the next run fetches what is missing.

1. AWS VM: connect to the VM with Session Manager (see [Changing the AWS VM](#changing-the-aws-vm)) and run the agent once with the VM's settings: `sudo docker run --rm --read-only --tmpfs /tmp:rw,noexec,nosuid,size=512m --cap-drop ALL --security-opt no-new-privileges --env-file /etc/emma-agent/agent.env --env-file /etc/emma-agent/bucket.env ghcr.io/emma-community/emma-anthropic-import-agent:1.1.0@sha256:<digest> refetch --from 2026-01-01`.
2. Helm: `helm upgrade --reuse-values emma-anthropic-import-agent oci://ghcr.io/emma-community/charts/emma-anthropic-import-agent@sha256:<chart digest> --set refetch.enabled=true --set refetch.from=2026-01-01` creates a one-off `Job`. Delete the Job when it is done and upgrade again with `--set refetch.enabled=false`.
3. `docker run`: `docker run --rm --env-file agent.env ghcr.io/emma-community/emma-anthropic-import-agent:1.1.0@sha256:<digest> refetch --from 2026-01-01`.

## Commands

| Command | Effect |
|---|---|
| `serve` (default) | Runs once at start, then once a day at `AGENT_RUN_TIME` (UTC). A failed run is retried at the next daily run. Stops with a non-zero exit code when the key file mode is not 0600 or 0400. |
| `run` | Runs once and exits: 0 when the run ended without an error, 1 otherwise. Use it for a Kubernetes CronJob or cron. |
| `refetch --from YYYY-MM-DD` | One-off run that fetches every month from that date to yesterday again as `BACKFILL` files, whatever `console/` holds, and exits. |
| `set-key` | Reads the Admin API key from stdin, stores it in `AGENT_KEY_FILE` with mode 0600 and starts a run. |

Re-fetch with the command line: `finops-anthropic-import-agent refetch --from 2026-01-01`; for each deployment way see [Re-fetch](#re-fetch).

Store the key on a VM: `printf '%s' "$ADMIN_API_KEY" | finops-anthropic-import-agent set-key`.

## Configuration

All settings are environment variables, checked at start. An invalid value stops the process with a non-zero exit code before any request, and no status file is written.

| Variable | Required | Meaning |
|---|---|---|
| `AGENT_KEY_SOURCE` | yes | Where the Admin API key is read from: `env`, `file`, `aws-secrets-manager` or `azure-key-vault`. A Kubernetes Secret is passed as `env`. |
| `AGENT_KEY_ENV_VAR` | no | `env` source: name of the variable that holds the key. Default `ANTHROPIC_ADMIN_API_KEY`. |
| `AGENT_KEY_FILE` | `file` source and `set-key` | Path of the key file. An existing file must have mode 0600 or 0400; a missing file means no key is stored. Do not mount a Kubernetes Secret as the key file: Kubernetes mounts Secret files owned by root, and with `fsGroup` they become group-readable (0440), which the agent rejects. Pass the Secret as an environment variable with `secretKeyRef`. |
| `AGENT_KEY_AWS_SECRET_ID` | `aws-secrets-manager` | Secret id; the secret string is the key. AWS credentials come from the standard AWS credential chain. |
| `AGENT_KEY_AWS_REGION` | `aws-secrets-manager` | Region of the secret. |
| `AGENT_KEY_AZURE_VAULT_URL` | `azure-key-vault` | Vault URL, `https://...`. Credentials come from `DefaultAzureCredential`. |
| `AGENT_KEY_AZURE_SECRET_NAME` | `azure-key-vault` | Secret name; the secret value is the key. |
| `AGENT_BUCKET_ENDPOINT_URL` | yes | Endpoint URL of the S3-compatible storage. Must start with `https://`; a host that resolves to a private, loopback or link-local address is rejected. |
| `AGENT_BUCKET_REGION` | no | Signing region. Default `us-east-1`. |
| `AGENT_BUCKET_VIRTUAL_HOSTED` | no | `true` for virtual-hosted-style addressing. Default `false` (path-style). |
| `AGENT_BUCKET_NAME` | yes | Bucket name. |
| `AGENT_BUCKET_PREFIX` | no | Path prefix; joined to every path by one `/` whatever slashes it starts or ends with. |
| `AGENT_BUCKET_ACCESS_KEY_ID` | yes | Agent access key id. The key needs list, read and write on `console/` and write on `status/agent.json`; no delete. |
| `AGENT_BUCKET_SECRET_ACCESS_KEY` | yes | Agent secret access key. |
| `AGENT_BACKFILL_START_DATE` | yes | First day to import, `YYYY-MM-DD`, not after today (UTC). With today, the first run imports nothing and only checks the key and writes `status/agent.json`; the next day's run writes the first file. |
| `AGENT_RUN_TIME` | no | Daily run time, `HH:MM` UTC. Default: a minute between 00:00 and 05:59 UTC derived from the endpoint URL, bucket and prefix, so it differs per installation and stays the same across restarts. |
| `AGENT_CA_BUNDLE` | no | Path of a PEM file with the CA certificates to trust, used by the Anthropic, bucket and secret store connections (for a TLS-inspecting proxy). When unset, the default trust store is used; `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `AWS_CA_BUNDLE` have no effect. |
| `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` | no | Proxy for all three connections, including the STS calls of the AWS credential chain (upper-case names only; `ALL_PROXY` and lower-case names are ignored). Through a proxy the agent cannot see which address the bucket host resolves to, so the bucket address check below does not apply; the proxy is then responsible for not reaching private addresses. TLS is still verified end to end. |

## Network destinations

### Running agent

The agent connects only to:

1. `api.anthropic.com` (HTTPS).
2. The secret store of the chosen key source: for `aws-secrets-manager`, `secretsmanager.<region>.amazonaws.com` and the AWS credential endpoints the SDK uses (`sts.<region>.amazonaws.com`, the instance metadata service `169.254.169.254`); for `azure-key-vault`, the vault host and `login.microsoftonline.com`. The `env` and `file` sources need none.
3. The bucket endpoint.

The agent sends no telemetry, makes no update check and never calls emma. The bucket endpoint must not resolve to a private, loopback or link-local address: the host is checked at start, and the address of every new connection to the bucket (the bucket host itself in virtual-hosted style) is checked before anything is sent, so a DNS answer that changes while `serve` runs is caught; such a run fails with `BUCKET_WRITE_FAILED`. The deployment artifacts in this repository add no destination to the agent.

### Install-time traffic

The host that installs the agent, not the running agent, also connects to:

1. The container registry `ghcr.io` to pull the image and the Helm chart.
2. The package repositories of the VM's operating system (AWS template: Amazon Linux package repositories for `docker`) and `github.com` and `release-assets.githubusercontent.com` to download `cosign` (AWS template).
3. The Sigstore endpoints used by `cosign verify`: `tuf-repo-cdn.sigstore.dev`, `rekor.sigstore.dev`. Only the machine that runs `cosign verify` needs them.

## System requirements

1. CPU: 1 vCPU.
2. Memory: 512 MiB. A run holds one response page at a time; the console file being written stays in memory up to 16 MiB and moves to a temporary file beyond that (item 3).
3. Disk: no persistent disk. The agent writes locally the key file created by `set-key` and, for a console file larger than 16 MiB, a temporary file in `/tmp` (or `TMPDIR`) that it deletes after the upload. With a read-only root filesystem, `/tmp` needs a writable mount: the Helm chart mounts an `emptyDir`, the AWS VM a `tmpfs` of 512 MiB; for a `docker run` with `--read-only`, add `--tmpfs /tmp:rw,noexec,nosuid,size=512m`.
4. Network: outbound HTTPS (port 443) to the destinations above. No inbound connection.
5. Runtime: the container image (Python 3.14 on Alpine, runs as a non-root user), or Python 3.14 with `pip install .`.

## License

Apache-2.0, see [LICENSE](LICENSE). To report a vulnerability see [SECURITY.md](SECURITY.md). The bucket contract that every producer follows is [docs/bucket-contract.md](docs/bucket-contract.md).

## Tests

`uv run pytest` runs every test. Unit tests need no Docker. Tests marked `integration` use Docker through Testcontainers: `tests/test_storage.py` runs the storage client against MinIO, and `tests/test_image.py` builds the image from the `Dockerfile` and runs `run` against a TLS MinIO, a fake Anthropic API and a CONNECT proxy on one Docker network. Without a Docker daemon the integration tests are skipped with the reason shown by `pytest -rs`.

The deployment artifacts are tested without cloud access: `tests/test_chart.py` renders the Helm chart with `helm`, `tests/test_aws_template.py` runs `deploy/aws/install.sh` against a fake `aws` CLI, `tests/test_tools_lint.py` runs `actionlint` and `tests/test_signing.py` signs and verifies an image with a throwaway key against a local registry. Each tool runs from a container image pinned by digest.

`uv run pytest -m "not integration"` runs the unit tests only.

For Colima or Podman, set `DOCKER_HOST` to the socket (for Colima, `unix://$HOME/.colima/default/docker.sock`). If the Ryuk cleanup container cannot mount that socket, set `TESTCONTAINERS_RYUK_DISABLED=true` and remove leftover containers yourself.
