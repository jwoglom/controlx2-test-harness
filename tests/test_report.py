import json
import unittest

from PIL import Image

from harness.report import Run, render_html, result_doc, write_result, md_to_html
from harness.util import HarnessError
from tests.support import TempRuns

SHA = "0123456789abcdef0123456789abcdef01234567"


class Report(TempRuns):
    def make_run(self) -> Run:
        r = Run.new("unit", {"platform": "android", "devices": ["android", "pump"],
                             "tested": [{"repo": "example/app", "sha": SHA, "ref": "main"}]})
        for name, size in (("android-home", (108, 240)), ("pump-link", (200, 228))):
            p = r.shot_path(name)
            Image.new("RGB", size, (30, 60, 90)).save(p)
            r.log_step("shot", name, p, device=name.split("-")[0])
        r.log_step("note", "a <b>note</b> & more")
        return r

    def test_current_and_steps(self):
        r = self.make_run()
        self.assertEqual(Run.current().path, r.path)
        self.assertEqual(len(r.steps()), 3)
        self.assertEqual(r.steps()[0]["screenshot"], "screenshots/001-android-home.png")
        self.assertEqual(r.shot_file(r.steps()[1]).name, "002-pump-link.png")

    def test_html_is_self_contained(self):
        r = self.make_run()
        r.finish("passed", "all good")
        page = render_html(r).read_text()
        self.assertIn("data:image/jpeg;base64,", page)
        self.assertNotIn("<script", page)
        self.assertNotIn("src=\"screenshots/", page)
        self.assertIn("a &lt;b&gt;note&lt;/b&gt; &amp; more", page)
        self.assertIn("Simulated pump", page)

    def test_result_contract(self):
        r = self.make_run()
        r.finish("failed", "it broke")
        out = self.tmp / "osaid-review-result"
        write_result(r, out, run_url="https://example.invalid/run/1")
        doc = json.loads((out / "result.json").read_text())
        self.assertEqual(doc, {"schema": 1, "verdict": "broken", "summary": "it broke",
                               "tested": [{"repo": "example/app", "sha": SHA}],
                               "report": "report.html", "comment": "comment.md"})
        self.assertTrue((out / "report.html").exists())
        self.assertIn("https://example.invalid/run/1", (out / "comment.md").read_text())

    def test_result_validation(self):
        with self.assertRaises(HarnessError):
            result_doc("fine", "", [])
        with self.assertRaises(HarnessError):
            result_doc("works", "", [{"repo": "a/b", "sha": "abc"}])
        self.assertEqual(result_doc("inconclusive", " x ", [])["summary"], "x")

    def test_finish_status(self):
        r = self.make_run()
        with self.assertRaises(HarnessError):
            r.finish("great")

    def test_markdown(self):
        html = md_to_html("## Verdict\nWorks.\n\n- one `code`\n- **two**\n\nplain <tag>")
        self.assertIn("<h3>Verdict</h3><p>Works.</p>", html)
        self.assertIn("<li>one <code>code</code></li><li><b>two</b></li>", html)
        self.assertIn("plain &lt;tag&gt;", html)


if __name__ == "__main__":
    unittest.main()
