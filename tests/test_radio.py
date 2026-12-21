import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness import radio
from harness.config import CONFIG
from harness.util import HarnessError

# netsimd's log lines as it writes them (made-up ports and names).
LOG = """
netsimd I 12-09 08:46:49.550 daemon/src/events.rs:120 - DeviceAdded(DeviceAdded { id: 1, name: "ch-radio", builtin: false, device_stats: NetsimDeviceStats { device_id: Some(1) } })
netsimd I 12-09 08:46:49.551 daemon/src/events.rs:120 - DeviceAdded(DeviceAdded { id: 2, name: "socket-127.0.0.1:40001", builtin: false })
netsimd I 12-09 08:46:50.000 daemon/src/events.rs:120 - DeviceAdded(DeviceAdded { id: 3, name: "ch-scan", builtin: false })
netsimd I 12-09 08:46:54.000 daemon/src/events.rs:120 - DeviceRemoved(DeviceRemoved { id: 3, name: "ch-scan", builtin: false })
"""


class Pure(unittest.TestCase):
    def test_devices_from_log(self):
        self.assertEqual(radio.devices_from_log(LOG), ["ch-radio", "socket-127.0.0.1:40001"])
        self.assertEqual(radio.devices_from_log(""), [])

    def test_hci_port_of(self):
        self.assertEqual(radio.hci_port_of("/sdk/emulator/netsimd --hci-port 40002 --logtostderr"), 40002)
        self.assertEqual(radio.hci_port_of("/sdk/emulator/netsimd --hci-port=40003"), 40003)
        self.assertEqual(radio.hci_port_of("/sdk/emulator/netsimd -s startup --no-cli-ui"), 0)

    def test_bumble_transport(self):
        self.assertEqual(radio.bumble_transport(40004, "fake-pump"), "android-netsim:127.0.0.1:40004,name=fake-pump")

    def test_ini_file_and_port(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TMPDIR": d, "XDG_RUNTIME_DIR": d}
            with mock.patch.dict(os.environ, env), mock.patch.dict(CONFIG.values, {"CH_RADIO_INSTANCE": "0"}):
                self.assertEqual(radio.ini_file(), Path(d) / "netsim.ini")
                self.assertEqual(radio.published_grpc_port(), 0)
                (Path(d) / "netsim.ini").write_text("grpc.port=40005\n")
                self.assertEqual(radio.published_grpc_port(), 40005)
                (Path(d) / "netsim.ini").write_text("something=else\n")
                self.assertEqual(radio.published_grpc_port(), 0)

    def test_instance(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"TMPDIR": d, "XDG_RUNTIME_DIR": d}):
                with mock.patch.dict(CONFIG.values, {"CH_RADIO_INSTANCE": "7"}):
                    self.assertEqual(radio.ini_file(), Path(d) / "netsim_7.ini")
                    (Path(d) / "netsim.ini").write_text("grpc.port=40008\n")       # the default instance's
                    self.assertEqual(radio.published_grpc_port(), 0)
                    (Path(d) / "netsim_7.ini").write_text("grpc.port=40009\n")
                    self.assertEqual(radio.published_grpc_port(), 40009)
                for bad in ("1", "-2"):
                    with mock.patch.dict(CONFIG.values, {"CH_RADIO_INSTANCE": bad}), self.assertRaises(HarnessError):
                        radio.ini_file()

    def test_text_values(self):
        self.assertEqual(radio._text(b"Fake 0000"), "Fake 0000")
        self.assertEqual(radio._text(b"M"), "")                # a one-byte value is a number (a battery level)
        self.assertEqual(radio._text(b"\x00\x01"), "")
        self.assertEqual(radio._text(b"\xff\xfe"), "")


class RadioState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._saved = CONFIG.values.get("CH_BUILD_DIR")
        CONFIG.values["CH_BUILD_DIR"] = str(self.tmp / "build")
        self.env = mock.patch.dict(os.environ, {"TMPDIR": str(self.tmp), "XDG_RUNTIME_DIR": str(self.tmp)})
        self.env.start()
        self.instance = mock.patch.dict(CONFIG.values, {"CH_RADIO_INSTANCE": "0"})
        self.instance.start()

    def tearDown(self):
        self.instance.stop()
        self.env.stop()
        CONFIG.values["CH_BUILD_DIR"] = self._saved
        self._tmp.cleanup()

    def test_not_running(self):
        r = radio.Radio()
        r.state_path = self.tmp / "radio.json"
        self.assertEqual(r.status(), {"running": False, "grpc_port": 0, "instance": 0})
        with self.assertRaises(HarnessError):
            r.scan(1)

    def test_netsimd_from_android_home(self):
        r = radio.Radio()
        exe = self.tmp / "sdk" / "emulator" / "netsimd"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        with mock.patch.dict(CONFIG.values, {"ANDROID_HOME": str(self.tmp / "sdk"), "CH_NETSIMD": ""}):
            self.assertEqual(r.netsimd_bin(), str(exe))
        with mock.patch.dict(CONFIG.values, {"CH_NETSIMD": "/x/netsimd"}):
            self.assertEqual(r.netsimd_bin(), "/x/netsimd")


if __name__ == "__main__":
    unittest.main()
