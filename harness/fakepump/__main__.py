"""`python -m harness.fakepump serve|probe|watch|local`: the fake Mobi's processes (control.py starts them).

    serve   the bridge: the fake Mobi on netsim, in front of a running faketandem (until SIGTERM)
    probe   a central on netsim that bonds and round-trips a request (probe.py)
    watch   a central on netsim that prints each Mobi advert's step as it changes
    local   the bridge and the probe on one in-process link (no netsim), against a running faketandem
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
from pathlib import Path

from . import PAIRING_STATES
from .api import FaketandemAPI
from .peripheral import Options, build
from . import probe as probe_mod
from . import radio
from ..util import HarnessError


def _hostport(s: str) -> tuple[str, int]:
    h, _, p = s.rpartition(":")
    return h or "127.0.0.1", int(p)


def _step(s: str) -> int | None:
    return None if s == "any" else int(s, 0)


def _options(a) -> Options:
    return Options(name=a.name or "", address=a.address or "", max_mtu=a.max_mtu,
                   after_bond_disconnect=a.after_bond_disconnect, bonds=a.bonds,
                   require_encryption=a.require_encryption, security_request=a.security_request)


def _policy_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--name", default="")
    p.add_argument("--address", default="")
    p.add_argument("--max-mtu", type=int, default=517)
    p.add_argument("--after-bond-disconnect", default="keep", choices=("keep",) + PAIRING_STATES)
    p.add_argument("--bonds", default="one", choices=("one", "many"))
    p.add_argument("--require-encryption", action="store_true")
    p.add_argument("--security-request", action="store_true")


async def serve(a) -> int:
    transport = await radio.open_transport(a.transport, "fake-mobi")
    from bumble.host import Host
    host = Host(transport.source, transport.sink)
    mobi = await build(host, _hostport(a.link), FaketandemAPI(a.api), _options(a),
                       status_path=Path(a.status) if a.status else None,
                       keystore_path=Path(a.keystore) if a.keystore else None, transport=a.transport)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await mobi.start()
    closed = asyncio.ensure_future(transport.source.terminated) if hasattr(transport.source, "terminated") else None
    waits = [asyncio.ensure_future(stop.wait())] + ([closed] if closed else [])
    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    if closed is not None and closed.done():
        logging.getLogger("fakepump").error("the radio (netsim) went away")
    await mobi.stop()
    mobi.ready = False
    mobi.advertising = {"on": False}
    mobi._event("stopped")
    await transport.close()
    return 0 if stop.is_set() else 1


async def probe(a) -> int:
    transport = await radio.open_transport(a.transport, "ch-probe")
    from bumble.host import Host
    try:
        device = probe_mod.central_device(Host(transport.source, transport.sink))
        say = (lambda s: print(s, file=sys.stderr, flush=True))
        if a.command == "watch":
            print(json.dumps(await probe_mod.watch(device, a.seconds, say=say), indent=1))
            return 0
        result = await probe_mod.run(device, flow=a.flow, step=_step(a.step), mtu=a.mtu, timeout=a.timeout,
                                     legacy=a.legacy, say=say)
        print(json.dumps(result, indent=1, default=str))
        return 0 if result.get("ok") else 1
    finally:
        await transport.close()


async def local(a) -> int:
    """The fake Mobi and the probe central on one in-process LocalLink: the whole path but the air."""
    (_, mobi_host), (_, probe_host) = radio.local_link(2)
    mobi = await build(mobi_host, _hostport(a.link), FaketandemAPI(a.api), _options(a),
                       status_path=Path(a.status) if a.status else None,
                       keystore_path=Path(a.keystore) if a.keystore else None, transport="local")
    await mobi.start()
    say = (lambda s: print(s, file=sys.stderr, flush=True))
    try:
        result = await probe_mod.run(probe_mod.central_device(probe_host), flow=a.flow, step=_step(a.step),
                                     mtu=a.mtu, timeout=a.timeout, legacy=a.legacy, need_name=False, say=say)
    finally:
        await asyncio.sleep(0.3)
        result_events = list(mobi.events)
        await mobi.stop()
    result["mobi_events"] = [e["what"] for e in result_events]
    print(json.dumps(result, indent=1, default=str))
    return 0 if result.get("ok") else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m harness.fakepump", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-v", "--verbose", action="store_true", help="Bumble's debug log too")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--transport", default="android-netsim")
    s.add_argument("--link", required=True, help="faketandem's virtual GATT link, host:port")
    s.add_argument("--api", required=True, help="faketandem's API, http://host:port")
    s.add_argument("--status", default="", help="write the bridge's state (JSON) here")
    s.add_argument("--keystore", default="", help="the bonds (JSON); blank: in memory")
    _policy_args(s)
    for name in ("probe", "local"):
        s = sub.add_parser(name)
        if name == "probe":
            s.add_argument("--transport", default="android-netsim")
        else:
            s.add_argument("--link", required=True)
            s.add_argument("--api", required=True)
            s.add_argument("--status", default="")
            s.add_argument("--keystore", default="")
            _policy_args(s)
        s.add_argument("--flow", choices=("rebond", "simple", "open"), default="rebond")
        s.add_argument("--step", default="0x12", help="the step to wait for (0x10, 0x11, 0x12 or any)")
        s.add_argument("--mtu", type=int, default=None, help="ask for this ATT MTU before the exchange")
        s.add_argument("--legacy", action="store_true", help="bond with LE legacy pairing, not Secure Connections")
        s.add_argument("--timeout", type=float, default=30.0)
    s = sub.add_parser("watch")
    s.add_argument("--transport", default="android-netsim")
    s.add_argument("--seconds", type=float, default=10.0)
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("bumble").setLevel(logging.DEBUG if a.verbose else logging.WARNING)
    fn = {"serve": serve, "probe": probe, "watch": probe, "local": local}[a.command]
    try:
        return asyncio.run(fn(a))
    except KeyboardInterrupt:
        return 130
    except (HarnessError, ValueError) as e:                     # a refused transport, a bad option
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
