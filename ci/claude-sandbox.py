"""Write the Claude Code settings the CI agent runs under (sandbox, permissions, the deadline hook).

    python3 ci/claude-sandbox.py OUT.json

The agent may only run the harness CLI (plus sleep) through Bash; `--permission-mode dontAsk` and
`--permission-prompts none` deny everything else, and the file tools cannot read outside the working directories.
On top of that, the OS sandbox (Seatbelt on macOS, bubblewrap on Linux) confines those commands: no network at all,
writes only into the harness's runs/ and build/ and the temp folders, and the one Unix socket of the harness daemon
(harness/daemon.py). The job starts that daemon outside the sandbox before the agent: it holds the emulators'
connections (adb's server, the simulated pump), which a sandboxed process cannot reach, so the
agent can do exactly what the daemon's allowlist exposes. See https://code.claude.com/docs/en/sandboxing.
Adapted from jwoglom/trio-test-harness.
"""
from __future__ import annotations

import json
import os
import platform
import shlex
import sys
import tempfile
from pathlib import Path

HARNESS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HARNESS))
from harness.daemon import socket_path  # noqa: E402

DEADLINE_HOOK = f"{shlex.quote(sys.executable)} {shlex.quote(str(HARNESS / 'ci' / 'agent-deadline.py'))}"


def temp_dirs() -> list[str]:
    dirs = ["/tmp", tempfile.gettempdir(), os.environ.get("TMPDIR", ""), os.environ.get("RUNNER_TEMP", "")]
    out: list[str] = []
    for d in dirs:
        if d and os.path.isdir(d) and (r := os.path.realpath(d)) not in out:
            out.append(r)
    return out


def interpreter_dirs() -> list[str]:
    """The Python the harness venv runs: `.venv/bin/python` links to an interpreter installed elsewhere (uv puts it
    under the worker's home), which the agent's commands must be able to read, stdlib included. Read only.

    uv links the venv to a minor-version folder (cpython-3.12-…) that is itself a link to the patch release
    (cpython-3.12.14-…), and every link on the way must be readable: so for a uv interpreter, uv's whole python
    folder (only the interpreters uv installed); otherwise the interpreter's own install."""
    py = HARNESS / ".venv" / "bin" / "python"
    if not py.is_symlink():
        return []
    hops = [Path(os.path.join(py.parent, os.readlink(py))), Path(os.path.realpath(py))]
    out: list[str] = []
    for hop in hops:
        root = hop.parent.parent
        if root.parent.name == "python" and root.parent.parent.name == "uv":
            root = root.parent
        if str(root).startswith(str(HARNESS)) or len(root.parts) < 3:
            continue
        if str(root) not in out:
            out.append(str(root))
    return out


CREDENTIALS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


def settings() -> dict:
    network: dict = {"allowedDomains": [], "strictAllowlist": True, "allowUnixSockets": [str(socket_path())]}
    if platform.system() == "Linux":
        # bubblewrap filters Unix sockets with seccomp, all or none; the agent's Bash runs only the harness CLI,
        # which opens no socket but the daemon's.
        network["allowAllUnixSockets"] = True
    return {
        "permissions": {"blockReadsOutsideWorkingDirectories": True,
                        "deny": ["ScheduleWakeup", "Monitor", "CronCreate", "RemoteTrigger", "WebFetch", "WebSearch"]},
        "env": {"BASH_DEFAULT_TIMEOUT_MS": "300000"},
        "hooks": {event: [{"matcher": "*", "hooks": [{"type": "command", "command": DEADLINE_HOOK, "timeout": 10}]}]
                  for event in ("PostToolUse", "PostToolUseFailure")},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,          # a missing sandbox is an error, not an unsandboxed run
            "allowUnsandboxedCommands": False,
            "autoAllowBashIfSandboxed": False,  # --allowedTools stays the gate for what may run
            "excludedCommands": [],
            # Commands inherit Claude Code's environment, and a run's notes and screenshots are public: what a PR's text or
            # screen talks the agent into must not be able to print the key.
            "credentials": {"envVars": [{"name": n, "mode": "deny"} for n in CREDENTIALS]},
            "filesystem": {
                "allowWrite": [str(HARNESS / "runs"), str(HARNESS / "build"), *temp_dirs()],
                "allowRead": [*temp_dirs(), *interpreter_dirs()],
            },
            "network": network,
        },
    }


if __name__ == "__main__":
    Path(sys.argv[1]).write_text(json.dumps(settings(), indent=1) + "\n")
