import unittest
from pathlib import Path

from harness import e2e
from harness.driver import UINode
from harness.util import HarnessError

APP = "com.jwoglom.controlx2"


def node(label, pkg=APP, enabled=True, y=0, value=""):
    return UINode(label, value, "", "TextView", enabled, 0, y, 10, 10, pkg)


class Notifications(unittest.TestCase):
    """The shade of run 50936228477: controlX2's three notifications folded into one, above Android's own."""

    def test_the_bolus_notifications_own_expander(self):
        group, system = node("Expand", y=638), node("Expand", y=1179)
        folded = [node("ControlX2", y=638), group, node("Bolus Request", y=716), node("Bolus Initiated", y=788), system]
        self.assertIs(e2e.expander(folded, r"Bolus Request"), group)
        own = node("Expand", y=720)
        self.assertIs(e2e.expander([*folded, own], r"Bolus Request"), own)
        self.assertIsNone(e2e.expander([system], r"Bolus Request"))


class Screen(unittest.TestCase):
    def test_pick_whole_text_enabled_and_order(self):
        nodes = [node("Stop insulin", y=1), node("Deliver 0.25u bolus"), node("Deliver", enabled=False),
                 node("Stop insulin", y=2)]
        self.assertIsNone(e2e.pick(nodes, r"Deliver"))
        self.assertEqual(e2e.pick(nodes, r"Stop insulin").y, 1)
        self.assertEqual(e2e.pick(nodes, r"Stop insulin", last=True).y, 2)

    def test_bond_prompt_is_androids_not_the_apps(self):
        self.assertIsNone(e2e.bond_prompt([node("Pair with the pump"), node("Pair")], APP))
        s = "com.android.settings"
        got = e2e.bond_prompt([node("Pair"), node("Pair with Tandem Mobi 123?", s), node("Cancel", s), node("Pair", s)], APP)
        self.assertEqual((got.label, got.pkg), ("Pair", s))

    def test_crashes(self):
        log = ("x E AndroidRuntime: FATAL EXCEPTION: main\n"
               f"x E AndroidRuntime: Process: {APP}, PID: 1\n"
               "x E AndroidRuntime: java.lang.IllegalStateException: boom\n"
               "x E AndroidRuntime: FATAL EXCEPTION: main\nx E AndroidRuntime: Process: com.other, PID: 2\n")
        self.assertEqual(e2e.crashes(log, APP), ["java.lang.IllegalStateException: boom"])


class Stages(unittest.TestCase):
    def test_every_stage_has_a_method_and_an_earlier_need(self):
        seen = set()
        for s in e2e.STAGES:
            self.assertTrue(callable(getattr(e2e.Flow, s.name.lower().replace(" ", "_"))), s.name)
            self.assertTrue(not s.needs or s.needs in seen, s.name)
            seen.add(s.name)

    def test_readme_lists_the_stages(self):
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text()
        for s in e2e.STAGES:
            self.assertIn(f"| {s.name} | {s.what} |", readme)

    def test_with_needs(self):
        self.assertEqual(e2e.with_needs(["pairing steps"]), {"pairing steps", "pump found", "app starts"})
        with self.assertRaises(HarnessError):
            e2e.with_needs(["nope"])

    def test_verdict(self):
        r = e2e.Results([e2e.Result("a", True), e2e.Result("b", None)])
        self.assertEqual(r.verdict(), "partial")
        r.stages.append(e2e.Result("c", False, "why"))
        self.assertEqual(r.verdict(), "failed")
        self.assertIn("FAIL  c  why", r.table())


if __name__ == "__main__":
    unittest.main()
