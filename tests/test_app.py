import unittest
import xml.etree.ElementTree as ET

from harness import app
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
