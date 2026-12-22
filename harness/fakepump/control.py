"""`ch pump`: fetch faketandem, start and stop the fake pump, press its buttons and stage what it holds.

    ch pump fetch [--source]          faketandem: built at the pinned commit, or its release (checksum-checked)
    ch pump start [--scenario S] ...  faketandem, then the bridge on netsim; prints the status
    ch pump stop | status | logs
    ch pump charger                   on the charger's pad: PairStep1, step 0x11
    ch pump double-press              the T button pressed twice: PairStep2, step 0x12 (ready for the code)
    ch pump off-charger               back to DiscoverableOnly, step 0x10
    ch pump state [STATE]             faketandem's pairing state, or set it (NotDiscoverable, DiscoverableOnly, ...)
    ch pump code                      faketandem's six-digit pairing code (made up: 123456 unless changed)
    ch pump show [SECTION]            what the pump holds: basal, bolus, last_bolus, insulin, battery, cgm, alerts, ...
    ch pump set KEY=VALUE ...         stage values (reservoir_units=137 battery_percent=42 cgm_egv=123 ...)
    ch pump do ACTION [KEY=VALUE ...] what a person does on the pump: suspend, resume, bolus/start units=1,
                                      bolus/abort, tempbasal/start percent=50 duration_minutes=30, ...
    ch pump fault KIND [KEY=VALUE..]  radio_off, radio_on, drop_response message=..., disconnect ...; clear
    ch pump requests [-n N]           the last requests the app sent and the pump's answers
    ch pump probe | watch             a Bumble central on the same air: bond and round-trip / print the adverts' steps
    ch pump selftest                  faketandem, the fake pump and the probe on an in-process link (no netsim)

faketandem (github.com/jwoglom/faketandem) is GPL-3.0: the harness builds a pinned commit into build/ (or downloads
a release binary) and runs it as a separate process on 127.0.0.1; no faketandem code is in this repository.
Everything lives in build/fakepump/: the binary, both logs, the bonds, state.json (pids) and bridge.json (the
bridge's own view: advertising, the connection, the last events). Adapted from jwoglom/rockit-test-harness.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from ..config import CONFIG, REPO_ROOT
from ..util import HarnessError, log, port_open, run, which
from . import DISCOVERABLE_ONLY, PAIR_STEP_1, PAIR_STEP_2, PAIRING_STATES, STEP_BYTE, pairing_state

REPO = "jwoglom/faketandem"
# sha256 of the release assets, so a download is checked against what was pinned here, not only against the
# release's own SHA256SUMS. Another CH_FAKETANDEM_VERSION is checked against its SHA256SUMS.
PINNED = {
    "main-20261207-c140cc4": {
        "darwin-arm64": "6140a54931d27370e3d5f7f991d9c45f8a87da442eb56e9610ef226ea5433c03",
        "darwin-amd64": "0a8c477c030dd7b2fdbf73b0d6f97a209d356661aec77f6e8bcbe1503f615682",
        "linux-amd64": "2a3da569608ed76e737f8d21d53e07da448c4bd457ab5dbceef83c5324633c64",
        "linux-arm64": "5ab4d67a3951d2d63dce9d6bef293cb5d252a1b4af4ea4ed50e9e86df6a9b00b",
    },
}
ACTIONS = ("fetch", "start", "stop", "status", "logs", "charger", "double-press", "off-charger", "state", "code",
           "show", "set", "do", "fault", "requests", "probe", "watch", "selftest")
# What a sandboxed agent may use (harness/daemon.py): the pump's buttons and staging, never its processes.
AGENT_ACTIONS = ("status", "charger", "double-press", "off-charger", "state", "code", "show", "set", "do", "fault",
                 "requests")


# ---------------- where things are ----------------

def work_dir() -> Path:
    d = CONFIG.build_dir / "fakepump"
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_path() -> Path:
    return work_dir() / "state.json"


def platform_tag() -> str:
    system = {"Darwin": "darwin", "Linux": "linux"}.get(platform.system())
    machine = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64",
               "amd64": "amd64"}.get(platform.machine().lower())
    if not system or not machine:
        raise HarnessError(f"no faketandem release for {platform.system()} {platform.machine()}: build it "
                           "(ch pump fetch --source) or set CH_FAKETANDEM_BIN")
    return f"{system}-{machine}"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def faketandem_bin(*, fetch: bool = True) -> Path:
    explicit = CONFIG.get("CH_FAKETANDEM_BIN")
    if explicit:
        p = Path(explicit).expanduser()
        if not os.access(p, os.X_OK):
            raise HarnessError(f"CH_FAKETANDEM_BIN={p} is not an executable file")
        return p
    ref, version = CONFIG.get("CH_FAKETANDEM_REF"), CONFIG.get("CH_FAKETANDEM_VERSION")
    p = work_dir() / "bin" / f"faketandem-{ref or version}-{platform_tag()}"
    if p.exists():
        return p
    if not fetch:
        raise HarnessError(f"faketandem {ref or version} is not here yet: ch pump fetch")
    return build_from_source(ref) if ref else download(version)


def version_name() -> str:
    """What `ch pump start` runs, for reports."""
    ref = CONFIG.get("CH_FAKETANDEM_REF")
    return CONFIG.get("CH_FAKETANDEM_BIN") or (f"at {ref[:12]}" if ref else CONFIG.get("CH_FAKETANDEM_VERSION"))


def _get(url: str, timeout: int = 120) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "controlx2-test-harness"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def download(version: str) -> Path:
    tag = platform_tag()
    asset = f"faketandem-{version}-{tag}"
    base = f"https://github.com/{REPO}/releases/download/{version}"
    want = PINNED.get(version, {}).get(tag)
    if want is None:
        sums = _get(f"{base}/SHA256SUMS").decode()
        for line in sums.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].lstrip("*") == asset:
                want = parts[0]
        if want is None:
            raise HarnessError(f"{asset} is not in {version}'s SHA256SUMS")
    log(f"pump: downloading faketandem {version} ({tag}) from github.com/{REPO}")
    data = _get(f"{base}/{asset}")
    got = hashlib.sha256(data).hexdigest()
    if got != want:
        raise HarnessError(f"{asset}: sha256 {got}, expected {want}")
    out = work_dir() / "bin" / asset
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.chmod(0o755)
    os.replace(tmp, out)
    log(f"pump: faketandem at {out} (sha256 {got[:16]}...)")
    return out


def build_from_source(ref: str) -> Path:
    """`go build` of faketandem at a tag, branch or commit, in a scratch checkout under build/ (deleted after)."""
    if not which("go") or not which("git"):
        raise HarnessError("building faketandem needs go and git on PATH")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", ref):
        raise HarnessError(f"not a faketandem ref: {ref!r}")
    name = f"faketandem-{ref}-{platform_tag()}".replace("/", "_")
    src, out = work_dir() / "src", work_dir() / "bin" / name
    shutil.rmtree(src, ignore_errors=True)
    try:
        run(["git", "init", "-q", str(src)])
        run(["git", "-C", str(src), "fetch", "-q", "--depth", "1", f"https://github.com/{REPO}.git", ref], timeout=600)
        run(["git", "-C", str(src), "checkout", "-q", "FETCH_HEAD"])
        out.parent.mkdir(parents=True, exist_ok=True)
        run(["go", "build", "-mod=vendor", "-o", str(out), "."], cwd=src, timeout=1200,
            env={"CGO_ENABLED": "0", "GOFLAGS": "-trimpath"})
    finally:
        shutil.rmtree(src, ignore_errors=True)
    log(f"pump: built faketandem {ref} at {out}")
    return out


# ---------------- processes ----------------

def _alive(pid: int | None, marker: str) -> bool:
    """The pid runs and is ours (its command line names `marker`), so a reused pid is never signalled."""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return True
    return marker in cmd


def load_state() -> dict:
    try:
        return json.loads(state_path().read_text())
    except (OSError, ValueError):
        return {}


def running() -> bool:
    st = load_state()
    return _alive(st.get("faketandem", {}).get("pid"), "faketandem") or \
        _alive(st.get("bridge", {}).get("pid"), "harness.fakepump")


def api():
    from .api import FaketandemAPI
    return FaketandemAPI(f"http://127.0.0.1:{CONFIG.get('CH_FAKETANDEM_API_PORT')}")


def _tail(path: str | Path, n: int = 30) -> str:
    try:
        return "\n".join(Path(path).read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def _kill(pid: int | None, marker: str, what: str) -> None:
    if not _alive(pid, marker):
        return
    log(f"pump: stopping {what} (pid {pid})")
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        os.kill(pid, signal.SIGTERM)
    deadline = time.time() + 8
    while time.time() < deadline and _alive(pid, marker):
        time.sleep(0.2)
    if _alive(pid, marker):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def policy_args(a) -> list[str]:
    """The bridge's options: the command line's, else CH_PUMP_*."""
    out = ["--max-mtu", str(a.max_mtu or CONFIG.get("CH_PUMP_MAX_MTU")),
           "--after-bond-disconnect", a.after_bond_disconnect or CONFIG.get("CH_PUMP_AFTER_BOND_DISCONNECT"),
           "--bonds", a.bonds or CONFIG.get("CH_PUMP_BONDS")]
    if a.name or CONFIG.get("CH_PUMP_NAME"):
        out += ["--name", a.name or CONFIG.get("CH_PUMP_NAME")]
    if a.address or CONFIG.get("CH_PUMP_ADDRESS"):
        out += ["--address", a.address or CONFIG.get("CH_PUMP_ADDRESS")]
    if a.require_encryption or (not a.open_link and CONFIG.bool("CH_PUMP_REQUIRE_ENCRYPTION")):
        out.append("--require-encryption")
    if a.security_request or CONFIG.bool("CH_PUMP_SECURITY_REQUEST"):
        out.append("--security-request")
    return out


def start_faketandem(api_port: int, link_port: int, scenario: str, logfile: Path) -> subprocess.Popen:
    exe = faketandem_bin()
    for port in (api_port, link_port):
        if port_open("127.0.0.1", port):
            raise HarnessError(f"something already listens on 127.0.0.1:{port} (another faketandem?): `ch pump stop`, "
                               "or set CH_FAKETANDEM_API_PORT / CH_FAKETANDEM_VIRTUAL_PORT")
    cmd = [str(exe), "-transport", "virtual", "-virtual-addr", f"127.0.0.1:{link_port}",
           "-api-addr", f"127.0.0.1:{api_port}"]
    if scenario:
        cmd += ["-scenario", scenario]
    log("$ " + " ".join(cmd))
    with open(logfile, "ab") as fh:
        proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True, cwd=str(work_dir()))
    from .api import FaketandemAPI
    probe = FaketandemAPI(f"http://127.0.0.1:{api_port}", timeout=1.0)
    deadline = time.time() + 30
    while time.time() < deadline:
        if proc.poll() is not None:
            raise HarnessError(f"faketandem exited ({proc.returncode}):\n{_tail(logfile)}")
        if probe.up() and port_open("127.0.0.1", link_port):
            return proc
        time.sleep(0.2)
    _kill(proc.pid, "faketandem", "faketandem")
    raise HarnessError(f"faketandem did not answer in 30 s:\n{_tail(logfile)}")


def start(a) -> dict:
    if running():
        log("pump: already running (ch pump stop first to change how it runs)")
        return status()
    from . import radio
    w = work_dir()
    api_port, link_port = int(CONFIG.get("CH_FAKETANDEM_API_PORT")), int(CONFIG.get("CH_FAKETANDEM_VIRTUAL_PORT"))
    transport = radio.resolve(a.transport or CONFIG.get("CH_PUMP_TRANSPORT"), "fake-mobi")
    first = pairing_state(a.pairing_state or CONFIG.get("CH_PUMP_PAIRING_STATE"))
    keystore = w / "bonds.json"
    if not a.keep_bonds:
        keystore.unlink(missing_ok=True)
    for f in ("bridge.json",):
        (w / f).unlink(missing_ok=True)
    ft_log, br_log = w / "faketandem.log", w / "bridge.log"
    ft = start_faketandem(api_port, link_port, a.scenario or "", ft_log)
    st = {"started": time.time(), "faketandem": {"pid": ft.pid, "bin": str(faketandem_bin(fetch=False)),
                                                 "version": version_name(),
                                                 "api": f"http://127.0.0.1:{api_port}",
                                                 "link": f"127.0.0.1:{link_port}", "log": str(ft_log),
                                                 "scenario": a.scenario or ""}}
    state_path().write_text(json.dumps(st, indent=1))
    try:
        api().set_pairing_state(first)
        cmd = [sys.executable, "-m", "harness.fakepump", "serve", "--transport", transport,
               "--link", f"127.0.0.1:{link_port}", "--api", f"http://127.0.0.1:{api_port}",
               "--status", str(w / "bridge.json"), "--keystore", str(keystore)] + policy_args(a)
        log("$ " + " ".join(cmd))
        with open(br_log, "ab") as fh:
            br = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                  start_new_session=True, cwd=str(REPO_ROOT))
        st["bridge"] = {"pid": br.pid, "transport": transport, "log": str(br_log), "status": str(w / "bridge.json"),
                        "keystore": str(keystore)}
        state_path().write_text(json.dumps(st, indent=1))
        deadline = time.time() + 40
        while time.time() < deadline:
            if br.poll() is not None:
                raise HarnessError(f"the bridge exited ({br.returncode}):\n{_tail(br_log)}")
            if bridge_status().get("ready"):
                break
            time.sleep(0.25)
        else:
            raise HarnessError(f"the bridge was not advertising in 40 s:\n{_tail(br_log)}")
    except Exception:
        stop()
        raise
    log(f"pump: up on {transport}: {bridge_status().get('name')} at step {bridge_status().get('step')}")
    return status()


def stop() -> None:
    st = load_state()
    _kill(st.get("bridge", {}).get("pid"), "harness.fakepump", "the bridge")
    _kill(st.get("faketandem", {}).get("pid"), "faketandem", "faketandem")
    if st:
        st["stopped"] = time.time()
        state_path().write_text(json.dumps(st, indent=1))


def bridge_status() -> dict:
    try:
        return json.loads((work_dir() / "bridge.json").read_text())
    except (OSError, ValueError):
        return {}


def status(events: int = 8) -> dict:
    st = load_state()
    ft, br = st.get("faketandem", {}), st.get("bridge", {})
    out = {"running": running(),
           "faketandem": {**ft, "alive": _alive(ft.get("pid"), "faketandem")},
           "bridge": {**br, "alive": _alive(br.get("pid"), "harness.fakepump")}}
    b = bridge_status()
    if b:
        b["events"] = b.get("events", [])[-events:]
        out["radio"] = b
    if out["faketandem"]["alive"]:
        try:
            s = api().state()
            out["pump"] = {"auth": {k: v for k, v in s.get("auth", {}).items() if k != "pairing_code"},
                           "connection": s.get("connection", {})}
        except Exception as e:                                   # noqa: BLE001 - status reports, never raises
            out["pump"] = {"error": str(e)[:200]}
    return out


# ---------------- the command ----------------

def add_arguments(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("action", choices=ACTIONS)
    sp.add_argument("value", nargs="?", help="state: the pairing state to set (" + ", ".join(PAIRING_STATES) + ")")
    sp.add_argument("more", nargs="*", help="set, do, fault: KEY=VALUE ...")
    g = sp.add_argument_group("start")
    g.add_argument("--scenario", default="", help="faketandem's -scenario: a preset (e.g. day-of-use) or a JSON file")
    g.add_argument("--pairing-state", default="", help="the state to start in (default CH_PUMP_PAIRING_STATE, "
                                                      "DiscoverableOnly: step 0x10)")
    g.add_argument("--transport", default="", help="the air (default CH_PUMP_TRANSPORT, android-netsim); "
                                                   "android-netsim[:localhost:PORT][,instance=N][,name=CHIP]")
    g.add_argument("--keep-bonds", action="store_true", help="keep the bonds from the last run (default: a new pump)")
    g.add_argument("--name", default="", help="the advertised name (default faketandem's, Tandem Mobi 123)")
    g.add_argument("--address", default="", help="a static random address (default: made from the name)")
    g.add_argument("--max-mtu", type=int, default=0, help="the largest ATT MTU offered (default CH_PUMP_MAX_MTU, 517)")
    g.add_argument("--after-bond-disconnect", default="", choices=("",) + ("keep",) + PAIRING_STATES,
                   help="when a central that bonded disconnects: keep the state (faketandem's own behaviour, the "
                        "default) or go to this one")
    g.add_argument("--bonds", default="", choices=("", "one", "many"), help="one (a new bond replaces the last, as a "
                                                                           "Mobi keeps one; default) or many")
    g.add_argument("--require-encryption", action="store_true", help="the pump service needs an encrypted link")
    g.add_argument("--open-link", action="store_true", help="the pump service takes an unencrypted link")
    g.add_argument("--security-request", action="store_true", help="ask each new central to pair")
    g = sp.add_argument_group("fetch")
    g.add_argument("--source", action="store_true", help="go build the pinned tag instead of downloading it")
    g = sp.add_argument_group("probe, watch, selftest")
    g.add_argument("--flow", choices=("rebond", "simple", "open"), default="rebond",
                   help="rebond: bond, disconnect, reconnect, then the exchange; simple: on one link; "
                        "open: no bond")
    g.add_argument("--step", default="0x12", help="the advertised step to wait for (0x10, 0x11, 0x12, any)")
    g.add_argument("--mtu", type=int, default=None, help="ask for this ATT MTU first")
    g.add_argument("--legacy", action="store_true", help="bond with LE legacy pairing")
    g.add_argument("--timeout", type=float, default=30.0)
    g.add_argument("--seconds", type=float, default=10.0, help="watch: how long to scan")
    sp.add_argument("-n", "--lines", type=int, default=40, help="logs: lines of each")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def key_values(words) -> dict:
    """KEY=VALUE words as a JSON object: numbers and true/false as such, the rest strings."""
    out: dict = {}
    for w in words:
        k, eq, v = (w or "").partition("=")
        if not eq or not k:
            raise HarnessError(f"expected KEY=VALUE, got {w!r}")
        try:
            out[k] = json.loads(v)
        except ValueError:
            out[k] = v
    return out


def entry_line(e: dict) -> str:
    fields = e.get("fields") or e.get("cargo") or {}
    return " ".join(str(x) for x in (e.get("seq", ""), e.get("kind", ""), e.get("message", ""),
                                      json.dumps(fields) if fields else "", e.get("note", "")) if x != "")


def _set(state: str) -> None:
    now = api().set_pairing_state(state)
    print(json.dumps({"pairing_state": now, "step": f"0x{STEP_BYTE[now]:02x}"}))


def command(a) -> int:
    from . import __main__ as entry
    act = a.action
    if act == "fetch":
        print(build_from_source(CONFIG.get("CH_FAKETANDEM_REF") or CONFIG.get("CH_FAKETANDEM_VERSION")) if a.source else faketandem_bin())
    elif act == "start":
        print(json.dumps(start(a), indent=1))
    elif act == "stop":
        stop()
    elif act == "status":
        print(json.dumps(status(), indent=1))
    elif act == "logs":
        st = load_state()
        for what in ("faketandem", "bridge"):
            f = st.get(what, {}).get("log")
            print(f"==> {what}: {f}\n{_tail(f, a.lines) if f else '(not started)'}")
    elif act == "charger":
        _set(PAIR_STEP_1)
    elif act == "double-press":
        _set(PAIR_STEP_2)
    elif act == "off-charger":
        _set(DISCOVERABLE_ONLY)
    elif act == "state":
        if a.value:
            _set(pairing_state(a.value))
        else:
            now = api().pairing_state()
            print(json.dumps({"pairing_state": now, "step": f"0x{STEP_BYTE.get(now, 0x10):02x}"}))
    elif act == "code":
        print(api().pairing_code())
    elif act == "show":
        st = api().state()
        print(json.dumps(st.get(a.value) if a.value else {k: v for k, v in st.items() if k != "auth"}, indent=1))
    elif act == "set":
        api().put_state(key_values([a.value, *a.more]))
    elif act == "do":
        if not a.value:
            raise HarnessError("pump do ACTION [KEY=VALUE ...], e.g. pump do suspend reason=user")
        api().act(a.value, key_values(a.more))
    elif act == "fault":
        print(json.dumps(api().clear_faults() if a.value == "clear" else
                         api().fault(a.value or "", **key_values(a.more)) if a.value else api().faults(), indent=1))
    elif act == "requests":
        for e in api().log().get("entries", [])[-a.lines:]:
            print(entry_line(e))
    elif act in ("probe", "watch"):
        from . import radio
        spec = radio.resolve(a.transport or CONFIG.get("CH_PUMP_TRANSPORT"), "ch-probe")
        argv = [act, "--transport", spec]
        if act == "watch":
            argv += ["--seconds", str(a.seconds)]
        else:
            argv += _probe_args(a)
        return entry.main(argv)
    elif act == "selftest":
        return selftest(a)
    return 0


def _probe_args(a) -> list[str]:
    out = ["--flow", a.flow, "--step", a.step, "--timeout", str(a.timeout)]
    if a.mtu:
        out += ["--mtu", str(a.mtu)]
    if a.legacy:
        out.append("--legacy")
    return out


def selftest(a) -> int:
    """A private faketandem on free ports, then the fake Mobi and the probe on one in-process link."""
    from . import __main__ as entry
    w = work_dir() / "selftest"
    w.mkdir(parents=True, exist_ok=True)
    api_port, link_port = _free_port(), _free_port()
    ft = start_faketandem(api_port, link_port, a.scenario or "", w / "faketandem.log")
    try:
        from .api import FaketandemAPI
        want = {"0x10": DISCOVERABLE_ONLY, "0x11": PAIR_STEP_1, "0x12": PAIR_STEP_2}.get(a.step, PAIR_STEP_2)
        FaketandemAPI(f"http://127.0.0.1:{api_port}").set_pairing_state(want)
        argv = ["local", "--link", f"127.0.0.1:{link_port}", "--api", f"http://127.0.0.1:{api_port}",
                "--status", str(w / "bridge.json")] + policy_args(a) + _probe_args(a)
        return entry.main(argv)
    finally:
        _kill(ft.pid, "faketandem", "faketandem")
