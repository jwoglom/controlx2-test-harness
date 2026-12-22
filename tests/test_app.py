import unittest
import xml.etree.ElementTree as ET
from unittest import mock

from harness import app, cli
from harness.util import HarnessError

REPO = "jwoglom/controlX2"


class Refs(unittest.TestCase):
    def test_prs(self):
        want = ("refs/pull/12/head", "jwoglom/controlX2#12")
        for spec in ("#12", "jwoglom/controlX2#12", "jwoglom/controlx2#12", "https://github.com/jwoglom/controlX2/pull/12",
                     "https://github.com/jwoglom/controlX2/pull/12/"):
            self.assertEqual(app.parse_ref(spec, REPO), want, spec)

    def test_branches(self):
        for spec in ("main", "feat/x-1", "v1.2.3", "a" * 40):
            self.assertEqual(app.parse_ref(spec, REPO), (spec, spec))

    def test_refused(self):
        for bad in ("", "-x", "a b", "a..b", "$(id)", "jwoglom/pumpX2#3", "https://example.com/x/y/pull/1", "main;id"):
            with self.assertRaises(HarnessError, msg=bad):
                app.parse_ref(bad, REPO)


class Reinstall(unittest.TestCase):
    def emu(self, times, installed=True):
        emu = mock.Mock()
        emu.installed.return_value = installed
        emu.updated_at.side_effect = times
        return emu

    def test_only_the_runs_own_build_and_never_an_uninstall(self):
        emu = self.emu(["2026-01-01 10:00:00", "2026-01-01 10:05:00"])
        self.assertEqual(app.reinstall(emu), "2026-01-01 10:05:00")
        emu.install.assert_called_once_with(app.build_dir() / app.APK, grant=True)
        emu.uninstall.assert_not_called()

    def test_an_update_android_did_not_record_fails(self):
        with self.assertRaises(HarnessError):
            app.reinstall(self.emu(["same", "same"]))

    def test_nothing_to_update(self):
        emu = self.emu([], installed=False)
        with self.assertRaises(HarnessError):
            app.reinstall(emu)
        emu.install.assert_not_called()

    def test_the_command_takes_no_path(self):
        with mock.patch("harness.app.reinstall") as did:
            self.assertNotEqual(cli.main(["app", "reinstall", "/tmp/other.apk"]), 0)
        did.assert_not_called()


class Build(unittest.TestCase):
    def test_key_names_every_commit(self):
        a, b = {"sha": "a" * 40}, {"sha": "b" * 40}
        self.assertNotEqual(app.build_key([a]), app.build_key([a, b]))
        self.assertIn("a" * 20, app.build_key([a]))

    def test_pinned_pumpx2(self):
        self.assertEqual(app.pinned_pumpx2('ext {\n  pumpx2_version = "1.2.3"\n}'), "1.2.3")

    def test_prefs_xml(self):
        root = ET.fromstring(app.prefs_xml({"a": True, "n": 5, "s": "x<&y"}).split("?>", 1)[1])
        self.assertEqual([(e.tag, e.get("name"), e.get("value"), e.text) for e in root],
                         [("boolean", "a", "true", None), ("long", "n", "5", None), ("string", "s", None, "x<&y")])


if __name__ == "__main__":
    unittest.main()
