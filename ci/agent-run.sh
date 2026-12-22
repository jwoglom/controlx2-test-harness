#!/bin/bash
# The agentic test of a job, after `ch e2e --keep` left controlX2 running and paired with the simulated pump.
#
#   RUN_DIR=... IN_AGENT_MINUTES=20 IN_CLAUDE_MODEL=sonnet [IN_AGENT_INSTRUCTIONS=...] ANTHROPIC_API_KEY=... \
#     ci/agent-run.sh                            (or CLAUDE_CODE_OAUTH_TOKEN=...)
#
# Bash may run only the harness CLI and sleep (dontAsk denies the rest), those commands run in Claude Code's OS
# sandbox with no network (ci/claude-sandbox.py), and they reach the emulator and the pump only through the harness
# daemon started here, outside the sandbox (harness/daemon.py). No GitHub token is in this environment. The agent's
# final answer goes to RUN_DIR/agent-summary.md. Adapted from jwoglom/trio-test-harness.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${RUN_DIR:?}"
# An empty variable is not "unset" to Claude Code: pass on only the credential that is there.
[ -n "${ANTHROPIC_API_KEY:-}" ] || unset ANTHROPIC_API_KEY
[ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] || unset CLAUDE_CODE_OAUTH_TOKEN
minutes=${IN_AGENT_MINUTES:-20}
grace=${AGENT_GRACE_MINUTES:-4}
prompt=$(MINUTES="$minutes" .venv/bin/python ci/agent-prompt.py "$RUN_DIR")
settings="${RUNNER_TEMP:-/tmp}/claude-settings.json"
.venv/bin/python ci/claude-sandbox.py "$settings"
.venv/bin/python - "$RUN_DIR" <<'PY'
import sys
from harness.report import Run
Run(sys.argv[1]).update_meta(status="running", summary="")   # the scripted result is kept under "scripted"
PY
env -u ANTHROPIC_API_KEY -u CLAUDE_CODE_OAUTH_TOKEN ./bin/ch daemon start
trap './bin/ch daemon stop >/dev/null 2>&1 || true' EXIT
start=$(date +%s)
deadline=$(( start + minutes * 60 ))
stop=$(( deadline + grace * 60 ))
rc=0
CH_VIA_DAEMON=1 CH_RUN="$RUN_DIR" CH_AGENT_DEADLINE=$deadline CH_AGENT_STOP=$stop \
  perl -e 'alarm shift; exec @ARGV or die "exec: $!"' "$(( stop - start ))" \
  claude -p "$prompt" --model "${IN_CLAUDE_MODEL:-sonnet}" --output-format stream-json --verbose \
    --permission-mode dontAsk --permission-prompts none --settings "$settings" \
    --append-system-prompt "$(cat ci/agent-limits.md)" \
    --allowedTools "Bash(./bin/ch:*)" "Bash(sleep:*)" Read Glob Grep \
  | python3 ci/agent-stream.py "$RUN_DIR/agent-summary.md" || rc=$?
end=$(date +%s)
if [ "$rc" -eq 2 ]; then
  echo "::error title=Claude usage limit::the Claude account's usage limit was hit, so the agent tested nothing"
elif [ "$rc" -ne 0 ] && [ "$end" -ge "$stop" ]; then
  echo "::warning title=Agent ran out of time::still working ${grace} min after its ${minutes} min, so it was stopped without a final answer"
elif [ "$rc" -ne 0 ]; then
  echo "::warning title=Agent failed::the Claude session ended with an error; see this step's log"
fi
exit $rc
