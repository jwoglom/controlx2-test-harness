"""The harness daemon: a sandboxed agent drives the emulators through it.

In CI the agent's commands run in Claude Code's sandbox (ci/claude-sandbox.py): no network, so it cannot reach
adb's server (TCP 5037) or the fake pump. The job starts this daemon
outside the sandbox first; with CH_VIA_DAEMON=1 (set for the agent) the CLI sends the driving commands (FORWARD)
here over a Unix socket and prints the answer. Everything else the agent may run (`run note`, `report html`,
`wait`) stays in the sandbox (LOCAL), and every other command is refused there: nothing started in the sandbox could
replace what the job started outside it. The daemon checks the same list again before it runs anything.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from .config import REPO_ROOT
from .fakepump.control import AGENT_ACTIONS
from .util import HarnessError, log

FORWARD = {"shot", "tap", "tap-text", "swipe", "scroll", "type", "key", "home", "tree", "find", "ocr", "wait-text"}
FORWARD_ACTIONS = {"android": {"status", "launch", "logcat", "reboot"}, "radio": {"status", "scan"},
                   "app": {"api", "reinstall"}, "pump": set(AGENT_ACTIONS)}
LOCAL = {"run", "report", "wait"}
PASS_ENV = ("CH_RUN", "CH_TARGET", "CH_AGENT_DEADLINE")
MAX_MSG = 4 * 1024 * 1024


def socket_path() -> Path:
    """Short (macOS caps a socket path at 104 bytes; a runner's checkout path alone is near that), one per checkout,
    under the resolved /tmp, which the sandbox's Unix-socket allowance names."""
    tag = hashlib.sha1(str(REPO_ROOT).encode()).hexdigest()[:10]
    return Path(os.path.realpath("/tmp")) / f"ch-{tag}" / "daemon.sock"


def _command(argv: list[str]) -> tuple[str, str]:
    """(command, action) of an argv, skipping the global options wherever they are."""
    words, skip = [], False
    for a in argv:
        if skip:
            skip = False
            continue
        if a in ("--target", "--run"):
            skip = True
            continue
        if a.startswith("-"):
            continue
        words.append(a)
    return (words[0] if words else "", words[1] if len(words) > 1 else "")


def allowed(argv: list[str]) -> bool:
    cmd, action = _command(argv)
    return cmd in FORWARD or action in FORWARD_ACTIONS.get(cmd, set())


def should_forward(argv: list[str]) -> bool:
    if os.environ.get("CH_VIA_DAEMON") != "1":
        return False
    cmd, _ = _command(argv)
    if cmd in LOCAL or not argv or argv[0] in ("-h", "--help") or "--help" in argv or "-h" in argv:
        return False
    return True


def forward(argv: list[str]) -> int:
    if not allowed(argv):
        cmd, action = _command(argv)
        print(f"ch: `{cmd} {action}`".rstrip() + " is not available to the agent: the job manages the emulators and "
              "builds outside the sandbox. Record what you needed with `run note`.", file=sys.stderr)
        return 2
    req = {"argv": argv, "env": {k: os.environ[k] for k in PASS_ENV if k in os.environ}}
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(socket_path()))
    except OSError as e:
        print(f"ch: the harness daemon is not reachable ({e}); the job starts it before the agent", file=sys.stderr)
        return 2
    with s:
        s.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    try:
        resp = json.loads(buf or b"{}")
    except ValueError:
        print("ch: the daemon's answer was cut short", file=sys.stderr)
        return 2
    sys.stdout.write(resp.get("stdout", ""))
    sys.stderr.write(resp.get("stderr", ""))
    return int(resp.get("code", 2))


def _handle(req: dict) -> dict:
    argv = [str(a) for a in req.get("argv", [])]
    if not allowed(argv):
        return {"code": 2, "stdout": "", "stderr": "ch daemon: refused\n"}
    from . import cli
    out, err = io.StringIO(), io.StringIO()
    saved = {k: os.environ.get(k) for k in PASS_ENV}
    try:
        for k in PASS_ENV:
            os.environ.pop(k, None)
        os.environ.update({k: str(v) for k, v in (req.get("env") or {}).items() if k in PASS_ENV})
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as e:                          # argparse's errors and --help
                code = e.code if isinstance(e.code, int) else 2
            except Exception as e:                           # one bad command must not end the daemon
                print(f"ch daemon: {type(e).__name__}: {e}", file=sys.stderr)
                code = 2
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return {"code": code, "stdout": out.getvalue()[-MAX_MSG:], "stderr": err.getvalue()[-MAX_MSG:]}


def serve() -> None:
    os.environ.pop("CH_VIA_DAEMON", None)
    path = socket_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(path))
    os.chmod(path, 0o600)
    srv.listen(4)
    (path.parent / "daemon.pid").write_text(str(os.getpid()))
    log(f"daemon: serving on {path}")
    while True:
        conn, _ = srv.accept()
        with conn:
            buf = b""
            while not buf.endswith(b"\n") and len(buf) < MAX_MSG:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            try:
                req = json.loads(buf)
            except ValueError:
                continue
            if req.get("op") == "stop":
                conn.sendall(b'{"code": 0}\n')
                break
            resp = _handle(req)
            try:
                conn.sendall(json.dumps(resp).encode() + b"\n")
            except OSError:
                pass
    srv.close()
    path.unlink(missing_ok=True)


def status() -> dict:
    path = socket_path()
    pidf = path.parent / "daemon.pid"
    pid = int(pidf.read_text()) if pidf.exists() else 0
    alive = False
    if pid:
        try:
            os.kill(pid, 0)
            alive = True
        except OSError:
            pass
    return {"socket": str(path), "pid": pid, "running": alive and path.exists()}


def start() -> None:
    if status()["running"]:
        log("daemon: already running")
        return
    logf = REPO_ROOT / "build" / "daemon.log"
    logf.parent.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if k != "CH_VIA_DAEMON"}
    with open(logf, "ab") as fh:
        subprocess.Popen([sys.executable, "-m", "harness.cli", "daemon", "serve"], cwd=str(REPO_ROOT), stdout=fh,
                         stderr=subprocess.STDOUT, env=env, start_new_session=True)
    for _ in range(100):
        if status()["running"]:
            log(f"daemon: started ({socket_path()})")
            return
        time.sleep(0.1)
    raise HarnessError(f"the daemon did not start; see {logf}")


def stop() -> None:
    path = socket_path()
    if not path.exists():
        return
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(path))
        s.sendall(b'{"op": "stop"}\n')
        s.recv(64)
        s.close()
    except OSError:
        pid = status()["pid"]
        if pid:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
    path.unlink(missing_ok=True)
