# Security policy

## Reporting a vulnerability

Report a vulnerability through GitHub private vulnerability reporting: open the Security tab of https://github.com/emma-community/emma-anthropic-import-agent and choose "Report a vulnerability". Do not open a public issue or pull request for it.

Include the agent version, the deployment way (AWS template, Helm, `docker run`) and the steps to reproduce. Never include an Admin API key or bucket access key in a report.

## Supported versions

Fixes are released for the latest 1.x version. Install a fixed version by pinning its version and image digest; installed agents do not update themselves.

## Out of scope

1. Findings that need the Admin API key or the bucket keys of the reporter's own environment to be already compromised.
2. Vulnerabilities in the Anthropic API, AWS, Kubernetes or Docker themselves.
