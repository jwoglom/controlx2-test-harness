import json
import unittest

from PIL import Image

from unittest import mock

from harness import report
from harness.report import Run, render_comment, render_html, result_doc, verdict_of, write_result, md_to_html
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

    def review(self, r: Run, verdict="works") -> None:
        (r.path / "highlights.json").write_text(json.dumps({
            "verdict": verdict, "summary": "The **card** is right.",
            "highlights": [{"screenshot": "screenshots/001-android-home.png", "caption": "The [home] card | 0.2"},
                           {"screenshot": "screenshots/999-gone.png", "caption": "gone"}]}))

    def test_the_review_leads(self):
        r = self.make_run()
        r.finish("partial", "15 of 15.")
        self.assertEqual(verdict_of(r), "inconclusive")
        self.review(r)
        self.assertEqual(verdict_of(r), "works")
        md, files = render_comment(r, run_url="https://example.invalid/run/1")
        self.assertIn("#### ✅ Works as expected", md)
        self.assertIn("![The home card \\| 0.2](./screenshots/001-android-home.png)<br><sub>The [home] card \\| 0.2</sub>", md)
        self.assertIn("1 of 2 screenshots", md)
        self.assertEqual([f.name for f in files], ["001-android-home.png"])
        self.assertIn("Works as expected", render_html(r).read_text())
        r.update_meta(scripted={"status": "failed"})
        self.assertEqual(verdict_of(r), "broken")            # the review cannot overrule a failed stage

    def test_screenshots_in_the_comment(self):
        r = self.make_run()
        r.finish("passed", "ok")
        self.review(r)
        out = self.tmp / "out"
        with mock.patch.dict("os.environ", {"CH_UPLOAD_TOKEN": "", "CH_UPLOAD_REPO": "a/b", "GITHUB_ACTIONS": ""}):
            write_result(r, out)
        self.assertNotIn("./screenshots/001", (out / "comment.md").read_text())      # captions alone on a PR
        self.assertIn("(./screenshots/001-android-home.png)", (r.path / "comment.md").read_text())
        with mock.patch.dict("os.environ", {"CH_UPLOAD_TOKEN": "t", "CH_UPLOAD_REPO": "a/b"}), \
                mock.patch.object(report, "upload_assets", lambda files, t, repo: {f: "https://x.invalid/1" for f in files}):
            write_result(r, out)
            self.assertIn("(https://x.invalid/1)", (out / "comment.md").read_text())
            self.assertEqual((out / "comment.md").read_text(), (r.path / "comment.md").read_text())
            write_result(r, out, body="See ![it](./screenshots/002-pump-link.png)")
            self.assertEqual((out / "comment.md").read_text(), "See ![it](https://x.invalid/1)\n")
            with self.assertRaises(HarnessError):
                write_result(r, out, body="![no](./screenshots/404.png)")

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
        self.assertIn("<tr><th>A</th></tr><tr><td>1</td></tr>", md_to_html("| A |\n|---|\n| 1 |"))
        self.assertIn("<p><b>Bug</b></p><ul><li>x</li></ul>", md_to_html("**Bug**\n- x"))


if __name__ == "__main__":
    unittest.main()
