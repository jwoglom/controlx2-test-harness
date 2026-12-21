"""The air the fake Mobi is on: Android's netsim, or an in-process link in tests. Never a real radio.

Safety: the only Bumble transport this module opens is `android-netsim` in host mode, to a netsimd on this machine
(the virtual radio the Android emulator uses; `~/Library/Android/sdk/emulator/netsimd`). `usb:`, `hci-socket:`,
`serial:`, `vhci:` and the rest are refused, so no code path here reaches this Mac's Bluetooth controller or any
dongle. Tests and `ch pump selftest` use Bumble's in-process LocalLink with its software controllers instead.

    android-netsim                          the harness radio's instance (CH_RADIO_INSTANCE; 0: netsimd's default,
                                            whose netsim.ini gives the gRPC port)
    android-netsim:instance=3               another instance (netsim_3.ini)
    android-netsim:localhost:PORT           that gRPC port
    android-netsim:...,name=fake-mobi       the chip's name on netsim (default: the role's)
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ..config import CONFIG
from ..util import HarnessError, port_open

SCHEME = "android-netsim"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}
HOST_OPTIONS = {"name", "variant", "manufacturer", "instance"}


def parse(spec: str) -> tuple[str | None, int | None, dict[str, str]]:
    """(host, port, options) of an `android-netsim[:host:port][,name=value...]` spec, refusing anything else."""
    spec = (spec or "").strip()
    scheme, _, rest = spec.partition(":")
    if scheme != SCHEME:
        raise HarnessError(f"refusing Bluetooth transport {spec!r}: the fake Mobi goes on Android's virtual radio "
                           f"only ({SCHEME}[:host:port][,name=...]), never a real controller")
    params = [p for p in rest.split(",") if p] if rest else []
    host = port = None
    if params and "=" not in params[0]:
        h, _, p = params.pop(0).rpartition(":")
        if not h or not p.isdigit():
            raise HarnessError(f"bad netsim address in {spec!r}: expected host:port")
        if h not in LOCAL_HOSTS:
            raise HarnessError(f"refusing netsim at {h}: only a netsimd on this machine (localhost)")
        host, port = h, int(p)
    opts: dict[str, str] = {}
    for p in params:
        k, eq, v = p.partition("=")
        if not eq:
            raise HarnessError(f"bad option {p!r} in {spec!r}: expected name=value")
        if k not in HOST_OPTIONS:
            raise HarnessError(f"refusing option {k!r} in {spec!r}: only {', '.join(sorted(HOST_OPTIONS))} "
                               "(the harness attaches to netsim as a host, nothing else)")
        opts[k] = v
    return host, port, opts


def ini_dirs() -> list[Path]:
    """Where netsimd writes netsim[_N].ini (its gRPC port): $TMPDIR on macOS, $XDG_RUNTIME_DIR on Linux. Checked
    in several places, since a sandboxed shell's TMPDIR need not be the one the emulator's netsimd saw."""
    dirs: list[Path] = []
    for k in ("TMPDIR", "XDG_RUNTIME_DIR"):
        if os.environ.get(k):
            dirs.append(Path(os.environ[k]))
    if sys.platform == "darwin":
        try:
            out = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, timeout=5)
            if out.stdout.strip():
                dirs.append(Path(out.stdout.strip()))
        except (OSError, subprocess.TimeoutExpired):
            pass
        dirs.append(Path.home() / "Library/Caches/TemporaryItems")
    dirs.append(Path("/tmp"))
    seen, out_dirs = set(), []
    for d in dirs:
        r = d.resolve() if d.exists() else d
        if r not in seen:
            seen.add(r)
            out_dirs.append(d)
    return out_dirs


def grpc_port(instance: int = 0) -> int | None:
    name = f"netsim_{instance}.ini" if instance > 0 else "netsim.ini"
    for d in ini_dirs():
        f = d / name
        if not f.is_file():
            continue
        for line in f.read_text(errors="replace").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "grpc.port" and v.strip().isdigit():
                port = int(v.strip())
                if port_open("127.0.0.1", port):
                    return port
    return None


def resolve(spec: str, default_name: str) -> str:
    """A spec for Bumble with netsim's gRPC port filled in, after checking netsimd answers there."""
    host, port, opts = parse(spec)
    # No instance named: the harness radio's (ch radio, ch android boot), so the fake Mobi shares the phone's air.
    instance = int(opts.pop("instance", "") or CONFIG.get("CH_RADIO_INSTANCE") or 0)
    if port is None:
        port = grpc_port(instance)
        host = "localhost"
        if port is None:
            raise HarnessError(f"netsim is not running (no netsim{'_%d' % instance if instance else ''}.ini with an "
                               "open gRPC port): start it first (the Android emulator starts it; or `netsimd`)")
    elif not port_open("127.0.0.1" if host != "::1" else "::1", port):
        raise HarnessError(f"nothing answers at {host}:{port}: is netsimd running?")
    opts.setdefault("name", default_name)
    return f"{SCHEME}:{host}:{port}," + ",".join(f"{k}={v}" for k, v in opts.items())


async def open_transport(spec: str, default_name: str):
    """Bumble's transport to netsim (checked by `resolve`)."""
    from bumble.transport import open_transport as bumble_open
    return await bumble_open(resolve(spec, default_name))


def local_link(count: int):
    """`count` Bumble hosts on one in-process LocalLink (software controllers): for tests, no radio at all.
    Returns [(controller, host)]."""
    from bumble.controller import Controller
    from bumble.host import Host
    from bumble.link import LocalLink
    from bumble.transport.common import AsyncPipeSink
    link = LocalLink()
    out = []
    for i in range(count):
        c = Controller(f"C{i}", link=link, public_address=":".join([f"A{i}"] * 6))
        out.append((c, Host(c, AsyncPipeSink(c))))
    return out
