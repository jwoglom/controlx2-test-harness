"""The virtual Bluetooth radio: netsim, the Android emulator's own, as one air for the emulated phone and any Bumble
device (the fake pump, a scanner, a test central). Adapted from jwoglom/rockit-test-harness.

    ch radio start | stop [--force] | status | scan [--seconds S] | gatt ADDRESS

netsimd (the Android SDK's emulator/netsimd) gives each device on it a virtual controller (Root Canal) and carries
LE traffic between them. Devices join it two ways:

    the Android emulator   `ch android boot` points it at the radio (-packet-streamer-endpoint); on its own it
                           joins the netsimd it finds running (the gRPC port in netsim.ini), else starts its own
    Bumble                 the transport android-netsim:127.0.0.1:<gRPC port>,name=<name> (`ch radio status` prints it)

netsimd exits when its last device leaves. From `ch radio start` to `ch radio stop` the harness keeps a device of its
own on it (`ch-radio`, a Bumble host that only connects and never transmits), so the air outlives a pump restart.
After `ch radio stop` a netsimd the Android emulator still uses stays up for it and ends when it leaves (`--force`
ends one the harness started at once).

netsimd binds 127.0.0.1 only, and nothing here reaches a real Bluetooth controller.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from .config import CONFIG, REPO_ROOT
from .util import HarnessError, log, port_open, tmp_path, which

ANCHOR_NAME = "ch-radio"
START_TIMEOUT = 30.0
ANCHOR_READY = "ch-radio anchor: on the air"
PERIPHERAL_READY = "ch-radio peripheral: advertising as"
PERIPHERAL_READ = "ch-radio peripheral: read by"
# The selftest's peripheral: made-up UUIDs and value, no real accessory's.
EXAMPLE_SERVICE = "8e3b0000-7a1c-4c6e-9f0a-52f0d00d0001"
EXAMPLE_CHARACTERISTIC = "8e3b0001-7a1c-4c6e-9f0a-52f0d00d0001"
EXAMPLE_VALUE = b"ch-radio example"
os.environ.setdefault("GRPC_VERBOSITY", "ERROR")         # gRPC's fork notices on every subprocess otherwise


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:                                                     # reap it if it is our child and exited
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except (ChildProcessError, OSError):
        pass
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _terminate(pid: int | None, wait: float = 5.0) -> bool:
    """SIGTERM a process group the harness started (or the process), SIGKILL after `wait`; whether it is gone."""
    if not _pid_alive(pid):
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except OSError:
            try:
                os.kill(pid, sig)
            except OSError:
                return True
        deadline = time.time() + wait
        while time.time() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.1)
    return not _pid_alive(pid)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def instance() -> int:
    """The netsimd instance the harness's radio is (CH_RADIO_INSTANCE): 0 is the default one, the one an Android
    emulator started on its own joins; 2 or more is a netsimd of the harness's own, apart from other users'."""
    n = CONFIG.int("CH_RADIO_INSTANCE")
    if n == 1 or n < 0:
        raise HarnessError(f"CH_RADIO_INSTANCE={n}: 0 (the default instance) or 2 and up")
    return n


def ini_file() -> Path:
    """Where netsimd publishes its gRPC port (netsim.ini, or netsim_N.ini for instance N), as netsim and Bumble look
    for it."""
    if sys.platform == "darwin":
        d = os.environ.get("TMPDIR") or str(Path.home() / "Library/Caches/TemporaryItems")
    else:
        d = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("TMPDIR") or "/tmp"
    n = instance()
    return Path(d) / (f"netsim_{n}.ini" if n else "netsim.ini")


def published_grpc_port() -> int:
    try:
        text = ini_file().read_text()
    except OSError:
        return 0
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "grpc.port" and value.strip().isdigit():
            return int(value.strip())
    return 0


def bumble_transport(grpc_port: int, name: str) -> str:
    """Bumble's transport spec for a device called `name` on the netsimd answering at `grpc_port`."""
    return f"android-netsim:127.0.0.1:{grpc_port},name={name}"


def _netsimd_processes() -> list[tuple[int, str]]:
    cp = subprocess.run(["ps", "-axo", "pid=,args="], capture_output=True, text=True, check=False)
    found = []
    for line in cp.stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        if pid.isdigit() and re.search(r"(^|/)netsimd( |$)", args.strip()):
            found.append((int(pid), args.strip()))
    return found


def _listener_pid(port: int) -> int:
    if not which("lsof"):
        return 0
    cp = subprocess.run(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True,
                        check=False)
    pids = [int(p) for p in cp.stdout.split() if p.isdigit()]
    return pids[0] if pids else 0


def hci_port_of(args: str) -> int:
    """The --hci-port of a netsimd command line, 0 without one."""
    m = re.search(r"--hci-port[= ](\d+)", args)
    return int(m.group(1)) if m else 0


def devices_from_log(text: str) -> list[str]:
    """The devices on a netsimd from its log (DeviceAdded/DeviceRemoved events), in the order they came."""
    on: dict[str, str] = {}
    for m in re.finditer(r"Device(Added|Removed)\(Device\w+ \{ id: (\d+), name: \"([^\"]*)\"", text):
        if m.group(1) == "Added":
            on[m.group(2)] = m.group(3)
        else:
            on.pop(m.group(2), None)
    return list(on.values())


def _wait_line(path: Path, line: str, proc: subprocess.Popen, timeout: float, what: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = path.read_text(errors="replace") if path.exists() else ""
        if line in text:
            return
        if proc.poll() is not None:
            raise HarnessError(f"{what} exited ({proc.returncode}): {text[-1500:]}")
        time.sleep(0.2)
    raise HarnessError(f"{what} did not come up in {timeout:.0f} s: see {path}")


class Radio:
    def __init__(self):
        self.state_path = tmp_path("radio.json")
        self.work = CONFIG.build_dir / "radio"

    # ---------- where things are ----------
    def netsimd_bin(self) -> str:
        explicit = CONFIG.get("CH_NETSIMD")
        if explicit:
            return explicit
        cand = CONFIG.path("ANDROID_HOME") / "emulator" / "netsimd"
        if cand.exists():
            return str(cand)
        found = which("netsimd")
        if found:
            return found
        raise HarnessError(f"no netsimd at {cand}: it comes with the Android emulator (`ch android setup`, or "
                           "`sdkmanager --install emulator`); or set CH_NETSIMD")

    def state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, st: dict) -> None:
        self.state_path.write_text(json.dumps(st))

    def grpc_port(self) -> int:
        """The gRPC port of the netsimd running here, 0 when none answers."""
        port = published_grpc_port()
        return port if port and port_open("127.0.0.1", port, timeout=1) else 0

    def running(self) -> bool:
        return bool(self.grpc_port())

    # ---------- lifecycle ----------
    def start(self) -> dict:
        """netsimd up (the one running, or a new one with an HCI socket server) with the harness's device on it.
        Idempotent."""
        st = self.state()
        grpc = self.grpc_port()
        if not grpc:
            st = self._launch()
        elif not (st.get("grpc_port") == grpc and _pid_alive(st.get("netsimd_pid"))):
            st = self._adopt(grpc)
        if not _pid_alive(st.get("anchor_pid")):
            st["anchor_pid"] = self._start_anchor(st["grpc_port"])
        self._save(st)
        return self.status()

    def _launch(self) -> dict:
        exe = self.netsimd_bin()
        # A netsimd killed outright leaves its netsim.ini behind, and a new one would take it for a running one.
        ini_file().unlink(missing_ok=True)
        hci = CONFIG.int("CH_RADIO_HCI_PORT") or free_port()
        self.work.mkdir(parents=True, exist_ok=True)
        nlog = self.work / "netsimd.log"
        args = [exe, "--hci-port", str(hci), "--logtostderr"]
        if instance():
            args += ["--instance", str(instance())]
        log("$ " + " ".join(args))
        with open(nlog, "wb") as fh:
            proc = subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        deadline = time.time() + START_TIMEOUT
        while time.time() < deadline:
            if proc.poll() is not None:
                raise HarnessError(f"netsimd exited ({proc.returncode}): {nlog.read_text(errors='replace')[-1500:]}")
            grpc = self.grpc_port()
            # Never probe the HCI socket: each connection to it is a device, and its leaving shuts netsimd down.
            if grpc and f"listening on: {hci}" in nlog.read_text(errors="replace"):
                log(f"radio: netsimd up (pid {proc.pid}, instance {instance() or 'default'}): gRPC "
                    f"127.0.0.1:{grpc}, HCI socket 127.0.0.1:{hci}")
                return {"owner": "harness", "netsimd_pid": proc.pid, "grpc_port": grpc, "hci_port": hci,
                        "instance": instance(), "netsimd_log": str(nlog), "started": time.time()}
            time.sleep(0.3)
        _terminate(proc.pid)
        raise HarnessError(f"netsimd did not publish its gRPC port ({ini_file()}) in {START_TIMEOUT:.0f} s: see {nlog}")

    def _adopt(self, grpc: int) -> dict:
        """A netsimd someone else started (the Android emulator, another checkout): join it as it is."""
        procs = _netsimd_processes()
        pid = _listener_pid(grpc) or (procs[0][0] if procs else 0)
        args = next((a for p, a in procs if p == pid), "")
        hci = hci_port_of(args)
        log(f"radio: joining the running netsimd (pid {pid or '?'}, gRPC 127.0.0.1:{grpc}"
            + (f", HCI socket 127.0.0.1:{hci})" if hci else ")"))
        return {"owner": "shared", "netsimd_pid": pid, "grpc_port": grpc, "hci_port": hci, "started": time.time()}

    def _helper(self, args: list[str], logname: str, ready: str, what: str) -> int:
        """Start `python -m harness.radio ARGS` in the background; its pid once it printed `ready`."""
        self.work.mkdir(parents=True, exist_ok=True)
        hlog = self.work / logname
        with open(hlog, "wb") as fh:
            proc = subprocess.Popen([sys.executable, "-m", "harness.radio", *args], cwd=str(REPO_ROOT), stdout=fh,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
                                    env={**os.environ, "PYTHONPATH": str(REPO_ROOT)})
        try:
            _wait_line(hlog, ready, proc, 20, what)
        except HarnessError:
            _terminate(proc.pid)
            raise
        return proc.pid

    def _start_anchor(self, grpc: int) -> int:
        pid = self._helper(["anchor", bumble_transport(grpc, ANCHOR_NAME)], "anchor.log", ANCHOR_READY,
                           "the radio's own device (ch-radio)")
        log(f"radio: {ANCHOR_NAME} on the air (pid {pid})")
        return pid

    def stop(self, *, force: bool = False) -> dict:
        st = self.state()
        _terminate(st.get("anchor_pid"))
        st.pop("anchor_pid", None)
        pid = st.get("netsimd_pid") if st.get("owner") == "harness" else None
        note = ""
        if _pid_alive(pid):
            deadline = time.time() + 5                          # it ends by itself once its last device has left
            while _pid_alive(pid) and time.time() < deadline:
                time.sleep(0.2)
            if _pid_alive(pid) and force:
                _terminate(pid)
                if not self.grpc_port():
                    ini_file().unlink(missing_ok=True)
            if _pid_alive(pid):
                on = self.devices()
                note = (f"netsimd (pid {pid}) still has {', '.join(on) if on else 'devices'} on it and ends when they "
                        "leave; `ch radio stop --force` ends it now")
        if _pid_alive(pid):
            self._save(st)
        else:
            self.state_path.unlink(missing_ok=True)
        if note:
            log(f"radio: {note}")
        return {"stopped": not _pid_alive(pid), "note": note}

    # ---------- what is on it ----------
    def devices(self) -> list[str]:
        """The devices on a netsimd the harness started, from its log; [] for one someone else started."""
        st = self.state()
        if st.get("owner") != "harness" or not st.get("netsimd_log"):
            return []
        try:
            return devices_from_log(Path(st["netsimd_log"]).read_text(errors="replace"))
        except OSError:
            return []

    def status(self) -> dict:
        st = self.state()
        grpc = self.grpc_port()
        out = {"running": bool(grpc), "grpc_port": grpc, "instance": instance()}
        if not grpc:
            return out
        hci = st.get("hci_port", 0) if st.get("grpc_port") == grpc else 0
        out.update(owner=st.get("owner", "shared") if st.get("grpc_port") == grpc else "shared",
                   netsimd_pid=st.get("netsimd_pid", 0), hci_port=hci,
                   anchor=_pid_alive(st.get("anchor_pid")),
                   bumble=bumble_transport(grpc, "<name>"))
        if st.get("owner") == "harness":
            out["devices"] = self.devices()
            out["netsimd_log"] = st.get("netsimd_log", "")
        return out

    def _transport(self, name: str) -> str:
        grpc = self.grpc_port()
        if not grpc:
            raise HarnessError("the radio is not running: `ch radio start` first")
        return bumble_transport(grpc, name)

    def scan(self, seconds: float = 5.0, *, name: str = "ch-scan") -> list[dict]:
        """Every advertiser heard in `seconds` by a Bumble scanner (active: with scan responses)."""
        return asyncio.run(_scan(self._transport(name), seconds))

    def peripheral(self, name: str, seconds: float) -> dict:
        """A Bumble peripheral advertising as `name` for `seconds` with one made-up readable characteristic
        (EXAMPLE_SERVICE): {"pid", "address", "log"}. Its log says when something reads it (PERIPHERAL_READ)."""
        logname = f"peripheral-{name}.log"
        pid = self._helper(["peripheral", self._transport(name), name, str(seconds)], logname, PERIPHERAL_READY,
                           f"the peripheral {name}")
        text = (self.work / logname).read_text(errors="replace")
        address = text.split(PERIPHERAL_READY, 1)[1].split()[1]
        return {"pid": pid, "address": address, "log": str(self.work / logname)}

    def gatt(self, address: str, *, timeout: float = 20.0, name: str = "ch-central") -> dict:
        """Connect to `address` (random, or public with /P) as a Bumble central, read every readable
        characteristic of its GATT database and disconnect."""
        return asyncio.run(_gatt(self._transport(name), address, timeout))


# ---------- Bumble (imported only here: the rest of the harness runs without it) ----------

def _bumble():
    try:
        import bumble.device                                 # noqa: F401
        import grpc                                          # noqa: F401  (bumble[android]: the netsim transport)
    except ImportError as e:
        raise HarnessError(f"Bumble is not installed ({e.name}): ./install.sh (requirements.txt has "
                           "bumble[android])") from e


def _text(value: bytes) -> str:
    """A value as text when it reads as text (one byte is more likely a number: a battery level)."""
    try:
        s = value.decode()
    except UnicodeDecodeError:
        return ""
    return s if len(s) > 1 and s.isprintable() else ""


def _ad_summary(adv) -> dict:
    from bumble.core import AdvertisingData
    data = adv.data
    name = data.get(AdvertisingData.COMPLETE_LOCAL_NAME) or data.get(AdvertisingData.SHORTENED_LOCAL_NAME) or ""
    uuids = []
    for t in (AdvertisingData.COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS,
              AdvertisingData.INCOMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS,
              AdvertisingData.COMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS,
              AdvertisingData.INCOMPLETE_LIST_OF_128_BIT_SERVICE_CLASS_UUIDS):
        uuids += [str(u).split(" ")[0].replace("UUID-16:", "") for u in (data.get(t) or [])]
    mfr = data.get(AdvertisingData.MANUFACTURER_SPECIFIC_DATA)
    return {"address": str(adv.address), "name": name if isinstance(name, str) else _text(name), "rssi": adv.rssi,
            "connectable": bool(adv.is_connectable), "services": uuids,
            "manufacturer": f"0x{mfr[0]:04X}" if mfr else ""}


async def _scan(spec: str, seconds: float) -> list[dict]:
    _bumble()
    from bumble.device import Device
    from bumble.hci import Address
    from bumble.transport import open_transport
    async with await open_transport(spec) as t:
        dev = Device.with_hci("ch-scan", Address.generate_static_address(), t.source, t.sink)
        await dev.power_on()
        seen: dict[str, dict] = {}

        def on_adv(adv):
            s = _ad_summary(adv)
            prev = seen.get(s["address"], {})
            # The scan response comes as a report of its own: keep what each report adds.
            for k, v in s.items():
                if v or k not in prev:
                    prev[k] = v
            seen[s["address"]] = prev

        dev.on("advertisement", on_adv)
        await dev.start_scanning(active=True, filter_duplicates=False)
        await asyncio.sleep(seconds)
        await dev.stop_scanning()
        return sorted(seen.values(), key=lambda d: d["address"])


async def _gatt(spec: str, address: str, timeout: float) -> dict:
    _bumble()
    from bumble.device import Device, Peer
    from bumble.gatt import Characteristic
    from bumble.hci import Address
    from bumble.transport import open_transport
    peer_address = (Address(address) if address.upper().endswith("/P")
                    else Address(address, Address.RANDOM_DEVICE_ADDRESS))
    async with await open_transport(spec) as t:
        dev = Device.with_hci("ch-central", Address.generate_static_address(), t.source, t.sink)
        await dev.power_on()
        conn = await asyncio.wait_for(dev.connect(peer_address), timeout)
        out = {"address": str(conn.peer_address), "services": []}
        try:
            peer = Peer(conn)
            await asyncio.wait_for(peer.discover_services(), timeout)
            for svc in peer.services:
                await asyncio.wait_for(svc.discover_characteristics(), timeout)
                chars = []
                for ch in svc.characteristics:
                    c = {"uuid": str(ch.uuid), "properties": str(ch.properties)}
                    if ch.properties & Characteristic.Properties.READ:
                        try:
                            value = bytes(await asyncio.wait_for(ch.read_value(), 5))
                            c.update(hex=value.hex(), text=_text(value))
                        except Exception as e:                # noqa: BLE001 (an unreadable one: say why, go on)
                            c["error"] = type(e).__name__
                    chars.append(c)
                out["services"].append({"uuid": str(svc.uuid), "characteristics": chars})
        finally:
            await conn.disconnect()
        return out


# ---------- background helpers (python -m harness.radio anchor|peripheral) ----------

async def _anchor(spec: str) -> None:
    """A device that keeps netsimd up: it connects and never transmits."""
    from bumble.transport import open_transport
    async with await open_transport(spec) as t:
        print(ANCHOR_READY, flush=True)
        await t.source.terminated


async def _peripheral(spec: str, name: str, seconds: float) -> None:
    """An example accessory: advertises `name`, serves EXAMPLE_SERVICE, logs each read."""
    from bumble.core import AdvertisingData
    from bumble.device import Device
    from bumble.gatt import Characteristic, CharacteristicValue, Service
    from bumble.hci import Address
    from bumble.transport import open_transport

    def on_read(conn) -> bytes:
        print(f"{PERIPHERAL_READ} {conn.peer_address}", flush=True)
        return EXAMPLE_VALUE

    async with await open_transport(spec) as t:
        dev = Device.with_hci(name, Address.generate_static_address(), t.source, t.sink)
        chr_ = Characteristic(EXAMPLE_CHARACTERISTIC, Characteristic.Properties.READ, Characteristic.READABLE,
                              CharacteristicValue(on_read))
        dev.add_service(Service(EXAMPLE_SERVICE, [chr_]))
        dev.on("connection", lambda c: print(f"ch-radio peripheral: connected to {c.peer_address}", flush=True))
        await dev.power_on()
        data = AdvertisingData([(AdvertisingData.FLAGS, bytes([0x06])),
                                (AdvertisingData.COMPLETE_LOCAL_NAME, name.encode())])
        await dev.start_advertising(advertising_data=bytes(data), auto_restart=True)
        print(f"{PERIPHERAL_READY} {name} {dev.random_address}", flush=True)
        await asyncio.wait([asyncio.ensure_future(asyncio.sleep(seconds)), t.source.terminated],
                           return_when=asyncio.FIRST_COMPLETED)


def main(argv: list[str]) -> int:
    if argv[:1] == ["anchor"] and len(argv) == 2:
        asyncio.run(_anchor(argv[1]))
    elif argv[:1] == ["peripheral"] and len(argv) == 4:
        asyncio.run(_peripheral(argv[1], argv[2], float(argv[3])))
    else:
        print("usage: python -m harness.radio anchor SPEC | peripheral SPEC NAME SECONDS",
              file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
