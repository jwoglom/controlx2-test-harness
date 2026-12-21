"""A Bumble central that checks the fake Mobi the way Rockit's watch pairs with a Mobi, short of J-PAKE.

The watch's pairing app (Rockit `watch/apps/rockit/pair/src/tandem.rs`) connects, asks for an encrypted bonded link
(Just Works), disconnects, reconnects, discovers, subscribes and runs the pairing exchange on the new link. The probe
does the same up to the first exchange: in place of J-PAKE's first round (no Python EC-J-PAKE here) it sends an
unsigned ApiVersionRequest on CurrentStatus and checks faketandem's ApiVersionResponse comes back as notifications.

    flow "watch"   scan, connect, bond, disconnect, reconnect, encrypt with the bond's key, then the exchange
    flow "simple"  scan, connect, bond, then the exchange on that link
    flow "open"    scan, connect, the exchange with no bond at all
"""
from __future__ import annotations

import asyncio
import time

from . import CURRENT_STATUS, PUMP_SERVICE, TANDEM_COMPANY_ID
from . import frames
from .peripheral import disconnect

AD_FLAGS, AD_NAME_SHORT, AD_NAME, AD_MANUFACTURER = 0x01, 0x08, 0x09, 0xFF


def parse_ad(data: bytes) -> dict:
    """The parts of advertising data a Mobi scan looks at: flags, name, Tandem's manufacturer data."""
    out: dict = {}
    i = 0
    while i + 1 < len(data):
        n = data[i]
        if n == 0 or i + 1 + n > len(data):
            break
        kind, value = data[i + 1], data[i + 2:i + 1 + n]
        if kind == AD_FLAGS and value:
            out["flags"] = value[0]
        elif kind in (AD_NAME, AD_NAME_SHORT):
            out["name"] = value.decode(errors="replace")
        elif kind == AD_MANUFACTURER and len(value) >= 2 and int.from_bytes(value[:2], "little") == TANDEM_COMPANY_ID:
            out["tandem"] = value[2:]
        i += 1 + n
    return out


class Scanner:
    """Collects Mobi adverts by address: the latest step, the name (from the scan response) and connectability."""

    def __init__(self, device, on_step=None):
        self.device = device
        self.seen: dict[str, dict] = {}
        self.on_step = on_step
        self.changed = asyncio.Event()

    def __call__(self, adv) -> None:
        # Bumble hands an active scan's advert and its scan response over as one Advertisement: `data` is both,
        # `data_bytes` only the last report's.
        ad = parse_ad(bytes(adv.data) if adv.data is not None else adv.data_bytes)
        key = str(adv.address)
        if "tandem" not in ad and key not in self.seen:
            return
        entry = self.seen.setdefault(key, {"address": adv.address})
        if "name" in ad:
            entry["name"] = ad["name"]
        if "tandem" in ad and ad["tandem"]:
            step = ad["tandem"][-1]
            if entry.get("step") != step:
                if self.on_step:
                    self.on_step(key, entry.get("step"), step, entry.get("name"))
                entry["step"] = step
            entry["manufacturer_data"] = ad["tandem"].hex()
            entry["connectable"] = bool(adv.is_connectable)
            if "flags" in ad:
                entry["flags"] = ad["flags"]
        self.changed.set()

    async def wait_for(self, predicate, timeout: float) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            for e in self.seen.values():
                if predicate(e):
                    return e
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"no Mobi advert matched in {timeout:.0f}s (seen: {self.summary()})")
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), left)
            except asyncio.TimeoutError:
                pass

    def summary(self) -> list[dict]:
        return [{"name": e.get("name"), "step": f"0x{e['step']:02x}" if "step" in e else None,
                 "connectable": e.get("connectable"), "flags": f"0x{e['flags']:02x}" if "flags" in e else None}
                for e in self.seen.values()]


def central_device(host, name: str = "ch-probe"):
    from bumble.device import Device, DeviceConfiguration
    from bumble.hci import Address
    device = Device(config=DeviceConfiguration(name=name, address=Address("F1:0B:E0:00:00:01")), host=host)
    device.pairing_config_factory = lambda _c: pairing_config(sc=True)
    return device


def pairing_config(sc: bool):
    """Just Works, bonding; the probe's identity is the static random address it connects with."""
    from bumble.pairing import PairingConfig, PairingDelegate
    return PairingConfig(sc=sc, mitm=False, bonding=True, identity_address_type=PairingConfig.AddressType.RANDOM,
                         delegate=PairingDelegate(io_capability=PairingDelegate.IoCapability.NO_OUTPUT_NO_INPUT))


async def exchange(connection, *, mtu: int | None = None, timeout: float = 10.0) -> dict:
    """Discover, read the name, subscribe to CurrentStatus, send each of REQUESTS, reassemble each answer."""
    from bumble.core import UUID
    from bumble.device import Peer
    peer = Peer(connection)
    out: dict = {"att_mtu": connection.att_mtu}
    if mtu:
        out["att_mtu"] = await peer.request_mtu(mtu)
    services = await peer.discover_services()
    out["services"] = [str(s.uuid) for s in services]
    gap = [s for s in services if s.uuid == UUID.from_16_bits(0x1800)]
    if gap:
        names = [c for c in await peer.discover_characteristics(service=gap[0]) if c.uuid == UUID.from_16_bits(0x2A00)]
        if names:
            out["gap_name"] = (await peer.read_value(names[0])).decode(errors="replace")
    pump = [s for s in services if s.uuid == UUID(PUMP_SERVICE)]
    if not pump:
        raise RuntimeError("no pump service (0xFDFB) in discovery")
    chars = await peer.discover_characteristics(service=pump[0])
    out["pump_characteristics"] = [str(c.uuid) for c in chars]
    status = [c for c in chars if c.uuid == UUID(CURRENT_STATUS)]
    if not status:
        raise RuntimeError("no CurrentStatus characteristic")
    await peer.discover_descriptors(status[0])
    queue: asyncio.Queue = asyncio.Queue()
    await peer.subscribe(status[0], queue.put_nowait)
    out["requests"] = []
    for tx_id, (opcode, answer) in enumerate(REQUESTS, start=1):
        out["requests"].append(await _round_trip(peer, status[0], queue, opcode, answer, tx_id, timeout))
    out["ok"] = all(r["ok"] for r in out["requests"])
    return out


# Unsigned CurrentStatus requests with empty cargo, and the opcode of each answer (pumpX2's
# ApiVersionRequest/Response and PumpVersionRequest/Response). PumpVersion's 48-byte answer takes three
# notifications at the default MTU and one at a large one, so it shows faketandem cutting to the link's MTU.
REQUESTS = ((frames.API_VERSION_REQUEST, frames.API_VERSION_RESPONSE),
            (frames.PUMP_VERSION_REQUEST, frames.PUMP_VERSION_RESPONSE))


async def _round_trip(peer, characteristic, queue: asyncio.Queue, opcode: int, answer: int, tx_id: int,
                      timeout: float) -> dict:
    sent = frames.fragments(frames.encode(opcode, tx_id), tx_id)
    out: dict = {"request": [f.hex() for f in sent]}
    for f in sent:
        await peer.write_value(characteristic, f, with_response=True)
    asm, got = frames.Reassembler(), []
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"no complete answer to 0x{opcode:02x} in {timeout:.0f}s (fragments: {got})")
        frag = bytes(await asyncio.wait_for(queue.get(), left))
        got.append(frag.hex())
        msg = asm.feed(frag)
        if msg is not None:
            break
    out.update(response_fragments=got, opcode=f"0x{msg.opcode:02x}", tx_id=msg.tx_id, crc_ok=msg.crc_ok,
               cargo_length=len(msg.cargo))
    if msg.opcode == frames.API_VERSION_RESPONSE:
        major, minor = frames.api_version(msg.cargo)
        out["api_version"] = f"{major}.{minor}"
    out["ok"] = msg.opcode == answer and msg.crc_ok and msg.tx_id == tx_id
    return out


async def run(device, *, flow: str = "watch", step: int | None = 0x12, mtu: int | None = None,
              timeout: float = 30.0, legacy: bool = False, need_name: bool = True, say=print) -> dict:
    """The probe on a powered-off Bumble central `device` (netsim or a LocalLink). Returns what it saw; a step
    that fails ends it with `ok: false`, `failed_at` and `error`.
    `need_name=False` for Bumble's software controller (LocalLink), which sends the advertising data again in
    place of the scan response, so the name is read over GATT only."""
    if legacy:
        device.pairing_config_factory = lambda _c: pairing_config(sc=False)
    result: dict = {"flow": flow, "ok": False}
    stage = "power on"
    conn = None
    try:
        await device.power_on()
        stage = "scan"
        scanner = Scanner(device, on_step=lambda _a, was, now, name: say(
            f"advert: {name or '(name in scan response)'} step {'-' if was is None else f'0x{was:02x}'} "
            f"-> 0x{now:02x}"))
        device.on("advertisement", scanner)
        await device.start_scanning(active=True, filter_duplicates=False)
        try:
            entry = await scanner.wait_for(lambda e: "step" in e and (step is None or e["step"] == step)
                                           and e.get("connectable") and ("name" in e or not need_name), timeout)
        finally:
            await device.stop_scanning()
        result["advert"] = {"name": entry.get("name"), "step": f"0x{entry['step']:02x}",
                            "manufacturer_data": entry.get("manufacturer_data"),
                            "connectable": entry.get("connectable"), "flags": f"0x{entry.get('flags', 0):02x}"}
        address = entry["address"]
        say(f"found {entry.get('name')} at step 0x{entry['step']:02x}; connecting")
        stage = "connect"
        conn = await device.connect(address, timeout=timeout)
        if flow in ("watch", "simple"):
            stage = "bond"
            keys: list = []
            conn.on("pairing", keys.append)
            await conn.pair()
            result["bond"] = {"encrypted": bool(conn.encryption), "sc": bool(getattr(conn, "sc", False)),
                              "just_works": bool(keys) and not (keys[0].ltk or keys[0].ltk_central).authenticated}
            say(f"bonded: {result['bond']}")
        if flow == "watch":
            stage = "disconnect after the bond"
            await asyncio.wait_for(conn.disconnect(), timeout)
            say("disconnected after the bond (as the watch's pairing app does); reconnecting")
            await asyncio.sleep(0.5)
            stage = "reconnect"
            conn = await device.connect(address, timeout=timeout)
            stage = "encrypt with the bond's key"
            await conn.encrypt()
            result["reconnect"] = {"encrypted": bool(conn.encryption)}
            say(f"reconnected and encrypted with the bond's key: {result['reconnect']}")
        stage = "exchange"
        result["exchange"] = await exchange(conn, mtu=mtu)
        for r in result["exchange"]["requests"]:
            say(f"exchange: {r['request']} -> {r['response_fragments']} ({r['opcode']}, crc ok {r['crc_ok']})")
        stage = "disconnect"
        await asyncio.wait_for(conn.disconnect(), timeout)
        conn = None
    except (Exception, asyncio.CancelledError) as e:             # noqa: BLE001 - the probe reports, never raises
        # Bumble cancels a GATT request whose link went; a cancellation of the probe itself still propagates.
        task = asyncio.current_task()
        if isinstance(e, asyncio.CancelledError) and task is not None and task.cancelling():
            raise
        result.update(failed_at=stage, error=f"{type(e).__name__}: {e}"[:400])
        say(f"failed at {stage}: {result['error']}")
        if conn is not None:
            await disconnect(conn)
        return result
    result["ok"] = bool(result["exchange"].get("ok")) and (
        flow == "open" or result.get("bond", {}).get("encrypted", False)) and (
        flow != "watch" or result["reconnect"]["encrypted"])
    return result


async def watch(device, seconds: float, say=print) -> list[dict]:
    """Scan only, printing each Mobi's step as it changes (for `ch pump charger` / `double-press`)."""
    await device.power_on()
    scanner = Scanner(device, on_step=lambda _a, was, now, name: say(
        f"{time.strftime('%H:%M:%S')} {name or '(no name yet)'}: step "
        f"{'-' if was is None else f'0x{was:02x}'} -> 0x{now:02x}"))
    device.on("advertisement", scanner)
    await device.start_scanning(active=True, filter_duplicates=False)
    try:
        await asyncio.sleep(seconds)
    finally:
        await device.stop_scanning()
    return scanner.summary()
