"""The fake Mobi's radio side: a Bumble peripheral that looks like a Mobi and is faketandem underneath.

- **Advertising** follows faketandem's pairing state (polled from its API): flags, the pump service 0xFDFB, TX
  power, and manufacturer data 0x059D + faketandem's bytes, whose last is the step (0x10, 0x11 after `charger`, 0x12
  after `double-press`); the name `Tandem Mobi <n>` in the scan response, as faketandem's own Linux peripheral lays it
  out. Connectable in every state but NotDiscoverable, where it advertises scannable only (faketandem refuses
  connections then). Nothing is advertised while a central is connected: the pump takes one at a time.
- **GATT** is faketandem's table from its `hello` (Generic Access, Generic Attribute, Device Information, the pump
  service, the 0xFDFA service), in its order, Bluetooth-base UUIDs as 16-bit ones (as a Mobi declares them).
- **A connection** opens one virtual link and attaches (faketandem's "App connected"); every read, write and
  subscription goes through it, awaited before the ATT answer; every notification comes back in order, cut by
  faketandem to the link's MTU (the bridge sets faketandem's MTU to the one negotiated: 23 until the central asks).
  faketandem dropping the link (NotDiscoverable, a fault, its radio off) drops the BLE link; the BLE link going closes
  the virtual one (faketandem then resets the session and the authentication, keeping the pairing state).
- **Bonding** is Just Works (no input, no output, no MITM), Secure Connections or LE legacy as the central asks.
  Options (`Options`, `ch pump start --help`) choose what is not known about a real Mobi; see docs/fake-pump.md.
"""
from __future__ import annotations

import asyncio
import collections
import hashlib
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import NOT_DISCOVERABLE, PAIR_STEP_1, PAIR_STEP_2, PAIRING_STATES, PUMP_SERVICE, TANDEM_COMPANY_ID
from . import pairing_state as parse_state
from .api import ApiError, FaketandemAPI
from .vgatt import LinkClosed, LinkError, VirtualLink, fetch_hello, full_uuid

log = logging.getLogger("fakepump")

BASE_SUFFIX = "-0000-1000-8000-00805f9b34fb"
GAP_DEVICE_NAME = "00002a00" + BASE_SUFFIX
DIS_SERIAL_NUMBER = "00002a25" + BASE_SUFFIX
FDFA_SERVICE = "0000fdfa" + BASE_SUFFIX
AD_FLAGS, AD_UUID16_INCOMPLETE, AD_TX_POWER, AD_NAME, AD_MANUFACTURER = 0x01, 0x02, 0x0A, 0x09, 0xFF
TX_POWER_DBM = 4                              # faketandem's Linux advert carries 0x04
DISCONNECT_REASON = {"radio_off": 0x15}       # power off; anything else is "remote user terminated" (0x13)


@dataclass
class Options:
    """What the fake Mobi does where a real one's behaviour is unknown (docs/fake-pump.md, "Choices")."""
    name: str = ""                            # blank: faketandem's name ("Tandem Mobi 123": a made-up number)
    address: str = ""                         # blank: a static random address derived from the name
    max_mtu: int = 517                        # the largest ATT MTU offered to a central
    after_bond_disconnect: str = "keep"       # keep (faketandem's state machine) or the pairing state to go to
    bonds: str = "one"                        # one: a new bond replaces the last (a Mobi keeps one); many
    require_encryption: bool = False          # the pump service's writes and subscriptions need an encrypted link
    security_request: bool = False            # ask a new central to pair (SMP Security Request) once connected
    poll_interval: float = 0.2                # seconds between reads of faketandem's pairing state

    def __post_init__(self):
        if self.after_bond_disconnect != "keep":
            self.after_bond_disconnect = parse_state(self.after_bond_disconnect)
        if self.bonds not in ("one", "many"):
            raise ValueError(f"bonds: one or many, not {self.bonds!r}")
        if not 23 <= int(self.max_mtu) <= 517:
            raise ValueError(f"max_mtu {self.max_mtu}: 23 to 517")


async def disconnect(connection, reason: int = 0x13, timeout: float = 3.0) -> None:
    """Disconnect a link if it is still up, without waiting forever: a controller may answer a disconnect of a link
    it already dropped with no event at all (Bumble's software controller does)."""
    if connection.device.lookup_connection(connection.handle) is not connection:
        return
    try:
        await asyncio.wait_for(connection.disconnect(reason=reason), timeout)
    except Exception as e:                                       # noqa: BLE001 - it may be gone already
        log.debug("disconnect: %s", e)


def default_address(name: str) -> str:
    """A static random address (top two bits set) that stays the same for a name, so a central's stored bond and
    address survive a restart. Made up: no real device's."""
    b = bytearray(hashlib.sha256(b"controlx2-test-harness fake mobi " + name.encode()).digest()[:6])
    b[0] |= 0xC0
    return ":".join(f"{x:02X}" for x in b)


def short_uuid(uuid: str):
    """Bumble's UUID for a faketandem UUID, as 16 bits when it is on the Bluetooth base (as a Mobi declares 0xFDFB)."""
    from bumble.core import UUID
    u = full_uuid(uuid)
    if u.endswith(BASE_SUFFIX) and u.startswith("0000"):
        return UUID.from_16_bits(int(u[4:8], 16))
    return UUID(u)


def ad_structure(kind: int, data: bytes) -> bytes:
    return bytes([len(data) + 1, kind]) + data


def advertising_payload(name: str, state: str, manufacturer_data: bytes) -> tuple[bytes, bytes, bool]:
    """(advertising data, scan response, connectable) for a pairing state. `manufacturer_data` is faketandem's
    bytes after the company id; its last byte is the step."""
    connectable = state != NOT_DISCOVERABLE
    adv = (ad_structure(AD_FLAGS, bytes([0x06 if connectable else 0x04]))
           + ad_structure(AD_UUID16_INCOMPLETE, (0xFDFB).to_bytes(2, "little"))
           + ad_structure(AD_TX_POWER, TX_POWER_DBM.to_bytes(1, "little", signed=True))
           + ad_structure(AD_MANUFACTURER, TANDEM_COMPANY_ID.to_bytes(2, "little") + manufacturer_data))
    scan = ad_structure(AD_NAME, name.encode())
    return adv, scan, connectable


def manufacturer_bytes(state: str) -> bytes:
    """faketandem's manufacturer data for a state (`00 01 <step>`, its transport.go): the hello carries the bytes for
    the state at the time, and the step is the only part that varies."""
    from . import STEP_BYTE
    return bytes([0x00, 0x01, STEP_BYTE[state]])


@dataclass
class LinkInfo:
    peer: str
    since: float
    att_mtu: int = 23
    attached: bool = False
    encrypted: bool = False
    bonded_here: bool = False
    subscribed: list[str] = field(default_factory=list)


class FakeMobi:
    def __init__(self, device, hello: dict, link_addr: tuple[str, int], api: FaketandemAPI, options: Options,
                 status_path: Path | None = None, transport: str = ""):
        from bumble.pairing import PairingConfig, PairingDelegate
        self.device = device
        self.hello = hello
        self.link_addr = link_addr
        self.api = api
        self.options = options
        self.status_path = status_path
        self.transport = transport
        self.name = options.name or hello.get("name") or "Tandem Mobi"
        self.state = hello.get("pairing_state") or NOT_DISCOVERABLE
        self.connection = None
        self.info: LinkInfo | None = None
        self.link: VirtualLink | None = None
        self.link_ready = asyncio.Event()
        self.advertising: dict = {"on": False}
        self.radio_on = True
        self.events: collections.deque = collections.deque(maxlen=40)
        self.counts = collections.Counter()
        self.ready = False
        self.faketandem_up = True
        self._mtu_lock = asyncio.Lock()
        self._poll_task: asyncio.Task | None = None
        self._stopping = False
        self._adv_lock = asyncio.Lock()                  # the poll and a disconnect may both re-advertise
        self.chars: dict[str, object] = {}
        self._build_gatt()
        device.gatt_server.max_mtu = int(options.max_mtu)
        device.on("connection", self._on_connection)
        # Just Works; the identity given is the static random address it advertises with, so a central's bond is
        # under the address it connects to.
        device.pairing_config_factory = lambda _conn: PairingConfig(
            sc=True, mitm=False, bonding=True, identity_address_type=PairingConfig.AddressType.RANDOM,
            delegate=PairingDelegate(io_capability=PairingDelegate.IoCapability.NO_OUTPUT_NO_INPUT))

    # ---------- the GATT table ----------
    def _build_gatt(self) -> None:
        from bumble.gatt import (GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR, Characteristic,
                                 CharacteristicValue, Descriptor, Service)
        from bumble.att import Attribute, AttributeValueV2
        P = Characteristic.Properties
        props = {"read": P.READ, "write": P.WRITE, "write_without_response": P.WRITE_WITHOUT_RESPONSE,
                 "notify": P.NOTIFY, "indicate": P.INDICATE}
        server = self.device.gatt_server
        services = []
        for svc in self.hello.get("services", []):
            guarded = self.options.require_encryption and full_uuid(svc["uuid"]) in (PUMP_SERVICE, FDFA_SERVICE)
            chars = []
            for ch in svc.get("characteristics", []):
                uuid = full_uuid(ch["uuid"])
                p = P(0)
                for name in ch.get("properties", []):
                    p |= props.get(name, P(0))
                perms = Attribute.Permissions(0)
                if p & P.READ:
                    perms |= Attribute.READABLE | (Attribute.READ_REQUIRES_ENCRYPTION if guarded else 0)
                if p & (P.WRITE | P.WRITE_WITHOUT_RESPONSE):
                    perms |= Attribute.WRITEABLE | (Attribute.WRITE_REQUIRES_ENCRYPTION if guarded else 0)
                c = Characteristic(short_uuid(uuid), p, perms,
                                   CharacteristicValue(read=self._reader(uuid), write=self._writer(uuid)))
                c.fm_uuid = uuid
                if p & (P.NOTIFY | P.INDICATE):
                    cccd_perms = Attribute.READABLE | Attribute.WRITEABLE
                    if guarded:
                        cccd_perms |= Attribute.WRITE_REQUIRES_ENCRYPTION
                    cccd = AttributeValueV2(read=lambda bearer, c=c: server.read_cccd(bearer, c),
                                            write=lambda bearer, value, c=c: self._write_cccd(bearer, c, value))
                    c.descriptors = [Descriptor(GATT_CLIENT_CHARACTERISTIC_CONFIGURATION_DESCRIPTOR, cccd_perms, cccd)]
                self.chars[uuid] = c
                chars.append(c)
            services.append(Service(short_uuid(svc["uuid"]), chars))
        self.device.add_services(services)

    # ---------- life ----------
    async def start(self) -> None:
        await self.device.power_on()
        try:
            self.state = await asyncio.to_thread(self.api.pairing_state)
        except ApiError as e:
            log.warning("pairing state: %s", e)
        await self._advertise()
        self.ready = True
        self._event("ready", name=self.name, address=str(self.device.random_address), state=self.state)
        self._poll_task = asyncio.create_task(self._poll())

    async def stop(self) -> None:
        # Let the poll finish rather than cancel it: a cancelled HCI command leaves Bumble's host waiting on a
        # future that the controller's answer then finds cancelled.
        self._stopping = True
        if self._poll_task:
            try:
                await asyncio.wait_for(asyncio.shield(self._poll_task), self.options.poll_interval + 10)
            except Exception:                                    # noqa: BLE001
                self._poll_task.cancel()
        if self.connection is not None:
            await disconnect(self.connection)
        if self.link is not None:
            await self.link.close()
        await self._stop_advertising()

    async def _poll(self) -> None:
        failures = 0
        while not self._stopping:
            await asyncio.sleep(self.options.poll_interval)
            if self._stopping:
                return
            try:
                st = await asyncio.to_thread(self.api.pairing_state)
                radio_on = await asyncio.to_thread(self.api.radio_on)
                failures = 0
                if not self.faketandem_up:
                    self.faketandem_up = True
                    self._event("faketandem_back")
            except ApiError as e:
                failures += 1
                if failures == 5 and self.faketandem_up:
                    self.faketandem_up = False
                    self._event("faketandem_gone", error=str(e)[:200])
                    await self._stop_advertising()
                continue
            if radio_on != self.radio_on:
                self.radio_on = radio_on
                self._event("radio", on=radio_on)
                await (self._advertise() if radio_on else self._stop_advertising())
            if st != self.state:
                self._event("pairing_state", was=self.state, now=st)
                self.state = st
                if self.connection is None:
                    await self._advertise()
                else:
                    self._write_status()

    async def _advertise(self) -> None:
        from bumble.device import AdvertisingType
        async with self._adv_lock:
            if self.connection is not None or not self.faketandem_up or self._stopping or not self.radio_on:
                return
            adv, scan, connectable = advertising_payload(self.name, self.state, manufacturer_bytes(self.state))
            kind = (AdvertisingType.UNDIRECTED_CONNECTABLE_SCANNABLE if connectable
                    else AdvertisingType.UNDIRECTED_SCANNABLE)
            await self.device.start_advertising(advertising_type=kind, advertising_data=adv,
                                                scan_response_data=scan, advertising_interval_min=100,
                                                advertising_interval_max=100)
            self.advertising = {"on": True, "connectable": connectable, "step": f"0x{adv[-1]:02x}",
                                "data": adv.hex(), "scan_response": scan.hex()}
            self._write_status()

    async def _stop_advertising(self) -> None:
        async with self._adv_lock:
            try:
                await self.device.stop_advertising()
            except Exception:                                    # noqa: BLE001
                pass
            self.advertising = {"on": False}
            self._write_status()

    # ---------- a central comes and goes ----------
    def _on_connection(self, connection) -> None:
        from bumble.hci import Role
        from bumble.utils import AsyncRunner
        if connection.role != Role.PERIPHERAL:
            return
        if self.connection is not None:
            self._event("refused_second_central")
            AsyncRunner.spawn(disconnect(connection))
            return
        self.connection = connection
        self.info = LinkInfo(peer=str(connection.peer_address), since=time.time(), att_mtu=connection.att_mtu)
        self.link_ready = asyncio.Event()
        self.advertising = {"on": False}
        self._event("connected", peer=self.info.peer)
        connection.on("disconnection", lambda reason: AsyncRunner.spawn(self._on_disconnection(connection, reason)))
        connection.on("connection_att_mtu_update", lambda *_: AsyncRunner.spawn(self._sync_mtu(connection)))
        connection.on("pairing", lambda keys: AsyncRunner.spawn(self._on_paired(connection, keys)))
        connection.on("pairing_failure", lambda reason: self._event("bond_failed", reason=str(reason)))
        connection.on("connection_encryption_change", lambda *_: self._on_encryption(connection))
        connection.on("connection_encryption_failure", lambda err: self._event("encryption_failed", error=str(err)))
        AsyncRunner.spawn(self._attach(connection))

    async def _attach(self, connection) -> None:
        link = VirtualLink(*self.link_addr, on_notify=self._from_pump,
                           on_close=lambda reason: self._link_closed(connection, link, reason))
        try:
            await link.open()
            await self._sync_mtu(connection)
            await link.attach()
        except (LinkClosed, LinkError, OSError, ApiError, asyncio.TimeoutError) as e:
            reason = getattr(e, "reason", None) or str(e)[:200]
            self._event("faketandem_refused", reason=reason)
            await link.close(say_why=False)
            if self.connection is connection:
                await self._drop(connection, reason)
            return
        if self.connection is not connection:                   # the central left while we attached
            await link.close()
            return
        if link.closed_reason is not None:                      # faketandem ended it before we got here
            self._event("faketandem_dropped", reason=link.closed_reason)
            await self._drop(connection, link.closed_reason)
            return
        self.link = link
        self.info.attached = True
        self.link_ready.set()
        self._event("attached")
        if self.options.security_request:
            self.device.request_pairing(connection)
            self._event("security_request_sent")

    async def _drop(self, connection, reason: str) -> None:
        if self.connection is connection:
            await disconnect(connection, DISCONNECT_REASON.get(reason, 0x13))

    def _link_closed(self, connection, link: VirtualLink, reason: str) -> None:
        """faketandem ended an attached link. A link that never attached is _attach's to handle."""
        from bumble.utils import AsyncRunner
        if self.link is not link:
            return
        self.link = None
        if self.info:
            self.info.attached = False
        if reason == "radio_off":
            self.radio_on = False       # before the poll sees it: a pump with its radio off must not advertise again
        if reason not in ("central_disconnect", "hello_only") and self.connection is connection:
            self._event("faketandem_dropped", reason=reason)
            AsyncRunner.spawn(self._drop(connection, reason))

    async def _on_disconnection(self, connection, reason) -> None:
        if connection is not self.connection:
            return
        info = self.info
        self.connection, self.info = None, None
        link, self.link = self.link, None
        self.link_ready = asyncio.Event()
        self._event("disconnected", reason=f"0x{int(reason):02x}" if isinstance(reason, int) else str(reason))
        if link is not None:
            await link.close()
        then = self.options.after_bond_disconnect
        if info and info.bonded_here and then != "keep":
            try:
                await asyncio.to_thread(self.api.set_pairing_state, then)
                self._event("pairing_state_after_bond", now=then)
                self.state = then
            except ApiError as e:
                self._event("api_error", error=str(e)[:200])
        await self._advertise()

    async def _sync_mtu(self, connection) -> None:
        """faketandem cuts notifications to its MTU: keep it at this link's."""
        async with self._mtu_lock:
            if self.connection is not connection:
                return
            mtu = connection.att_mtu
            await asyncio.to_thread(self.api.set_att_mtu, mtu)
            if self.info and self.info.att_mtu != mtu:
                self._event("mtu", att_mtu=mtu)
            if self.info:
                self.info.att_mtu = mtu
            self._write_status()

    async def _on_paired(self, connection, keys) -> None:
        if self.info:
            self.info.bonded_here = True
        peer = str(connection.peer_address)
        self._event("bonded", peer=peer, sc=bool(getattr(connection, "sc", False)),
                    authenticated=bool(keys.ltk and keys.ltk.authenticated))
        ks = self.device.keystore
        if ks is not None and self.options.bonds == "one":
            for name, _ in await ks.get_all():
                if name != peer:
                    await ks.delete(name)
                    self._event("bond_replaced", peer=name)
            await self.device.refresh_resolving_list()
        self._write_status()

    def _on_encryption(self, connection) -> None:
        if self.info and connection is self.connection:
            self.info.encrypted = bool(connection.encryption)
        self._event("encryption", on=bool(connection.encryption))

    # ---------- GATT through to faketandem ----------
    async def _ready_link(self) -> VirtualLink:
        from bumble.att import ATT_Error, ErrorCode
        if not self.link_ready.is_set():
            try:
                await asyncio.wait_for(self.link_ready.wait(), 5.0)
            except asyncio.TimeoutError:
                pass
        if self.link is None:
            raise ATT_Error(ErrorCode.UNLIKELY_ERROR)
        return self.link

    def _reader(self, uuid: str):
        async def read(_connection) -> bytes:
            from bumble.att import ATT_Error, ErrorCode
            if self.options.name and uuid == GAP_DEVICE_NAME:
                return self.name.encode()
            if self.options.name and uuid == DIS_SERIAL_NUMBER:
                return self.name[9:].encode()       # faketandem's rule: a Mobi's serial string is its name's tail
            link = await self._ready_link()
            try:
                value = await link.read(uuid)
            except (LinkClosed, LinkError) as e:
                self._event("read_error", characteristic=uuid[:8], error=str(e)[:120])
                raise ATT_Error(ErrorCode.UNLIKELY_ERROR) from e
            self.counts["reads"] += 1
            return value
        return read

    def _writer(self, uuid: str):
        async def write(_connection, value: bytes) -> None:
            from bumble.att import ATT_Error, ErrorCode
            link = self.link if self.link_ready.is_set() else await self._ready_link()
            if link is None:
                raise ATT_Error(ErrorCode.UNLIKELY_ERROR)
            try:
                await asyncio.wait_for(link.send_write(uuid, bytes(value)), 5.0)
            except (LinkClosed, LinkError, asyncio.TimeoutError) as e:
                self._event("write_error", characteristic=uuid[:8], error=str(e)[:120])
                raise ATT_Error(ErrorCode.UNLIKELY_ERROR) from e
            self.counts["writes"] += 1
        return write

    async def _write_cccd(self, bearer, characteristic, value: bytes) -> None:
        """The central's subscription: Bumble's own CCCD bookkeeping, then faketandem's, before the ATT answer."""
        from bumble.att import ATT_Error, ErrorCode
        self.device.gatt_server.write_cccd(bearer, characteristic, value)
        if len(value) != 2:
            return
        on = bool(value[0] & 0x03)
        uuid = characteristic.fm_uuid
        link = await self._ready_link()
        try:
            await link.subscribe(uuid, on)
        except (LinkClosed, LinkError) as e:
            self._event("subscribe_error", characteristic=uuid[:8], error=str(e)[:120])
            raise ATT_Error(ErrorCode.UNLIKELY_ERROR) from e
        if self.info:
            subs = set(self.info.subscribed)
            (subs.add if on else subs.discard)(uuid[:8])
            self.info.subscribed = sorted(subs)
        self._write_status()

    async def _from_pump(self, uuid: str, value: bytes) -> None:
        conn, char = self.connection, self.chars.get(uuid)
        if conn is None or char is None:
            self._event("notify_dropped", characteristic=uuid[:8], why="no central" if conn is None else "unknown")
            return
        if len(value) > conn.att_mtu - 3:
            # faketandem cuts to the MTU we gave it, so this is a bug; Bumble would cut the value silently.
            self._event("notify_too_long", characteristic=uuid[:8], length=len(value), att_mtu=conn.att_mtu)
        cccd = self.device.gatt_server.subscribers.get(conn, {}).get(char.handle, b"\x00\x00")
        if cccd[0] & 0x01 or not cccd[0] & 0x02:
            await self.device.notify_subscriber(conn, char, value)
        else:
            await self.device.indicate_subscriber(conn, char, value)
        self.counts["notifications"] += 1

    # ---------- status ----------
    def _event(self, what: str, **kw) -> None:
        e = {"t": round(time.time(), 3), "what": what, **kw}
        self.events.append(e)
        log.info("%s %s", what, " ".join(f"{k}={v}" for k, v in kw.items()))
        self._write_status()

    def status(self) -> dict:
        from . import STEP_BYTE
        return {"pid": os.getpid(), "ready": self.ready, "transport": self.transport, "name": self.name,
                "address": str(self.device.random_address), "pairing_state": self.state,
                "step": f"0x{STEP_BYTE.get(self.state, 0x10):02x}", "faketandem_up": self.faketandem_up,
                "advertising": self.advertising, "connection": asdict(self.info) if self.info else None,
                "options": asdict(self.options), "counts": dict(self.counts), "events": list(self.events),
                "updated": round(time.time(), 3)}

    def _write_status(self) -> None:
        if not self.status_path:
            return
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.status(), indent=1))
        os.replace(tmp, self.status_path)


async def build(host, link_addr: tuple[str, int], api: FaketandemAPI, options: Options, *,
                status_path: Path | None = None, keystore_path: Path | None = None, transport: str = "") -> FakeMobi:
    """A FakeMobi on `host` (a Bumble Host on netsim or a LocalLink), its GATT table from faketandem's hello."""
    from bumble.device import Device, DeviceConfiguration
    from bumble.hci import Address
    from bumble.keys import JsonKeyStore
    hello = await fetch_hello(*link_addr)
    name = options.name or hello.get("name") or "Tandem Mobi"
    address = options.address or default_address(name)
    irk = hashlib.sha256(b"controlx2-test-harness fake mobi irk " + name.encode()).digest()[:16]   # stable per name
    config = DeviceConfiguration(name=name, address=Address(address), gap_service_enabled=False,
                                 gatt_service_enabled=False, irk=irk)
    device = Device(config=config, host=host)
    if keystore_path is not None:
        device.keystore = JsonKeyStore("fake-mobi", str(keystore_path))
    return FakeMobi(device, hello, link_addr, api, options, status_path=status_path, transport=transport)


__all__ = ["FakeMobi", "Options", "build", "advertising_payload", "default_address", "PAIRING_STATES",
           "PAIR_STEP_1", "PAIR_STEP_2"]
