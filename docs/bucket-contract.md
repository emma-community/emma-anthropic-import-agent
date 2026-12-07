# Anthropic Console bucket contract — v1.1

* [General rules](#general-rules)
* [Layout](#layout)
* [Console run file](#console-run-file)
* [Agent status file](#agent-status-file)
* [Error codes](#error-codes)
* [Own automation](#own-automation)
* [Compatibility](#compatibility)
* [JSON Schema files](#json-schema-files)

The layout and file formats of the customer bucket that every producer follows: the emma agent or the customer's own automation. emma reads only these paths, read-only.

Version 1.1 defines no CSV file: the Anthropic Console layout has only the JSON paths below.

## General rules

| Rule | Value |
| :-- | :-- |
| Time zone | UTC for every day and timestamp |
| Day format | `YYYY-MM-DD` |
| Timestamp format | ISO 8601, `YYYY-MM-DDTHH:mm:ssZ` |
| Encoding | UTF-8 |
| JSON compression | Optional gzip; file name ends with `.json.gz` |
| Storage | Any S3-compatible storage: ListObjectsV2, GetObject and PutObject signed with AWS Signature Version 4, at a public HTTPS endpoint, path-style or virtual-hosted-style addressing; every producer and emma send an additional checksum (`x-amz-checksum-*`) only when the call requires it |
| Writes | One object per write (single PUT), so emma never reads a partial file |
| Contract version | `contractVersion` `<major>.<minor>` in every JSON file; emma reads console run files from version 1.1 and status files from version 1.0, of major version 1 only, and does not load other versions (`FILE_SKIPPED`); a minor version only adds fields: it does not rename or remove a field or change its type, and older readers ignore the added fields |
| Unknown paths | Ignored |
| Invalid files | Not loaded; the data source shows a warning with the file name |

## Layout

```
<prefix>/
  console/raw/<YYYY-MM>/<start>_<end>_<fetchedAt>.json[.gz]   Console runs (agent)
  status/agent.json                                            Agent status
```

`<prefix>` is the path prefix entered on the data source, joined to the path by one `/` whatever slashes it starts or ends with. A file in a subfolder of a layout folder is an unknown path.

## Console run file

Path: `console/raw/<YYYY-MM>/<start>_<end>_<fetchedAt>.json[.gz]`

* `<YYYY-MM>` — the month of `<start>`.
* `<start>`, `<end>` — the first and last day the run covers, inclusive.
* `<fetchedAt>` — the run's fetch time, `YYYYMMDDTHHmmssZ`.

One file holds one complete run for one period: a backfill month or the 30-day re-import window. A file is written only when every request and every page succeeded.

```json
{
  "contractVersion": "1.1",
  "agentVersion": string,              // semantic version, e.g. "1.4.0"
  "organizationId": string,            // from GET /v1/organizations/me
  "fetchedAt": string,                 // ISO 8601 timestamp
  "period": {
    "start": string,                   // YYYY-MM-DD, inclusive
    "end": string                      // YYYY-MM-DD, inclusive
  },
  "kind": string,                      // enum: BACKFILL, REIMPORT
  "backfillComplete": boolean,         // true only on the last backfill file
  "requests": [
    {
      "endpoint": string,              // enum: /v1/organizations/cost_report, /v1/organizations/usage_report/messages, /v1/organizations/users, /v1/organizations/api_keys, /v1/organizations/me, /v1/organizations/workspaces
      "params": object,                // query parameters as sent, without the Admin API key
      "pages": [ object ]              // every response body, unchanged, in page order
    }
  ],
  "usageDetail": [                     // added in 1.1
    {
      "endpoint": string,              // always /v1/organizations/usage_report/messages
      "params": object,                // query parameters as sent, with the filters of one combination
      "pages": [ object ]              // every response body, unchanged, in page order
    }
  ]
}
```

Rules:

* `requests` holds each of the six endpoints exactly once; `cost_report` and `usage_report/messages` are requested with daily buckets (`bucket_width` `1d`) and `group_by[]`; `params` records them as sent.
* `usage_report/messages` accepts at most five `group_by[]` dimensions, so usage is requested in parts. In `requests` it is grouped by `service_tier`, `context_window`, `speed` and `inference_geo`. `usageDetail` holds one request for each combination of those four values that this request returned: filtered to it with `service_tiers[]`, `context_window[]`, `speeds[]` and `inference_geos[]`, and grouped by `account_id`, `api_key_id`, `service_account_id`, `workspace_id` and `model`. A `usageDetail` row has null in the four filtered fields; their values are the filters in its `params`. Combinations do not overlap, and the file is written only when, for each day and combination, the token counts of the `usageDetail` rows add up to those of the `requests` entry.
* The file never contains the Admin API key or any request header.
* For overlapping files emma applies the one with the later object last-modified time; the later object name breaks a tie. `fetchedAt` is informational.
* emma ignores a file whose `organizationId` differs from the bound organization (`FILE_SKIPPED`).

## Agent status file

Path: `status/agent.json`. Written after every run.

```json
{
  "contractVersion": "1.1",
  "agentVersion": string,                 // semantic version
  "organizationId": nullable(string),     // null until the first successful organization request
  "organizationName": nullable(string),
  "backfillStartDate": string,            // YYYY-MM-DD, from the agent configuration
  "keyCheck": string,                     // enum: OK, REJECTED, NOT_CHECKED
  "lastRunAt": string,                    // ISO 8601 timestamp
  "lastSuccessAt": nullable(string),      // ISO 8601 timestamp of the last run that wrote a file
  "lastError": nullable({                 // null after a successful run
    "code": string,                       // enum: ANTHROPIC_KEY_REJECTED, ANTHROPIC_PERMISSION_DENIED, ANTHROPIC_REQUEST_FAILED, ANTHROPIC_UNAVAILABLE, ANTHROPIC_RATE_LIMITED, BUCKET_WRITE_FAILED
    "message": string,                    // free text, without secrets
    "at": string                          // ISO 8601 timestamp
  })
}
```

Error codes: see [Error codes](#error-codes).

## Error codes

`lastError.code` of the status file. Kind says whether the error is expected to go away on its own. Status reason is the reason emma shows on the data source.

| Code | Kind | Meaning | Status reason |
| :-- | :-- | :-- | :-- |
| `ANTHROPIC_KEY_REJECTED` | Permanent | Anthropic rejected the Admin API key (HTTP 401) | `AGENT_ERROR` |
| `ANTHROPIC_PERMISSION_DENIED` | Permanent | The key lacks a permission (HTTP 403) | `AGENT_ERROR` |
| `ANTHROPIC_REQUEST_FAILED` | Permanent | Any other HTTP 4xx response | `AGENT_ERROR` |
| `ANTHROPIC_UNAVAILABLE` | Transient | HTTP 5xx or network error after the re-attempts. It also covers a response the agent cannot read and an unexpected agent failure. | — |
| `ANTHROPIC_RATE_LIMITED` | Transient | HTTP 429 after the re-attempts | — |
| `BUCKET_WRITE_FAILED` | Transient | The agent could not write to the bucket | — |

## Own automation

A customer's own producer may replace the agent:

* Console — write run files and `status/agent.json` as above; `organizationId` binds the data source; `agentVersion` must not be below emma's minimum supported version.
* Permissions — the keys have these rights:

| Key | Rights | Used by |
| :-- | :-- | :-- |
| Agent access key | List, read and write objects in `console/`; write `status/agent.json`; no delete | Agent |
| emma's read-only access key | List and read only the paths of the layout above; no write, no delete | emma |

On Google Cloud Storage, replacing an object needs delete permission, so the agent access key there needs it too: the agent replaces `status/agent.json` after every run.

## Compatibility

The contract is backward compatible within a major version. A minor version only adds fields; it does not rename or remove a field or change its type, and a reader of major version 1 ignores the fields it does not know. A change that is not backward compatible raises the major version, and emma does not load files of another major version.

| Version | Change |
| :-- | :-- |
| 1.0 | First version |
| 1.1 | Console run file: `usageDetail` added; the `usage_report/messages` entry in `requests` is grouped by `service_tier`, `context_window`, `speed` and `inference_geo` only. A 1.0 reader would take that entry for the whole usage, so emma does not load console run files of version 1.0 |

## JSON Schema files

The schemas of the two files are published as JSON Schema (draft 2020-12) in [`schemas/`](schemas/):

1. [`console-run-file.schema.json`](schemas/console-run-file.schema.json): the console run file.
2. [`agent-status.schema.json`](schemas/agent-status.schema.json): the agent status file.

They are reader schemas for major version 1: `contractVersion` matches `^1\.[1-9]\d*$` in the console run file and `^1\.\d+$` in the status file, and added properties are accepted. A customer's own producer validates the files it writes against them before it uploads, for example with `check-jsonschema --schemafile docs/schemas/agent-status.schema.json status.json`. The agent's tests validate the files it writes against these same files.
