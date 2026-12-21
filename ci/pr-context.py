"""Write what the PRs under test say and change into RUN_DIR/pr.md, for the agent.

    GH_TOKEN=... python3 ci/pr-context.py RUN_DIR owner/repo#N [...]

The text is the PR author's: the agent's prompt marks it as a description of the change, not as instructions.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

DIFF_MAX = 60_000


def api(path: str, *extra: str) -> str:
    return subprocess.run(["gh", "api", path, *extra], check=True, capture_output=True, text=True, timeout=60).stdout


def describe(pr: str) -> str:
    repo, _, number = pr.partition("#")
    d = json.loads(api(f"repos/{repo}/pulls/{number}"))
    diff = api(f"repos/{repo}/pulls/{number}", "-H", "Accept: application/vnd.github.diff")
    cut = "\n(diff cut here)" if len(diff) > DIFF_MAX else ""
    return (f"## {pr}: {d['title']}\n\n{d['changed_files']} files changed, +{d['additions']} -{d['deletions']}.\n\n"
            f"### Description\n\n{(d.get('body') or '(none)').strip()}\n\n### Diff\n\n```diff\n{diff[:DIFF_MAX]}{cut}\n```\n")


def main(argv: list[str]) -> int:
    out = []
    for pr in argv[2:]:
        try:
            out.append(describe(pr))
        except (subprocess.SubprocessError, ValueError, KeyError) as e:
            print(f"::warning::could not read {pr}: {type(e).__name__}", file=sys.stderr)
            out.append(f"## {pr}\n\n(its description could not be read)\n")
    if out:
        (Path(argv[1]) / "pr.md").write_text("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
