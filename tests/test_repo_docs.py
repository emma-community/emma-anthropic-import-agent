"""REQ-2162-01, -02, -03, -16: license, README content, SECURITY.md and CODEOWNERS."""

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text(encoding="utf-8")

SIX_REQUESTS = [
    "/v1/organizations/cost_report",
    "/v1/organizations/usage_report/messages",
    "/v1/organizations/users",
    "/v1/organizations/api_keys",
    "/v1/organizations/me",
    "/v1/organizations/workspaces",
]


def _section(text: str, heading: str) -> str:
    """The text under a Markdown heading up to the next heading of the same or a higher level."""
    match = re.search(rf"^(#+) {re.escape(heading)}\n", text, re.MULTILINE)
    assert match, heading
    rest = text[match.end() :]
    following = re.search(rf"^#{{1,{len(match.group(1))}}} ", rest, re.MULTILINE)
    return rest[: following.start()] if following else rest


def test_req_2162_01_license_apache() -> None:
    license_text = (REPO / "LICENSE").read_text(encoding="utf-8")
    assert license_text.lstrip().startswith("Apache License")
    assert "Version 2.0, January 2004" in license_text
    assert "END OF TERMS AND CONDITIONS" in license_text
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "Apache-2.0"
    assert project["license-files"] == ["LICENSE"]
    assert "Apache-2.0" in _section(README, "License")


def test_req_2162_02_readme_six_requests() -> None:
    for path in SIX_REQUESTS:
        assert path in README
    assert set(re.findall(r"/v1/organizations/[a-z_/]+[a-z]", README)) == set(SIX_REQUESTS)


def test_req_2162_02_readme_no_telemetry() -> None:
    assert "sends no telemetry" in README
    assert "api.anthropic.com" in README
    running = _section(README, "Running agent")
    install_time = _section(README, "Install-time traffic")
    assert len(re.findall(r"^\d+\. ", running, re.MULTILINE)) == 3
    for name in ("ghcr.io", "tuf-repo-cdn.sigstore.dev", "rekor.sigstore.dev", "package repositories"):
        assert name in install_time
        assert name not in running


def test_req_2162_02_readme_deployment_order() -> None:
    headings = ["### emma application", "### AWS template", "### Helm chart", "### docker run"]
    positions = [README.index(heading) for heading in headings]
    assert positions == sorted(positions)
    assert "see emma documentation" in _section(README, "emma application")


def test_req_2162_03_security_policy() -> None:
    security = (REPO / "SECURITY.md").read_text(encoding="utf-8")
    assert "GitHub private vulnerability reporting" in _section(security, "Reporting a vulnerability")
    assert "@" not in security


def test_req_2162_03_codeowners_exact_line() -> None:
    codeowners = (REPO / ".github" / "CODEOWNERS").read_text(encoding="utf-8")
    assert codeowners == "* @anton-emma @gcherkasov @alexeyvromanov @barte1by @dshimanskiy\n"
    assert "/.github/" not in codeowners
    assert "@emma-community/" not in codeowners


def test_req_2162_03_kubernetes_secret_is_passed_as_env() -> None:
    configuration = _section(README, "Configuration")
    assert "defaultMode: 0400" not in README
    assert "A Kubernetes Secret is passed as `env`." in configuration
    assert "Do not mount a Kubernetes Secret as the key file" in configuration
