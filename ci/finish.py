"""Close a run: put the scripted and the agentic results together, then write the report and osaid-review-result.

    python3 ci/finish.py RUN_DIR OUT_DIR [--agent ran|skipped|missing] [--run-url URL]

    the harness's own setup failed    inconclusive: nothing was learned about controlX2
    a scripted stage failed           broken, whatever the agent said
    the agent gave a verdict          the agent's, the scripted stages having passed
    the agent was not asked for       works, on the scripted stages alone (and the summary says so)
    asked for, but no verdict         inconclusive

The comment's and the result's verdict is then the separate review's (ci/review-run.sh), where there is one and no
scripted stage failed (harness/report.py verdict_of).

With an empty RUN_DIR (the job failed before a run began, e.g. the build) it still writes an inconclusive result, so
that the review site shows why instead of nothing.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from harness.report import FOOTER, Run, result_doc, write_result  # noqa: E402

NO_RUN = ("The test did not start: the job failed before the phone emulator was up (a build error, an invalid input "
          "or a missing tool). Nothing was tested; see the job's log.")


def combine(scripted: dict, status: str, summary: str, agent: str) -> tuple[str, str]:
    """(status, summary) of the whole run. `status` and `summary` are run.json's, the agent's once it finished."""
    if scripted.get("status") == "error":
        return "error", scripted.get("summary", "")
    base = scripted.get("summary", "")
    if agent == "skipped":
        done, tail = scripted.get("status") or "partial", "The agentic test was not asked for."
    elif agent == "missing":
        done, tail = "partial", "The agentic test did not run: this repository has no Claude credential."
    elif status in ("passed", "failed", "partial"):
        done, tail = status, summary
    else:
        done, tail = "partial", "The agentic test gave no verdict (it failed or ran out of time)."
    if scripted.get("status") == "failed":
        done = "failed"
    return done, " ".join(x for x in (base, tail) if x)


def write_no_run(out_dir: Path, run_url: str) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = result_doc("inconclusive", NO_RUN, [])
    del doc["report"]
    (out_dir / "result.json").write_text(json.dumps(doc, indent=2) + "\n")
    lines = ["### 🟡 controlX2 test run: inconclusive", "", *([f"- Run: {run_url}", ""] if run_url else []), NO_RUN, "", FOOTER]
    (out_dir / "comment.md").write_text("\n".join(lines) + "\n")
    print(f"wrote {out_dir / 'result.json'} (inconclusive: no run)")


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("run_dir")
    p.add_argument("out_dir")
    p.add_argument("--agent", choices=("ran", "skipped", "missing"), default="skipped")
    p.add_argument("--run-url", default="")
    a = p.parse_args(argv)
    if not a.run_dir.strip() or not (Path(a.run_dir) / "run.json").exists():
        write_no_run(Path(a.out_dir), a.run_url)
        return 0
    r = Run(Path(a.run_dir))
    meta = r.meta
    status, summary = combine(meta.get("scripted") or {}, meta.get("status", "running"), meta.get("summary", ""), a.agent)
    r.finish(status, summary)
    write_result(r, Path(a.out_dir), run_url=a.run_url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
