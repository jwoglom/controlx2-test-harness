import tempfile
import unittest
import unittest.mock
from pathlib import Path

from harness.android import AndroidEmulator, avd_env, check_serial, input_text_arg, parse_ui_xml
from harness.config import CONFIG
from harness.util import HarnessError

# A synthetic uiautomator dump in the shape a Compose screen gives (texts and descriptions, no resource ids).
DUMP = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node index="0" text="" resource-id="" class="android.widget.FrameLayout" content-desc="" clickable="false"
 enabled="true" bounds="[0,0][1080,2400]">
  <node index="0" text="Set up the app" resource-id="" class="android.widget.TextView" content-desc=""
   clickable="false" enabled="true" bounds="[48,200][1032,290]" />
  <node index="1" text="" resource-id="" class="android.view.View" content-desc="Continue" clickable="true"
   enabled="true" bounds="[48,2100][1032,2240]" />
  <node index="2" text="Next" resource-id="" class="android.widget.Button" content-desc="Go to the next step"
   clickable="true" enabled="false" bounds="[600,2250][1032,2350]" />
  <node index="3" text="" resource-id="" class="android.view.View" content-desc="" clickable="false"
   enabled="true" bounds="[0,0][10,10]" />
  <node index="4" text="Alerts" resource-id="" class="android.widget.Switch" content-desc="" clickable="true"
   checkable="true" checked="true" enabled="true" bounds="[48,400][1032,500]" />
</node></hierarchy>
UI hierchary dumped to: /dev/tty"""


class SerialGuard(unittest.TestCase):
    def test_emulators_only(self):
        self.assertEqual(check_serial("emulator-5554"), "emulator-5554")
        self.assertEqual(check_serial("emulator-15554"), "emulator-15554")
        for bad in ("", "emulator-", "R5CT10ABCDE", "192.168.1.20:5555", "localhost:5555", "emulator-5554 ",
                    "emulator-55a4"):
            with self.assertRaises(HarnessError, msg=bad):
                check_serial(bad)


class UiTree(unittest.TestCase):
    def test_parse(self):
        nodes = parse_ui_xml(DUMP)
        self.assertEqual([n.label for n in nodes], ["Set up the app", "Continue", "Go to the next step", "Alerts"])
        cont = nodes[1]
        self.assertEqual((cont.x, cont.y, cont.w, cont.h), (48, 2100, 984, 140))
        self.assertEqual(cont.center, (540, 2170))
        self.assertIn("clickable", cont.role)
        nxt = nodes[2]
        self.assertEqual(nxt.value, "Next")
        self.assertFalse(nxt.enabled)
        self.assertTrue(nxt.matches("next"))
        self.assertIn("checked", nodes[3].role)

    def test_no_hierarchy(self):
        with self.assertRaises(HarnessError):
            parse_ui_xml("ERROR: could not get idle state.")


class Reboot(unittest.TestCase):
    def emu(self, boot_ids):
        emu = AndroidEmulator()
        emu.assert_emulator = emu._settle = emu.logcat_stop = lambda: None
        emu.logcat_path = lambda: Path("logs/logcat.txt")
        emu.adb = unittest.mock.Mock()
        emu.logcat_start = unittest.mock.Mock()
        emu.booted = lambda: True
        emu.boot_id = unittest.mock.Mock(side_effect=boot_ids)
        return emu

    def test_waits_for_a_new_boot_and_keeps_the_log(self):
        emu = self.emu(["a", "a", "", "b"])              # still the old boot, adb not back, then the new one
        with unittest.mock.patch("harness.android.time.sleep"):
            emu.reboot()
        self.assertEqual(emu.boot_id.call_count, 4)
        emu.adb.assert_called_once_with("reboot", timeout=30)
        emu.logcat_start.assert_called_once_with(Path("logs/logcat.txt"), clear=False)


class UiXmlRetries(unittest.TestCase):
    """A dump with no root node (no window focused yet) is asked again, not taken as the end."""

    def emu(self, outs):
        import subprocess
        e = AndroidEmulator(5554)
        outs = list(outs)
        e.adb = lambda *a, **k: subprocess.CompletedProcess(a, 0, outs.pop(0) if len(outs) > 1 else outs[0], "")
        return e

    def test_null_root_then_a_tree(self):
        null = "ERROR: null root node returned by UiTestAutomationBridge.\n"
        with unittest.mock.patch("harness.android.time.sleep"):
            self.assertIn("<hierarchy", self.emu([null] * 4 + [DUMP]).ui_xml())

    def test_gives_up(self):
        with unittest.mock.patch("harness.android.time.sleep"), self.assertRaises(HarnessError):
            self.emu(["ERROR: null root node returned by UiTestAutomationBridge.\n"]).ui_xml()


class InputText(unittest.TestCase):
    def test_quoting(self):
        self.assertEqual(input_text_arg("abc"), "abc")
        self.assertEqual(input_text_arg("a b"), "a%sb")
        self.assertEqual(input_text_arg("it's"), "'it'\"'\"'s'")
        self.assertEqual(input_text_arg("5%"), "'5\\%'")
        with self.assertRaises(HarnessError):
            input_text_arg("café")


class AvdConfig(unittest.TestCase):
    def setUp(self):
        self._saved = dict(CONFIG.values)
        self._tmp = tempfile.TemporaryDirectory()
        CONFIG.values["ANDROID_AVD_HOME"] = self._tmp.name
        CONFIG.values["CH_AVD_NAME"] = "T"
        CONFIG.values["CH_AVD_DATA_SIZE"] = "2G"

    def tearDown(self):
        CONFIG.values.clear()
        CONFIG.values.update(self._saved)
        self._tmp.cleanup()

    def test_one_avd_home_for_both_tools(self):
        self.assertEqual(avd_env(), {"ANDROID_AVD_HOME": self._tmp.name})

    def test_data_partition_shrunk_once(self):
        cfg = Path(self._tmp.name) / "T.avd" / "config.ini"
        cfg.parent.mkdir()
        cfg.write_text("hw.lcd.density=420\ndisk.dataPartition.size = 6G\n")
        AndroidEmulator().tune_avd()
        AndroidEmulator().tune_avd()
        self.assertEqual(cfg.read_text(), "hw.lcd.density=420\ndisk.dataPartition.size=2G\nhw.keyboard=yes\n")


if __name__ == "__main__":
    unittest.main()
