"""The repo is public: live-proof evidence under ops/live/evidence never carries a hub token.

The hub index file is named `index-<token>.html`; the token is the secret that makes the
hub page URL unguessable. A pasted proof once committed a real one (epic 4 gate, finding H).
Evidence shows `index-<hub-token>.html`."""
from __future__ import annotations

import re
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parents[3] / "ops" / "live" / "evidence"
HUB_FILE = re.compile(r"index-[0-9a-fA-F]{12,64}\.html")


def test_no_evidence_file_carries_a_hub_token():
    leaks = []
    for path in sorted(EVIDENCE.rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if HUB_FILE.search(line):
                leaks.append(f"{path.relative_to(EVIDENCE)}:{lineno}")
    assert not leaks, f"unredacted hub token (use index-<hub-token>.html): {leaks}"


def test_the_pattern_catches_a_real_token_and_spares_the_placeholder():
    assert HUB_FILE.search("https://s3.delo.sh/projects/bb/index-774cd3e2dfa5c177.html")
    assert not HUB_FILE.search("https://s3.delo.sh/projects/bb/index-<hub-token>.html")
