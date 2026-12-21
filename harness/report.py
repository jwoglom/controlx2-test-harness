"""Test-run bookkeeping and reporting.

A *run* is a directory under runs/ with numbered screenshots (screenshots/NNN-label.png), a step log (steps.jsonl)
and run.json. From a run the harness renders:

  * report.html: one self-contained page (inline CSS, screenshots as data: URIs, no script)
  * comment.md: the verdict and summary as markdown, for a PR comment
  * osaid-review-result/: the generic result contract review.osaidprojects.org reads (result.json beside
    report.html and comment.md; the workflow uploads the folder as the `osaid-review-result` artifact)

Run layout and the Run class follow jwoglom/trio-test-harness's harness/report.py.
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
from pathlib import Path

from .config import CONFIG
from .util import HarnessError, log, now_slug, read_json, write_json

VERDICTS = ("works", "broken", "inconclusive")
VERDICT_LABEL = {"works": "Works as expected", "broken": "Not working as expected", "inconclusive": "Inconclusive"}
STATUS_TO_VERDICT = {"passed": "works", "failed": "broken"}
DEVICE_LABEL = {"android": "Android emulator", "pump": "Simulated pump (faketandem)",
                "radio": "Bluetooth radio (netsim)"}
FOOTER = "<sub>An emulator and a simulated pump with made-up data only. Draft engineering, not medical advice.</sub>"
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

def _thumb_b64(png: Path, max_w: int = 480) -> str:
    from PIL import Image
    im = Image.open(png)
    if im.width > max_w:
        im = im.resize((max_w, int(im.height * max_w / im.width)))
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=82, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _inline_md(text: str) -> str:
    text = html.escape(text)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", text)


def md_to_html(md: str) -> str:
    """Just enough markdown for an agent's summary: headings, paragraphs, "- " bullets, **bold**, `code`."""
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
        elif lines:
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
table{{border-collapse:collapse;width:100%}} td{{border-bottom:1px solid var(--line);padding:6px 8px;vertical-align:top;word-break:break-word}}
.ok td:nth-child(2){{color:#1a7f37}} .bad td:nth-child(2){{color:#cf222e;font-weight:600}} .none td{{color:var(--muted)}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:12px}}
figure{{margin:0;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;display:flex;flex-direction:column}}
.frame{{aspect-ratio:9/19.5;background:#000;display:flex;align-items:center;justify-content:center}}
.frame img{{width:100%;height:100%;object-fit:contain}}
figure.note{{align-self:start;border-left:3px solid var(--line)}}
figcaption{{padding:8px 10px;font-size:13px;display:flex;flex-direction:column;gap:2px}}
figcaption em{{font-style:normal;font-size:11px;color:var(--muted)}} figcaption span{{color:var(--muted)}} time{{color:var(--muted);font-size:11px}}
.foot{{color:var(--muted);font-size:12px;margin-top:24px}}
</style></head><body><main>
<h1>{html.escape(title)}</h1><span class="status">{html.escape(status)}</span>
<dl>{fact_html}</dl>
<p class="summary">{html.escape(meta.get('summary', ''))}</p>
{agent}
{stages}
<h2>Steps</h2>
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


def render_comment(run: Run, verdict: str, summary: str, *, run_url: str = "") -> str:
    """The run as a PR comment. Screenshots are only in the run's artifact: this repository is private, so an image
    hosted from it would not show to a reader of a public PR."""
    meta = run.meta
    lines = [f"### controlX2 test: {VERDICT_LABEL.get(verdict, verdict).lower()}", "", summary.strip() or "(no summary)", ""]
    for t in meta.get("tested", []):
        lines.append(f"- `{t.get('repo')}` @ `{t.get('sha', '?')[:12]}` ({t.get('ref', '')})")
    if run_url:
        lines.append(f"- [Run, report and screenshots]({run_url})")
    lines.append("")
    agent = run.path / "agent-summary.md"
    if agent.exists() and agent.read_text().strip():
        lines += ["#### What the agent found", "", agent.read_text().strip(), ""]
    rows = stage_rows(meta)
    if rows:
        lines += ["<details><summary>Scripted stages</summary>", "", "| Stage | Result | Detail |", "|---|---|---|"]
        lines += [f"| {n} | {r} | {_cell(d)} |" for n, r, d in rows]
        lines += ["", "</details>", ""]
    lines.append(FOOTER)
    return "\n".join(lines) + "\n"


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
                 run_url: str = "") -> Path:
    """The osaid-review-result folder: result.json, report.html, comment.md. The verdict defaults from the run's
    status (passed: works, failed: broken, else inconclusive)."""
    meta = run.meta
    verdict = verdict or STATUS_TO_VERDICT.get(meta.get("status", ""), "inconclusive")
    summary = summary if summary is not None else (meta.get("summary") or "")
    doc = result_doc(verdict, summary, meta.get("tested", []))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = run.path / "report.html"
    if not report.exists():
        render_html(run)
    shutil.copyfile(report, out_dir / "report.html")
    (out_dir / "comment.md").write_text(render_comment(run, verdict, summary, run_url=run_url))
    write_json(out_dir / "result.json", doc)
    log(f"wrote {out_dir}/result.json ({verdict})")
    return out_dir / "result.json"
