"""The GitHub Actions job summary of a run (markdown on stdout). Adapted from jwoglom/trio-test-harness.

    python3 ci/summary.py RUN_DIR [--comment-note TEXT]

A job summary cannot show the run's screenshots, so it lists the steps and points at report.html.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness.report import FOOTER, Run, STATUS_ICON, VERDICT_LABEL, load_highlights, stage_rows, verdict_of  # noqa: E402


def cell(text: object, limit: int = 200) -> str:
    return " ".join(str(text).split()).replace("|", "\\|").replace("<", "&lt;")[:limit]


def render(run: Run, note: str = "") -> str:
    meta, steps = run.meta, run.steps()
    status = meta.get("status", "running")
    out = [f"## {STATUS_ICON.get(status, '🟡')} {meta.get('title') or meta.get('name')}", "",
           f"- **Status:** {status}" + (f": {meta['summary']}" if meta.get("summary") else "")]
    out += [f"- **{t.get('repo')}:** `{t.get('sha', '?')[:12]}` {t.get('ref', '')}" for t in meta.get("tested", [])]
    if hl := load_highlights(run):
        picks = ", ".join(h["screenshot"].split("/")[-1] for h in hl["highlights"])
        out += ["", f"### Review: {VERDICT_LABEL[verdict_of(run)]}", "", hl["summary"], "",
                f"<sub>Chosen screenshots: {picks}</sub>"]
    agent = run.path / "agent-summary.md"
    if agent.exists() and agent.read_text().strip():
        out += ["", "### Agent findings", "", agent.read_text().strip()]
    if rows := stage_rows(meta):
        out += ["", "### Scripted stages", "", "| Stage | Result | Detail |", "|---|---|---|"]
        out += [f"| {cell(n)} | {r} | {cell(d)} |" for n, r, d in rows]
    if steps:
        out += ["", "<details><summary>All steps</summary>", "", "| # | Time | Step | Note |", "|---|---|---|---|"]
        out += [f"| {i} | {str(s.get('t', ''))[11:19]} | {cell(s.get('action', ''))}{' 📷' if s.get('screenshot') else ''} "
                f"| {cell(s.get('note', ''))} |" for i, s in enumerate(steps, 1)]
        out += ["", "</details>"]
    if note:
        out += ["", f"**PR comment:** {note}"]
    out += ["", "`report.html` (with the screenshots) and `comment.md` are on this page, under Artifacts.", "", FOOTER]
    return "\n".join(out)


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("run_dir", nargs="?", default="")
    p.add_argument("--comment-note", default="")
    a = p.parse_args(argv)
    if not a.run_dir.strip() or not (Path(a.run_dir) / "run.json").exists():
        print("## controlX2 test: no run was created\n\nThe job failed before the test started; see the step logs.")
        return 0
    print(render(Run(Path(a.run_dir)), a.comment_note))
    return 0


if __name__ == "__main__":
    sys.exit(main())
