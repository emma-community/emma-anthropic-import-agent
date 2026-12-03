"""REQ-2162-09, -11, -14, -16: commands and statements in the README."""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
README = (REPO / "README.md").read_text(encoding="utf-8")
CHART = REPO / "deploy" / "helm" / "emma-anthropic-import-agent"
IDENTITY = "--certificate-identity https://github.com/emma-community/emma-anthropic-import-agent/.github/workflows/release.yml@refs/tags/v1.0.0"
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
        assert re.search(r"emma-anthropic-import-agent:1\.0\.0@sha256:<digest>", command), command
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
