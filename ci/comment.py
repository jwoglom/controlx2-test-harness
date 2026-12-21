"""Post a run's comment.md on the PRs it tested, and hide this harness's earlier comments there as outdated.

    GH_TOKEN=... python3 ci/comment.py COMMENT.md owner/repo#N [...]

Prints one line per PR. Exit 1 when a comment could not be posted: the markdown is in the run's artifact either way.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

MARKER = "<!-- controlx2-test-harness comment -->"
MINIMIZE = ("mutation($id: ID!) { minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) "
            "{ minimizedComment { isMinimized } } }")


def gh(*args: str) -> str:
    return subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True, timeout=60).stdout


def earlier(comments: list[dict], posted: dict) -> list[str]:
    """The node ids of this harness's older comments: its marker, by the author of the one just posted."""
    who = (posted.get("user") or {}).get("login")
    return [c["node_id"] for c in comments if MARKER in (c.get("body") or "") and c["id"] != posted["id"]
            and (c.get("user") or {}).get("login") == who]


def post(pr: str, body: str) -> str:
    repo, _, number = pr.partition("#")
    with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
        json.dump({"body": body.rstrip() + "\n\n" + MARKER + "\n"}, f)
        f.flush()
        posted = json.loads(gh(f"repos/{repo}/issues/{number}/comments", "--input", f.name))
    try:
        for node in earlier(json.loads(gh(f"repos/{repo}/issues/{number}/comments?per_page=100")), posted):
            gh("graphql", "-f", f"query={MINIMIZE}", "-F", f"id={node}")
    except (subprocess.SubprocessError, ValueError) as e:
        print(f"::notice::earlier comments on {pr} were not hidden ({type(e).__name__})")
    return posted["html_url"]


def main(argv: list[str]) -> int:
    body, rc = Path(argv[1]).read_text(), 0
    for pr in argv[2:]:
        try:
            print(f"posted {post(pr, body)}")
        except subprocess.CalledProcessError as e:
            print(f"::warning title=PR comment not posted::{pr}: {(e.stderr or '').strip()[:300]}")
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
