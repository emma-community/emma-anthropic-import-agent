# Changelog

Versions follow [Semantic Versioning](https://semver.org/). Every release has a section here; the release workflow fails without one.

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
