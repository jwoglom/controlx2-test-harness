"""Check a run's workflow inputs before anything is checked out, and say which PRs it tests.

    IN_CONTROLX2=... IN_PUMPX2=... IN_STAGES=... python3 ci/inputs.py >> "$GITHUB_OUTPUT"

Prints `prs=owner/repo#N ...` (blank for branches), for the agent's context and the PR comment.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness.app import parse_ref, split_refs  # noqa: E402
from harness.config import CONFIG  # noqa: E402
from harness.e2e import with_needs  # noqa: E402
from harness.util import HarnessError  # noqa: E402


def prs(controlx2: str, pumpx2: str) -> list[str]:
    out = []
    for spec, repo in ((controlx2 or "main", CONFIG.get("CH_CONTROLX2_REPO")), (pumpx2, CONFIG.get("CH_PUMPX2_REPO"))):
        if not spec:
            continue
        for one in split_refs(spec):
            ref, shown = parse_ref(one, repo)
            if ref.startswith("refs/pull/"):
                out.append(shown)
    return out


def main() -> int:
    try:
        found = prs(os.environ.get("IN_CONTROLX2", "").strip(), os.environ.get("IN_PUMPX2", "").strip())
        with_needs([s.strip() for s in os.environ.get("IN_STAGES", "").split(",") if s.strip()])
    except HarnessError as e:
        print(f"::error title=Invalid input::{e}", file=sys.stderr)
        return 1
    print(f"prs={' '.join(found)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
