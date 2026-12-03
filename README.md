# finops-anthropic-import-agent
emma agent: reads the Anthropic Admin API in the customer's environment and writes raw files to the customer's S3-compatible bucket

The agent takes no instructions from emma and never calls emma. Every day it reads six Anthropic Admin API endpoints with the customer's Admin API key and writes the raw responses and `status/agent.json` to the customer bucket, as described by the bucket contract v1.0.

## What the agent does

1. Requests (all `GET`, base URL `https://api.anthropic.com`, fixed in code; no setting adds a request or a write): `/v1/organizations/cost_report`, `/v1/organizations/usage_report/messages`, `/v1/organizations/users`, `/v1/organizations/api_keys`, `/v1/organizations/me`, `/v1/organizations/workspaces`. Every page of every request is read. A request rejected with HTTP 429 or failed with HTTP 5xx or a network error is re-attempted up to 3 times, after the `Retry-After` value or 60 seconds.
2. Files: one file per period, `console/raw/<YYYY-MM>/<start>_<end>_<fetchedAt>.json`, written with one `PutObject` only when all six requests succeeded with all their pages. `status/agent.json` is written after every run. Plain JSON, UTF-8, UTC.
3. Periods: the first run backfills from the backfill start date to yesterday, one calendar month per file, oldest month first. A run finds finished months by listing `console/raw/` (file names only); there is no other checkpoint. An interrupted backfill resumes from the first missing month and continues as `BACKFILL` files up to yesterday, even inside the re-import window; it counts as finished once a file ends on the day before its own fetch date. After that, every run writes the 30 days ending yesterday as one `REIMPORT` file, and first backfills any month missing before that window. The last `BACKFILL` file of a run has `backfillComplete` true.
4. The agent reads and lists only `console/`, writes only `console/raw/` files and `status/agent.json`, and never deletes.

## Commands

| Command | Effect |
|---|---|
| `serve` (default) | Runs once at start, then once a day at `AGENT_RUN_TIME` (UTC). A failed run is retried at the next daily run. Stops with a non-zero exit code when the key file mode is not 0600 or 0400. |
| `run` | Runs once and exits: 0 when the run ended without an error, 1 otherwise. Use it for a Kubernetes CronJob or cron. |
| `refetch --from YYYY-MM-DD` | One-off run that fetches every month from that date to yesterday again as `BACKFILL` files, whatever `console/` holds, and exits. |
| `set-key` | Reads the Admin API key from stdin, stores it in `AGENT_KEY_FILE` with mode 0600 and starts a run. |

Re-fetch with Docker (the same variables as for `serve`; the example reads the key from an environment variable):

```
docker run --rm --env-file agent.env finops-anthropic-import-agent:<version> refetch --from 2026-01-01
```

Re-fetch with the command line: `finops-anthropic-import-agent refetch --from 2026-01-01`.

Store the key on a VM: `printf '%s' "$ADMIN_API_KEY" | finops-anthropic-import-agent set-key`.

## Configuration

All settings are environment variables, checked at start. An invalid value stops the process with a non-zero exit code before any request, and no status file is written.

| Variable | Required | Meaning |
|---|---|---|
| `AGENT_KEY_SOURCE` | yes | Where the Admin API key is read from: `env`, `file`, `aws-secrets-manager` or `azure-key-vault`. A Kubernetes Secret is passed as `env` or `file`. |
| `AGENT_KEY_ENV_VAR` | no | `env` source: name of the variable that holds the key. Default `ANTHROPIC_ADMIN_API_KEY`. |
| `AGENT_KEY_FILE` | `file` source and `set-key` | Path of the key file. An existing file must have mode 0600 or 0400; a missing file means no key is stored. A Kubernetes Secret mounted as the key file needs `defaultMode: 0400`. |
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
| `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` | no | Proxy for all three connections (upper-case names only; `ALL_PROXY` and lower-case names are ignored). |

## Network destinations

The agent connects only to:

1. `api.anthropic.com` (HTTPS).
2. The secret store of the chosen key source: for `aws-secrets-manager`, `secretsmanager.<region>.amazonaws.com` and the AWS credential endpoints the SDK uses (`sts.<region>.amazonaws.com`, the instance metadata service `169.254.169.254`); for `azure-key-vault`, the vault host and `login.microsoftonline.com`. The `env` and `file` sources need none.
3. The bucket endpoint.

The agent sends no telemetry, makes no update check and never calls emma. The host of the bucket endpoint is resolved once at start with the system DNS resolver for the endpoint check.

## System requirements

1. CPU: 1 vCPU.
2. Memory: 512 MiB. A run holds the responses of one period in memory before it writes the file.
3. Disk: no persistent disk. The only file the agent writes locally is the key file created by `set-key`.
4. Network: outbound HTTPS (port 443) to the destinations above. No inbound connection.
5. Runtime: the container image (Python 3.14 on Alpine, runs as a non-root user), or Python 3.14 with `pip install .`.

## Tests

`uv run pytest` runs every test. Unit tests need no Docker. Tests marked `integration` use Docker through Testcontainers: `tests/test_storage.py` runs the storage client against MinIO, and `tests/test_image.py` builds the image from the `Dockerfile` and runs `run` against a TLS MinIO, a fake Anthropic API and a CONNECT proxy on one Docker network. Without a Docker daemon the integration tests are skipped with the reason shown by `pytest -rs`.

`uv run pytest -m "not integration"` runs the unit tests only.

For Colima or Podman, set `DOCKER_HOST` to the socket (for Colima, `unix://$HOME/.colima/default/docker.sock`). If the Ryuk cleanup container cannot mount that socket, set `TESTCONTAINERS_RYUK_DISABLED=true` and remove leftover containers yourself.
