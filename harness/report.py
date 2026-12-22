"""Test-run bookkeeping and reporting.

A *run* is a directory under runs/ with numbered screenshots (screenshots/NNN-label.png), a step log (steps.jsonl)
and run.json. From a run the harness renders:

  * report.html: one self-contained page (inline CSS, screenshots as data: URIs, no script)
  * comment.md: the verdict, the summary and the review's screenshots as markdown, for a PR comment
  * osaid-review-result/: the generic result contract review.osaidprojects.org reads (result.json beside
    report.html and comment.md; the workflow uploads the folder as the `osaid-review-result` artifact)

Run layout, the Run class, the report and the comment follow jwoglom/trio-test-harness's harness/report.py.
"""
from __future__ import annotations

import base64
import datetime as dt
import html
import io
import json
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from .config import CONFIG
from .util import HarnessError, log, now_slug, read_json, write_json

VERDICTS = ("works", "broken", "inconclusive")
VERDICT_LABEL = {"works": "✅ Works as expected", "broken": "❌ Not working as expected",
                 "inconclusive": "🟡 Inconclusive"}
STATUS_TO_VERDICT = {"passed": "works", "failed": "broken"}
DEVICE_LABEL = {"android": "Android emulator", "pump": "Simulated pump (faketandem)",
                "radio": "Bluetooth radio (netsim)"}
FOOTER = "<sub>An emulator and a simulated pump with made-up data only. Draft engineering, not medical advice.</sub>"
STATUS_ICON = {"passed": "✅", "failed": "❌"}
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def current_file() -> Path:
    """runs/.current: the run the commands record into when no --run or $CH_RUN names one."""
    return CONFIG.runs_dir / ".current"


class Run:
    def __init__(self, path: Path):
        self.path = Path(path).expanduser().resolve()
        self.shots = self.path / "screenshots"
        self.shots.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.path / "run.json"
        self.steps_path = self.path / "steps.jsonl"

    @classmethod
    def new(cls, name: str, meta: dict | None = None) -> "Run":
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", name).strip("-") or "run"
        r = cls(CONFIG.runs_dir / f"{now_slug()}-{slug}")
        m = {"name": name, "created": dt.datetime.now().isoformat(timespec="seconds"), "status": "running"}
        m.update(meta or {})
        write_json(r.meta_path, m)
        current_file().write_text(str(r.path))
        return r

    @classmethod
    def current(cls, path: str | None = None) -> "Run":
        path = path or os.environ.get("CH_RUN")
        if path:
            return cls(Path(path))
        cur = current_file()
        if cur.exists() and Path(cur.read_text().strip()).exists():
            return cls(Path(cur.read_text().strip()))
        raise HarnessError("no current run: create one with `ch run new <name>` or pass --run DIR")

    @property
    def meta(self) -> dict:
        return read_json(self.meta_path, {})

    def update_meta(self, **kw) -> None:
        m = self.meta
        m.update(kw)
        write_json(self.meta_path, m)

    def steps(self) -> list[dict]:
        if not self.steps_path.exists():
            return []
        return [json.loads(l) for l in self.steps_path.read_text().splitlines() if l.strip()]

    def shot_path(self, label: str) -> Path:
        slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", label).strip("-")[:60] or "shot"
        return self.shots / f"{len(list(self.shots.glob('*.png'))) + 1:03d}-{slug}.png"

    def log_step(self, action: str, note: str = "", screenshot: Path | None = None, **extra) -> dict:
        rec = {"t": dt.datetime.now().isoformat(timespec="seconds"), "action": action, "note": note}
        if screenshot:
            rec["screenshot"] = self.rel_shot(screenshot)
        rec.update({k: v for k, v in extra.items() if v is not None})
        with open(self.steps_path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
        return rec

    def rel_shot(self, screenshot: Path | str) -> str:
        sp = Path(screenshot).expanduser()
        try:
            return str(sp.resolve().relative_to(self.path))
        except ValueError:
            return f"screenshots/{sp.name}"

    def shot_file(self, step: dict) -> Path | None:
        rel = step.get("screenshot")
        if not rel:
            return None
        for cand in (self.path / rel, self.shots / Path(rel).name):
            if cand.exists():
                return cand
        return None

    def finish(self, status: str, summary: str = "") -> None:
        if status not in ("passed", "failed", "partial", "error"):
            raise HarnessError("status: passed, failed, partial or error")
        self.update_meta(status=status, summary=summary, finished=dt.datetime.now().isoformat(timespec="seconds"))


# ---------------- HTML -----------------

def _thumb_b64(png: Path, max_w: int = 640) -> str:
    from PIL import Image
    im = Image.open(png)
    if im.width > max_w:
        im = im.resize((max_w, int(im.height * max_w / im.width)))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=82, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def load_highlights(run: Run) -> dict | None:
    """The separate review's verdict, prose and chosen screenshots (at most 10; ci/highlights.py), if any."""
    try:
        doc = json.loads((run.path / "highlights.json").read_text())
    except (OSError, ValueError):
        return None
    doc["highlights"] = [h for h in doc.get("highlights", []) if (run.path / h.get("screenshot", "")).is_file()]
    return doc if doc.get("summary") and doc.get("verdict") in VERDICTS and doc["highlights"] else None


def verdict_of(run: Run) -> str:
    """works, broken or inconclusive: the review's, unless the scripted test failed (no Claude pass overrules that) or
    the harness's own setup did; without a review, from the run's status."""
    meta = run.meta
    scripted = (meta.get("scripted") or {}).get("status")
    if scripted == "error" or meta.get("status") == "error":
        return "inconclusive"
    if scripted == "failed":
        return "broken"
    hl = load_highlights(run)
    return hl["verdict"] if hl else STATUS_TO_VERDICT.get(meta.get("status", ""), "inconclusive")


def _highlights_html(run: Run, hl: dict) -> str:
    figs = "".join(
        f'<figure><div class="frame"><img src="{_thumb_b64(run.path / h["screenshot"])}" '
        f'alt="{html.escape(h.get("caption", ""))}"></div><figcaption><span>{html.escape(h.get("caption", ""))}</span>'
        '</figcaption></figure>' for h in hl["highlights"])
    return (f'<section class="highlights"><h2>{html.escape(VERDICT_LABEL[verdict_of(run)])}</h2>'
            f'<div class="prose">{md_to_html(hl["summary"])}</div><div class="hl-grid">{figs}</div></section><hr>')


def _inline_md(text: str) -> str:
    text = html.escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", text)


def md_to_html(md: str) -> str:
    """Just enough markdown for an agent's summary: headings, paragraphs, "- " bullets, tables, **bold**, `code`."""
    out = []
    for block in re.split(r"\n\s*\n", (md or "").strip()):
        lines = [l.rstrip() for l in block.splitlines() if l.strip()]
        if not lines:
            continue
        if lines[0].lstrip().startswith("#"):
            head = lines.pop(0).lstrip()
            level = min(4, len(head) - len(head.lstrip("#")) + 1)
            out.append(f"<h{level}>{_inline_md(head.lstrip('#').strip())}</h{level}>")
        if lines and all(l.lstrip().startswith(("- ", "* ")) or l.startswith("  ") for l in lines):
            items: list[str] = []
            for l in lines:
                if l.lstrip().startswith(("- ", "* ")):
                    items.append(l.lstrip()[2:])
                elif items:
                    items[-1] += " " + l.strip()
            out.append("<ul>" + "".join(f"<li>{_inline_md(i)}</li>" for i in items) + "</ul>")
        elif len(lines) > 1 and lines[0].lstrip().startswith("|") and re.fullmatch(r"[|:\-\s]+", lines[1]):
            rows = [[c.strip() for c in l.strip().strip("|").split("|")] for l in lines[:1] + lines[2:]]
            out.append("<table>" + "".join("<tr>" + "".join(f"<{'td' if i else 'th'}>{_inline_md(c)}</{'td' if i else 'th'}>"
                                                             for c in r) + "</tr>" for i, r in enumerate(rows)) + "</table>")
        elif lines:
            # a bold line straight above its bullets, as agents write them
            head = [l for l in lines if not l.lstrip().startswith(("- ", "* "))]
            items = lines[len(head):]
            if items and lines[:len(head)] == head:
                out.append(f"<p>{_inline_md(' '.join(l.strip() for l in head))}</p>"
                           "<ul>" + "".join(f"<li>{_inline_md(l.lstrip()[2:])}</li>" for l in items) + "</ul>")
            else:
                out.append(f"<p>{_inline_md(' '.join(l.strip() for l in lines))}</p>")
    return "".join(out)


def facts(meta: dict) -> list[tuple[str, str]]:
    rows = [("Platform", meta.get("platform", "?")), ("Devices", ", ".join(meta.get("devices", [])) or "?")]
    for t in meta.get("tested", []):
        rows.append((t.get("repo", "?"), f"{t.get('sha', '?')[:12]} {t.get('ref', '')}".strip()))
    for k, label in (("android", "Android"), ("pump", "Pump"), ("radio", "Bluetooth")):
        if isinstance(meta.get(k), dict) and meta[k].get("describe"):
            rows.append((label, meta[k]["describe"]))
    rows.append(("Started", meta.get("created", "?")))
    if meta.get("ci_url"):
        rows.append(("CI run", meta["ci_url"]))
    return rows


def render_html(run: Run, out: Path | None = None) -> Path:
    meta = run.meta
    steps = run.steps()
    title = meta.get("title") or f"controlX2 test: {meta.get('name', 'run')}"
    status = meta.get("status", "running")
    color = {"passed": "#1a7f37", "failed": "#cf222e", "error": "#cf222e"}.get(status, "#9a6700")
    cards = []
    for s in steps:
        dev = s.get("device", "")
        caption = (f'<figcaption><b>{html.escape(s.get("action", ""))}</b>'
                   f'{"<em>" + html.escape(DEVICE_LABEL.get(dev, dev)) + "</em>" if dev else ""}'
                   f'<span>{html.escape(s.get("note", ""))}</span><time>{html.escape(s.get("t", "")[11:19])}</time>'
                   '</figcaption>')
        shot = run.shot_file(s)
        if shot is not None:
            cards.append(f'<figure class="dev-{html.escape(dev or "phone")}"><div class="frame">'
                         f'<img src="{_thumb_b64(shot)}" alt="{html.escape(s.get("note", ""))}"></div>{caption}'
                         '</figure>')
        else:
            cards.append(f'<figure class="note">{caption}</figure>')
    fact_html = "".join(f"<dt>{html.escape(k)}</dt><dd>{html.escape(str(v))}</dd>" for k, v in facts(meta))
    agent = ""
    for name in ("agent-summary.md",):
        p = run.path / name
        if p.exists() and p.read_text().strip():
            agent = f'<section class="prose"><h2>Agent findings</h2>{md_to_html(p.read_text())}</section>'
    rows = "".join(f'<tr class="{ {"PASS": "ok", "not run": "none"}.get(r, "bad") }"><td>{html.escape(n)}</td>'
                   f'<td>{r.strip("*")}</td><td>{html.escape(d)}</td></tr>' for n, r, d in stage_rows(meta))
    stages = f"<h2>Scripted stages</h2><table>{rows}</table>" if rows else ""
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root{{--bg:#fff;--fg:#1f2328;--muted:#656d76;--card:#f6f8fa;--line:#d0d7de;--accent:{color}}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0d1117;--fg:#e6edf3;--muted:#8d96a0;--card:#161b22;--line:#30363d}}}}
body{{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:15px/1.45 -apple-system,system-ui,sans-serif}}
main{{max-width:1100px;margin:0 auto}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:20px 0 8px}}
.status{{display:inline-block;padding:2px 10px;border-radius:999px;background:var(--accent);color:#fff;font-size:13px;font-weight:600;text-transform:uppercase}}
dl{{display:grid;grid-template-columns:max-content 1fr;gap:4px 16px;margin:16px 0;padding:12px 16px;background:var(--card);border:1px solid var(--line);border-radius:8px}}
dt{{color:var(--muted)}} dd{{margin:0;word-break:break-word}}
.summary{{white-space:pre-wrap}} .prose p,.prose ul{{margin:0 0 10px}} code{{font-size:13px}}
table{{border-collapse:collapse;width:100%}} td,th{{text-align:left;border-bottom:1px solid var(--line);padding:6px 8px;vertical-align:top;word-break:break-word}}
.ok td:nth-child(2){{color:#1a7f37}} .bad td:nth-child(2){{color:#cf222e;font-weight:600}} .none td{{color:var(--muted)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px}}
figure{{margin:0;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;display:flex;flex-direction:column}}
.frame{{aspect-ratio:9/19.5;background:#000;display:flex;align-items:center;justify-content:center}}
.frame img{{width:100%;height:100%;object-fit:contain}}
figure.note{{align-self:start;border-left:3px solid var(--line)}}
figcaption{{padding:8px 10px;font-size:13px;display:flex;flex-direction:column;gap:2px}}
figcaption em{{font-style:normal;font-size:11px;color:var(--muted)}} figcaption span{{color:var(--muted)}} time{{color:var(--muted);font-size:11px}}
.highlights h2{{font-size:19px;margin:8px 0}} hr{{border:0;border-top:1px solid var(--line);margin:24px 0}}
.hl-grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:16px;margin-top:12px}}
.foot{{color:var(--muted);font-size:12px;margin-top:24px}}
</style></head><body><main>
<h1>{html.escape(title)}</h1><span class="status">{html.escape(status)}</span>
<dl>{fact_html}</dl>
<p class="summary">{html.escape(meta.get('summary', ''))}</p>
{_highlights_html(run, hl) if (hl := load_highlights(run)) else ''}
{agent}
{stages}
<h2>All steps</h2>
<section class="grid">{''.join(cards)}</section>
<p class="foot">Made by controlx2-test-harness on an emulator and a simulated pump with made-up data only: no real pump,
sensor or person. Draft engineering, not medical advice.</p>
</main></body></html>"""
    out = out or (run.path / "report.html")
    out.write_text(page)
    log(f"wrote {out} ({out.stat().st_size // 1024} KB)")
    return out


# ---------------- comment.md and the osaid-review result -----------------

MARK = {True: "PASS", False: "**FAIL**", None: "not run"}


def stage_rows(meta: dict) -> list[tuple[str, str, str]]:
    """(stage, result, detail) of the scripted test."""
    return [(s["name"], MARK[s.get("ok")], s.get("detail", "")) for s in meta.get("stages", [])]


def _cell(text: str) -> str:
    return " ".join(str(text).split()).replace("|", "\\|").replace("<", "&lt;")[:300]


def tested_rows(meta: dict) -> list[tuple[str, str, str]]:
    """(repository, commit, ref), plain names only: the list comes from the job that runs the change's own code."""
    return [tuple(re.sub(r"[^\w#./-]", "", str(t.get(k, "?")))[:100] for k in ("repo", "sha", "ref"))
            for t in meta.get("tested", [])]


def render_comment(run: Run, *, run_url: str = "", columns: int = 3) -> tuple[str, list[Path]]:
    """The PR comment (images at their ./screenshots/ paths) and the screenshots it shows, in order. Screenshots are
    only ever the review's picks; everything else is in the full report."""
    meta = run.meta
    status = meta.get("status", "running")
    lines = [f"### {STATUS_ICON.get(status, '🟡')} controlX2 test run", "",
             "- **Target:** Android emulator with a simulated Mobi  "]
    lines += [f"- **{repo.split('/')[-1]}:** `{sha[:12]}` {ref}  " for repo, sha, ref in tested_rows(meta)]
    lines.append(f"- **Result:** {status}")
    if run_url:
        lines.append(f"- **Full report:** {run_url}")
    if meta.get("summary"):
        lines += ["", meta["summary"].strip()]
    files: list[Path] = []
    hl = load_highlights(run)
    where = f"the [full report]({run_url})" if run_url else "the run's report"
    lines += ["", f"#### {VERDICT_LABEL[verdict_of(run)]}", ""]
    if hl:
        lines += [hl["summary"], ""]
        cells = []
        for h in hl["highlights"]:
            files.append(run.path / h["screenshot"])
            cap = _cell(html.escape(h.get("caption", "")))
            cells.append(f"![{re.sub(r'[][]', '', cap)}](./{h['screenshot']})<br><sub>{cap}</sub>")
        cols = min(columns, len(cells))
        lines += ["| " + " | ".join([" "] * cols) + " |", "|" + "---|" * cols]
        for i in range(0, len(cells), cols):
            row = cells[i:i + cols]
            lines.append("| " + " | ".join(row + [" "] * (cols - len(row))) + " |")
        total = sum(1 for s in run.steps() if s.get("screenshot"))
        lines += ["", f"<sub>{len(cells)} of {total} screenshots chosen by a separate review pass; all steps are in {where}.</sub>"]
    else:
        lines += [f"<sub>No screenshot review for this run; all steps and screenshots are in {where}.</sub>"]
    lines += ["", FOOTER]
    return "\n".join(lines) + "\n", files


def upload_assets(files: list[Path], token: str, repo: str) -> dict[Path, str]:
    """Uploads images as GitHub comment attachments and returns {file: URL}. GitHub takes these uploads from user tokens
    only, not App tokens, so CI uploads with a user's token (HARNESS_USER_PAT) and posts the comment as the App. The
    images belong to `repo` and show to whoever can read it."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}

    def call(req: urllib.request.Request, what: str) -> dict:
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise HarnessError(f"{what}: HTTP {e.code} {e.read()[:200].decode(errors='replace')}") from None
        except (OSError, ValueError) as e:
            raise HarnessError(f"{what}: {type(e).__name__}") from None

    repo_id = call(urllib.request.Request(f"https://api.github.com/repos/{repo}", headers=headers),
                   f"the upload token cannot read {repo}").get("id")
    urls: dict[Path, str] = {}
    for f in files:
        query = urllib.parse.urlencode({"name": f.name, "content_type": "image/png", "repository_id": repo_id})
        doc = call(urllib.request.Request(f"https://uploads.github.com/user-attachments/assets?{query}", method="POST",
                                          data=f.read_bytes(),
                                          headers={**headers, "Content-Type": "application/octet-stream"}),
                   f"uploading {f.name} failed")
        if not str(doc.get("url", "")).startswith("https://"):
            raise HarnessError(f"uploading {f.name} failed: no URL in the answer")
        urls[f] = doc["url"]
    return urls


def _warn(title: str, message: str) -> None:
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning title={title}::{message}", flush=True)     # an annotation only at the start of a line
    else:
        log(f"{title}: {message}")


def _without_images(md: str) -> str:
    """The comment without its ./screenshots/ images; each cell keeps its caption."""
    return re.sub(r"!\[[^\]]*\]\(\./screenshots/[^)]+\)(<br>)?", "", md)


def write_comment(run: Run, posted: Path, *, run_url: str = "", body: str | None = None) -> bool:
    """Writes the comment twice: `posted`, what a PR gets (the screenshots uploaded, or captions alone), and the run's own
    comment.md, attached to every CI run (the screenshots uploaded, or at their paths in the run's artifact). `body`
    replaces the generated text. True when the screenshots are in it."""
    if body is None:
        md, files = render_comment(run, run_url=run_url)
    else:
        md, files = body.rstrip() + "\n", []
        for rel in re.findall(r"!\[[^\]]*\]\(\./(screenshots/[^)\s]+)\)", body):
            f = run.shots / Path(rel).name
            if not f.is_file():
                raise HarnessError(f"the comment shows {rel}, which the run does not have")
            files += [f] if f not in files else []
    urls: dict[Path, str] = {}
    token, repo = os.environ.get("CH_UPLOAD_TOKEN"), os.environ.get("CH_UPLOAD_REPO")
    if files and token and repo:
        try:
            urls = upload_assets(files, token, repo)
        except HarnessError as e:
            _warn("Screenshots not uploaded", str(e))
    elif files:
        _warn("Screenshots not in the comment", "add the repository secret HARNESS_USER_PAT")
    shown = md
    for f, url in urls.items():
        shown = shown.replace(f"(./screenshots/{f.name})", f"({url})")
    complete = all(f in urls for f in files)
    where = f"the [full report]({run_url})" if run_url else "the run's report"
    (run.path / "comment.md").write_text(shown if complete else
                                         f"{shown}\n_The `./screenshots/` paths are in the run's artifact._\n")
    posted.write_text(shown if complete else
                      f"{_without_images(md)}\n_The screenshots could not be attached; they are in {where}._\n")
    return complete and bool(files)


def result_doc(verdict: str, summary: str, tested: list[dict]) -> dict:
    if verdict not in VERDICTS:
        raise HarnessError(f"verdict must be one of {', '.join(VERDICTS)}")
    clean = []
    for t in tested:
        if not t.get("repo") or not SHA_RE.match(t.get("sha", "")):
            raise HarnessError(f"tested entry needs repo and a 40-hex sha: {t!r}")
        clean.append({"repo": t["repo"], "sha": t["sha"]})
    return {"schema": 1, "verdict": verdict, "summary": summary.strip()[:4000], "tested": clean,
            "report": "report.html", "comment": "comment.md"}


def write_result(run: Run, out_dir: Path, *, verdict: str | None = None, summary: str | None = None,
                 run_url: str = "", body: str | None = None) -> Path:
    """The osaid-review-result folder: result.json, report.html, comment.md. The verdict defaults to verdict_of()."""
    meta = run.meta
    verdict = verdict or verdict_of(run)
    summary = summary if summary is not None else (meta.get("summary") or "")
    doc = result_doc(verdict, summary, meta.get("tested", []))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(render_html(run), out_dir / "report.html")
    write_comment(run, out_dir / "comment.md", run_url=run_url, body=body)
    write_json(out_dir / "result.json", doc)
    log(f"wrote {out_dir}/result.json ({verdict})")
    return out_dir / "result.json"
