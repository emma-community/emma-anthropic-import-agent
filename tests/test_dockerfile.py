"""REQ-2162-17: both base images are pinned by digest."""

import re
from pathlib import Path

DOCKERFILE = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")


def test_req_2162_17_bases_pinned() -> None:
    froms = [line for line in DOCKERFILE.splitlines() if line.startswith("FROM ")]
    assert len(froms) == 2
    digests = []
    for line in froms:
        match = re.search(r"@(sha256:[0-9a-f]{64})", line)
        assert match, line
        digests.append(match.group(1))
    assert digests[0] == digests[1]
