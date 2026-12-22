import unittest
from unittest import mock

from harness.android import AndroidEmulator


class HideKeyboard(unittest.TestCase):
    def pressed(self, shown: list[bool]) -> list[str]:
        emu, keys = AndroidEmulator(5554), []
        dumps = iter(f"  mInputShown={str(s).lower()}\n" for s in shown)
        with mock.patch.object(emu, "shell", side_effect=lambda *a, **k: next(dumps)), \
                mock.patch.object(emu, "key", side_effect=keys.append), mock.patch("harness.android.time.sleep"):
            emu.hide_keyboard()
        return keys

    def test_back_only_while_it_is_up(self):
        self.assertEqual(self.pressed([True, False]), ["KEYCODE_BACK"])
        self.assertEqual(self.pressed([False]), [])         # Back would leave the screen


class Terminate(unittest.TestCase):
    def test_waits_for_the_process_to_go(self):
        emu, answers, asked = AndroidEmulator(5554), iter(["", "2862\n", "2862\n", ""]), []
        with mock.patch.object(emu, "shell", side_effect=lambda cmd, **k: asked.append(cmd) or next(answers)), \
                mock.patch("harness.android.time.sleep"):
            emu.terminate("com.jwoglom.controlx2")
        self.assertEqual([a.split()[0] for a in asked], ["am", "pidof", "pidof", "pidof"])


if __name__ == "__main__":
    unittest.main()
