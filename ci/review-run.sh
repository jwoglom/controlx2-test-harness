#!/bin/bash
# The review of a finished run: a separate Claude pass, with no memory of the test session, reads the run, looks at the
# screenshots and picks the relevant ones. report.html and the PR comment lead with its verdict, prose and picks
# (RUN_DIR/highlights.json; without one they keep their plain layout). Adapted from jwoglom/trio-test-harness.
#
#   RUN_DIR=... [IN_CLAUDE_MODEL=sonnet] [IN_AGENT_INSTRUCTIONS=...] ANTHROPIC_API_KEY=... ci/review-run.sh
set -euo pipefail
cd "$(dirname "$0")/.."
: "${RUN_DIR:?}"
[ -n "${ANTHROPIC_API_KEY:-}" ] || unset ANTHROPIC_API_KEY
[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || unset CLAUDE_CODE_OAUTH_TOKEN
settings="${RUNNER_TEMP:-/tmp}/claude-review-settings.json"
.venv/bin/python ci/claude-sandbox.py "$settings"
prompt=$(.venv/bin/python - "$RUN_DIR" <<'PY'
import os, pathlib, sys
focus = os.environ.get("IN_AGENT_INSTRUCTIONS", "").strip()
text = pathlib.Path("ci/highlights-prompt.md").read_text().replace("{{RUN_DIR}}", sys.argv[1])
print(text.replace("{{FOCUS}}", f"\nFocus from the person who started this run:\n{focus}\n" if focus else ""))
PY
)
claude -p "$prompt" --model "${IN_CLAUDE_MODEL:-sonnet}" --output-format stream-json --verbose \
  --permission-mode dontAsk --permission-prompts none --settings "$settings" \
  --append-system-prompt "$(cat ci/review-limits.md)" --allowedTools Read Glob Grep \
  | python3 ci/agent-stream.py "$RUN_DIR/highlights-raw.md"
python3 ci/highlights.py "$RUN_DIR" "$RUN_DIR/highlights-raw.md"
