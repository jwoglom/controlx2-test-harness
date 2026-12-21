import importlib.util
import os
import unittest
from pathlib import Path
from unittest import mock

from tests.support import TempRuns

CI = Path(__file__).resolve().parent.parent / "ci"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), CI / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Finish(unittest.TestCase):
    def test_combine(self):
        combine = load("finish").combine
        ok, bad = {"status": "passed", "summary": "S."}, {"status": "failed", "summary": "F."}
        self.assertEqual(combine(ok, "passed", "A.", "ran"), ("passed", "S. A."))
        self.assertEqual(combine(bad, "passed", "A.", "ran"), ("failed", "F. A."))    # the agent cannot overrule a fail
        self.assertEqual(combine(ok, "failed", "A.", "ran")[0], "failed")
        self.assertEqual(combine(ok, "running", "", "ran")[0], "partial")
        self.assertEqual(combine(ok, "passed", "S.", "skipped")[0], "passed")
        self.assertEqual(combine(ok, "passed", "S.", "missing")[0], "partial")
        self.assertEqual(combine({"status": "error", "summary": "E."}, "error", "E.", "missing"), ("error", "E."))


class Inputs(unittest.TestCase):
    def test_prs(self):
        prs = load("inputs").prs
        self.assertEqual(prs("main", ""), [])
        self.assertEqual(prs("#7", "https://github.com/jwoglom/pumpX2/pull/9"), ["jwoglom/controlX2#7", "jwoglom/pumpX2#9"])


class Comment(unittest.TestCase):
    def test_only_our_own_older_comments_are_hidden(self):
        c = load("comment")
        mine = {"login": "bot"}
        comments = [{"id": 1, "node_id": "a", "body": c.MARKER, "user": mine}, {"id": 2, "node_id": "b", "body": "hi", "user": mine},
                    {"id": 3, "node_id": "c", "body": c.MARKER, "user": {"login": "else"}},
                    {"id": 4, "node_id": "d", "body": c.MARKER, "user": mine}]
        self.assertEqual(c.earlier(comments, comments[3]), ["a"])


class Prompt(TempRuns):
    def test_filled_in(self):
        d = self.tmp / "run"
        d.mkdir()
        (d / "run.json").write_text('{"tested": [{"repo": "a/b", "sha": "' + "c" * 40 + '", "ref": "main"}]}')
        text = load("agent-prompt").build(d, "15", "the bolus screen")
        self.assertNotIn("{{", text)
        self.assertIn("a/b at cccccccccccc (main)", text)
        self.assertIn("the bolus screen", text)


if __name__ == "__main__":
    unittest.main()
