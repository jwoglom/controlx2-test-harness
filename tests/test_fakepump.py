"""The fake Mobi: framing, adverts, the radio guard, and the bridge end to end on an in-process link against a
stand-in for faketandem (tests/fakepump_stub.py). No faketandem binary, no netsim, no radio."""
import asyncio
import tempfile
import unittest
from pathlib import Path

from harness.fakepump import STEP_BYTE, frames, pairing_state
from harness.fakepump import radio
from harness.fakepump.peripheral import advertising_payload, default_address, manufacturer_bytes
from harness.fakepump.vgatt import full_uuid
from harness.util import HarnessError

try:
    import bumble  # noqa: F401
    HAVE_BUMBLE = True
except ImportError:
    HAVE_BUMBLE = False


class Frames(unittest.TestCase):
    # Known answers from pumpX2's tests (MIT, Copyright (c) 2022 James Woglom):
    # messages/src/test/java/com/jwoglom/pumpx2/pump/messages/request/currentStatus/ApiVersionRequestTest.java and
    # .../response/currentStatus/ApiVersionResponseTest.java (testApiVersionResponseMobi).
    def test_api_version_request(self):
        self.assertEqual(frames.fragments(frames.encode(frames.API_VERSION_REQUEST, 2), 2),
                         [bytes.fromhex("0002200200382c")])

    def test_api_version_response(self):
        msg = frames.Reassembler().feed(bytes.fromhex("000421040403000500d7cc"))
        self.assertTrue(msg.crc_ok)
        self.assertEqual((msg.opcode, msg.tx_id), (0x21, 4))
        self.assertEqual(frames.api_version(msg.cargo), (3, 5))

    def test_fragments_count_down_and_rejoin(self):
        message = frames.encode(0x55, 7, bytes(range(48)))
        frags = frames.fragments(message, 7)
        self.assertEqual([f[0] for f in frags], [2, 1, 0])
        self.assertTrue(all(len(f) <= 20 for f in frags))
        asm = frames.Reassembler()
        self.assertEqual([asm.feed(f) is None for f in frags], [True, True, False])
        self.assertFalse(frames.Reassembler().feed(bytes([0, 7]) + message[:-1] + b"\x00").crc_ok)


class Adverts(unittest.TestCase):
    def test_step_byte_follows_the_state(self):
        for state, step in (("DiscoverableOnly", 0x10), ("PairStep1", 0x11), ("PairStep2", 0x12)):
            adv, scan, connectable = advertising_payload("Tandem Mobi 123", state, manufacturer_bytes(state))
            self.assertTrue(connectable)
            self.assertEqual(adv[-1], step)
            self.assertIn(bytes.fromhex("ff9d0500"), adv)          # 0x059D, little-endian
            self.assertIn(bytes.fromhex("020106"), adv)            # LE General Discoverable, no BR/EDR
            self.assertEqual(scan, bytes([16, 0x09]) + b"Tandem Mobi 123")
        adv, _, connectable = advertising_payload("Tandem Mobi 123", "NotDiscoverable",
                                                  manufacturer_bytes("NotDiscoverable"))
        self.assertFalse(connectable)
        self.assertIn(bytes.fromhex("020104"), adv)
        self.assertEqual(adv[-1], 0x10)
        self.assertLessEqual(len(adv), 31)

    def test_states(self):
        self.assertEqual(pairing_state("pairstep2"), "PairStep2")
        self.assertEqual(STEP_BYTE["PairStep1"], 0x11)
        with self.assertRaises(ValueError):
            pairing_state("Paired")

    def test_address_is_static_random_and_stable(self):
        a = default_address("Tandem Mobi 123")
        self.assertEqual(a, default_address("Tandem Mobi 123"))
        self.assertNotEqual(a, default_address("Tandem Mobi 456"))
        self.assertEqual(int(a[:2], 16) & 0xC0, 0xC0)

    def test_uuids(self):
        self.assertEqual(full_uuid("FDFB"), "0000fdfb-0000-1000-8000-00805f9b34fb")
        self.assertEqual(full_uuid("7B83FFF6-9F77-4E5C-8064-AAE2C24838B9"), "7b83fff6-9f77-4e5c-8064-aae2c24838b9")


class RadioGuard(unittest.TestCase):
    def test_only_netsim_on_this_machine(self):
        for bad in ("usb:0", "hci-socket:0", "serial:/dev/tty.usbmodem1", "vhci", "tcp-client:127.0.0.1:1234",
                    "android-netsim:192.168.1.20:8877", "android-netsim:_:8877,mode=controller",
                    "android-netsim:mode=controller", "android-emulator:localhost:8554", ""):
            with self.assertRaises(HarnessError, msg=bad):
                radio.parse(bad)
        self.assertEqual(radio.parse("android-netsim"), (None, None, {}))
        self.assertEqual(radio.parse("android-netsim:localhost:8877,name=x"), ("localhost", 8877, {"name": "x"}))
        self.assertEqual(radio.parse("android-netsim:instance=3"), (None, None, {"instance": "3"}))

    def test_default_instance_is_the_harness_radio(self):
        """With no instance named, the fake Mobi goes on the radio's (CH_RADIO_INSTANCE), the phone's air."""
        from unittest import mock
        from harness.config import CONFIG
        seen = []

        def port(n):
            seen.append(n)
            return 40010

        with mock.patch.object(radio, "grpc_port", side_effect=port):
            with mock.patch.dict(CONFIG.values, {"CH_RADIO_INSTANCE": "7"}):
                self.assertEqual(radio.resolve("android-netsim", "fake-mobi"),
                                 "android-netsim:localhost:40010,name=fake-mobi")
                radio.resolve("android-netsim:instance=3", "fake-mobi")
            with mock.patch.dict(CONFIG.values, {"CH_RADIO_INSTANCE": "0"}):
                radio.resolve("android-netsim", "fake-mobi")
        self.assertEqual(seen, [7, 3, 0])


@unittest.skipUnless(HAVE_BUMBLE, "bumble is not installed")
class Bridge(unittest.IsolatedAsyncioTestCase):
    """The fake Mobi and Bumble centrals on one LocalLink, faketandem stood in for by StubPump."""

    async def asyncSetUp(self):
        from tests.fakepump_stub import StubPump
        asyncio.get_running_loop().slow_callback_duration = 5    # the test loop runs in debug mode: Bumble is slow
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pump = StubPump("PairStep2")
        await self.pump.start()
        self.mobi = None

    async def asyncTearDown(self):
        if self.mobi is not None:
            await self.mobi.stop()
        await self.pump.stop()
        self._tmp.cleanup()

    async def start_mobi(self, centrals: int = 1, **options):
        from harness.fakepump.api import FaketandemAPI
        from harness.fakepump.peripheral import Options, build
        hosts = radio.local_link(1 + centrals)
        self.mobi = await build(hosts[0][1], ("127.0.0.1", self.pump.link_port),
                                FaketandemAPI(f"http://127.0.0.1:{self.pump.api_port}"),
                                Options(poll_interval=0.05, **options), keystore_path=self.tmp / "bonds.json",
                                status_path=self.tmp / "bridge.json")
        await self.mobi.start()
        return [h for _, h in hosts[1:]]

    def central(self, host, address: str = "F1:0B:E0:00:00:01"):
        from bumble.device import Device, DeviceConfiguration
        from bumble.hci import Address
        from harness.fakepump.probe import pairing_config
        d = Device(config=DeviceConfiguration(name="central", address=Address(address)), host=host)
        d.pairing_config_factory = lambda _c: pairing_config(sc=True)
        return d

    async def wait(self, pred, what: str, timeout: float = 3.0):
        for _ in range(int(timeout / 0.02)):
            if pred():
                return
            await asyncio.sleep(0.02)
        self.fail(f"timed out: {what}")

    async def test_the_watchs_way_bond_disconnect_reconnect_exchange(self):
        from harness.fakepump import probe
        (host,) = await self.start_mobi()
        result = await probe.run(self.central(host), flow="rebond", step=0x12, timeout=5, need_name=False,
                                 say=lambda _s: None)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["advert"]["step"], "0x12")
        self.assertTrue(result["bond"]["just_works"])
        self.assertTrue(result["reconnect"]["encrypted"])
        api, pump_version = result["exchange"]["requests"]
        self.assertEqual(api["api_version"], "3.5")
        self.assertEqual(len(pump_version["response_fragments"]), 3)       # 53 bytes at 18 a notification
        await self.wait(lambda: [e[0] for e in self.pump.log].count("detached") == 2, "both links closed")
        kinds = [e[0] for e in self.pump.log]
        self.assertEqual(kinds.count("attach"), 2)                        # one per BLE connection
        self.assertIn(("subscribe", CURRENT_STATUS_8, True), self.pump.log)
        self.assertEqual(self.pump.state, "PairStep2")                    # keep: faketandem's own state machine
        await self.wait(lambda: self.mobi.advertising.get("on"), "advertising again")

    async def test_mtu_follows_the_link(self):
        from harness.fakepump import probe
        (host,) = await self.start_mobi()
        result = await probe.run(self.central(host), flow="simple", mtu=185, timeout=5, need_name=False,
                                 say=lambda _s: None)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["exchange"]["att_mtu"], 185)
        self.assertEqual(len(result["exchange"]["requests"][1]["response_fragments"]), 1)
        self.assertEqual(self.pump.mtus[0], 23)
        self.assertIn(185, self.pump.mtus)

    async def test_after_bond_disconnect_policy(self):
        from harness.fakepump import probe
        (host,) = await self.start_mobi(after_bond_disconnect="NotDiscoverable")
        result = await probe.run(self.central(host), flow="rebond", timeout=2, need_name=False, say=lambda _s: None)
        self.assertFalse(result["ok"])
        self.assertEqual(self.pump.state, "NotDiscoverable")
        # On netsim the reconnect finds nothing connectable (verified there). Bumble's software controller connects
        # to any advert, so here faketandem refuses the link (not_discoverable) and the bridge drops the central.
        self.assertIn(result["failed_at"], ("reconnect", "encrypt with the bond's key", "exchange"))
        await self.wait(lambda: self.mobi.advertising.get("on"), "advertising again")
        self.assertFalse(self.mobi.advertising["connectable"])

    async def test_require_encryption(self):
        from harness.fakepump import probe
        (host,) = await self.start_mobi(require_encryption=True)
        result = await probe.run(self.central(host), flow="open", timeout=5, need_name=False, say=lambda _s: None)
        self.assertFalse(result["ok"])
        self.assertIn("INSUFFICIENT_ENCRYPTION", result["error"])
        self.assertFalse(any(e[0] == "subscribe" for e in self.pump.log))

    async def test_faketandem_dropping_the_link_drops_the_central(self):
        a, = await self.start_mobi()
        central = self.central(a)
        await central.power_on()
        conn = await central.connect(self.mobi.device.random_address, timeout=5)
        gone = asyncio.get_running_loop().create_future()
        conn.on("disconnection", lambda reason: gone.done() or gone.set_result(reason))
        await self.wait(lambda: self.pump.attached is not None, "attached")
        self.pump.drop("radio_off")
        reason = await asyncio.wait_for(gone, 3)
        self.assertEqual(reason, 0x15)                                    # the remote's power off
        await asyncio.sleep(0.3)
        self.assertFalse(self.mobi.advertising["on"])                     # out of reach until the radio is back
        self.pump.radio_on = True
        await self.wait(lambda: self.mobi.advertising.get("on"), "advertising again")

    async def test_states_change_the_advert(self):
        await self.start_mobi()
        self.assertEqual(self.mobi.advertising["step"], "0x12")
        self.pump.state = "PairStep1"
        await self.wait(lambda: self.mobi.advertising.get("step") == "0x11", "step 0x11")
        self.pump.state = "NotDiscoverable"
        await self.wait(lambda: self.mobi.advertising.get("connectable") is False, "not connectable")

    async def test_one_bond_a_new_one_replaces_it(self):
        a, b = await self.start_mobi(centrals=2)
        for host, address in ((a, "F1:0B:E0:00:00:01"), (b, "F1:0B:E0:00:00:02")):
            central = self.central(host, address)
            await central.power_on()
            conn = await central.connect(self.mobi.device.random_address, timeout=5)
            await conn.pair()
            await conn.disconnect()
            await self.wait(lambda: self.mobi.connection is None, "disconnected")
        await self.wait(lambda: self.mobi.advertising.get("on"), "advertising again")
        bonds = [name for name, _ in await self.mobi.device.keystore.get_all()]
        self.assertEqual(bonds, ["F1:0B:E0:00:00:02"])


CURRENT_STATUS_8 = "7b83fff6"

if __name__ == "__main__":
    unittest.main()
