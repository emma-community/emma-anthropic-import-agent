# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Every release has a section here; the release workflow fails without one.

## 1.2.0 - 2026-12-23

1. AWS template for Google Workspace (`deploy/aws/google-workspace.sh`): creates the S3 bucket, emma's read key and the emma browser extension's write key of an emma Google Workspace data source, and prints the values for the connect form in emma and for the extension connection. `SKIP_BUCKET_CREATION=true` creates the keys for an existing bucket.
2. The agent, its configuration and the bucket contract (v1.1) are unchanged.

## 1.1.0 - 2026-12-08

1. The usage request no longer fails. 1.0.0 and 1.0.1 asked `/v1/organizations/usage_report/messages` for nine `group_by[]` dimensions, and the Admin API accepts at most five, so every run failed and no console file was written. Usage is now requested in parts: one request grouped by service tier, context window, speed and inference geo, then one request filtered to each combination it returned and grouped by user, API key, service account, workspace and model. All nine dimensions are kept.
2. The console file is written only when the parts add up to the grouped request for every day and combination. On a mismatch the period is fetched once more; a second mismatch fails the run with `ANTHROPIC_UNAVAILABLE`.
3. Bucket contract v1.1: the console run file gets `usageDetail`, and its usage entry in `requests` holds the grouped request only. emma reads console run files from version 1.1; the status file is unchanged.
4. AWS template (`deploy/aws/install.sh`): without `SUBNET_ID`, the script stops before it creates anything when the region has no default VPC.

## 1.0.1 - 2026-12-04

1. AWS template (`deploy/aws/install.sh`): the VM launch is retried every 5 s, at most 12 times, while EC2 does not yet see the instance profile the script has just created. Before, the script could stop at step 5 with `Invalid IAM Instance Profile name` and leave the resources of steps 1 to 4 behind.
2. The agent, its configuration and the bucket contract (v1.0) are unchanged.

## 1.0.0 - 2026-12-03

First public release of the emma agent for Anthropic Console.

1. Reads six Anthropic Admin API endpoints with the customer's Admin API key: `/v1/organizations/cost_report`, `/v1/organizations/usage_report/messages`, `/v1/organizations/users`, `/v1/organizations/api_keys`, `/v1/organizations/me`, `/v1/organizations/workspaces`.
2. Writes the raw responses to the customer's S3-compatible bucket as one file per period (backfill by month, then a daily 30-day re-import) and `status/agent.json` after every run, as described in `docs/bucket-contract.md` v1.0.
3. Admin API key sources: environment variable, file, AWS Secrets Manager, Azure Key Vault.
4. Commands `serve`, `run`, `refetch --from` and `set-key`.
5. Deployment: AWS CLI template (`deploy/aws/install.sh`), Helm chart (`deploy/helm/emma-anthropic-import-agent`), `docker run`.
6. Container image and Helm chart signed with cosign; install by version and digest only; no automatic update.
