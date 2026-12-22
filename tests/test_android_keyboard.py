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


if __name__ == "__main__":
    unittest.main()
