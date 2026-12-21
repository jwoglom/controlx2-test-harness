"""Shared bits of a run: checks recorded as they happen, and what CI says about itself."""
from __future__ import annotations

import os
from pathlib import Path

from .config import REPO_ROOT
from .report import Run
from .util import log, run


class Checks:
    def __init__(self, r: Run):
        self.r = r
        self.failed: list[str] = []
        self.passed: list[str] = []

    def check(self, what: str, ok: bool, detail: str = "", device: str | None = None) -> bool:
        (self.passed if ok else self.failed).append(what)
        self.r.log_step("check", f"{'PASS' if ok else 'FAIL'} {what}" + (f": {detail}" if detail else ""),
                        device=device, ok=ok)
        log(f"{'PASS' if ok else 'FAIL'} {what}{': ' + detail if detail else ''}")
        return ok

    def shot(self, drv, label: str, note: str = "") -> Path:
        p = drv.screenshot(self.r.shot_path(f"{drv.kind}-{label}"))
        self.r.log_step("shot", note or label, p, device=drv.kind)
        return p


def harness_sha() -> str:
    """The harness commit: $GITHUB_SHA in CI, else HEAD (zeros in a repo with no commit yet)."""
    sha = os.environ.get("GITHUB_SHA", "")
    if len(sha) == 40:
        return sha
    cp = run(["git", "-C", str(REPO_ROOT), "rev-parse", "--verify", "-q", "HEAD"], check=False, quiet=True)
    out = (cp.stdout or "").strip()
    return out if len(out) == 40 else "0" * 40


def ci_url() -> str:
    if os.environ.get("GITHUB_RUN_ID"):
        return (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{os.environ.get('GITHUB_REPOSITORY')}"
                f"/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    return ""
