"""controlX2 itself: check it out at a branch, tag, commit or PR, build the phone app, seed its settings, read its
debug API.

    ch app checkout [--controlx2 REF] [--pumpx2 REF]    clone and check out (REF: branch, tag, sha, #N, owner/repo#N, URL)
    ch app key                                         what a build is cached under (CI: one build per commit)
    ch app build                                       ./gradlew :mobile:assembleDebug -> build/app/controlx2-debug.apk
    ch app install APK | seed | launch                 on the emulator
    ch app api PATH                                    GET the app's own debug API, e.g. /api/pump/current

A PR is tested at its head, as its author pushed it; `#N + #M` tests two merged together, a merge nobody else sees. With --pumpx2 the pumpX2 library is built from that ref into
~/.m2 and controlX2 is built against it (its own `use_local_pumpx2` switch); otherwise controlX2 uses the pumpX2
release its build.gradle pins.

The seeded settings are the few a person would set by hand on a test phone: no update check (it posts usage data to
a real server, and a test is not a user) and the debug HTTP API on, with a password made up for the run. The API is
reached only through `adb forward` on 127.0.0.1.
"""
from __future__ import annotations

import base64
import json
import re
import secrets
import shutil
import time
import urllib.error
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

from .config import CONFIG
from .util import HarnessError, log, read_json, run, tmp_path, write_json

APK = "controlx2-debug.apk"
KEY_VERSION = "v1"                      # bump to rebuild every cached apk
PREFS_FILE = "shared_prefs/WearX2.xml"
PERMISSIONS = ("android.permission.BLUETOOTH_SCAN", "android.permission.BLUETOOTH_CONNECT",
               "android.permission.ACCESS_COARSE_LOCATION", "android.permission.POST_NOTIFICATIONS")
API_USER = "harness"
REF_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]+$")
PR_RE = re.compile(r"^(?:(?:https://github\.com/)?([\w.-]+/[\w.-]+?)(?:/pull/|#)|#)(\d+)/?$")


# ---------------- checkout ----------------

def parse_ref(spec: str, repo: str) -> tuple[str, str]:
    """(git ref to fetch, how to show it) for a branch, tag, sha, `#N`, `owner/repo#N` or PR link of `repo`."""
    spec = (spec or "").strip()
    m = PR_RE.match(spec)
    if m:
        named = m.group(1)
        if named and named.lower() != repo.lower():
            raise HarnessError(f"{spec!r} is a PR of {named}, not of {repo}")
        return f"refs/pull/{m.group(2)}/head", f"{repo}#{m.group(2)}"
    if not REF_RE.match(spec):
        raise HarnessError(f"{spec!r} is not a branch, tag, commit or PR of {repo}")
    return spec, spec


def split_refs(spec: str) -> list[str]:
    """`A + B`: refs to test merged together; a single ref is a list of one."""
    parts = [p.strip() for p in (spec or "").split("+")]
    if len(parts) > 1 and not all(parts):
        raise HarnessError(f"{spec!r}: an empty ref beside a +")
    return parts


def _checkout_merged(repo: str, specs: list[str], dest: Path) -> dict:
    """The refs merged in order, in this checkout only. A conflict fails the run."""
    refs = [parse_ref(s, repo) for s in specs]
    git = ["git", "-C", str(dest)]
    run([*git, "fetch", "-q", "--no-tags", "origin", *(f"+{r}:refs/combine/{i}" for i, (r, _) in enumerate(refs))],
        timeout=900)                                           # full history: a merge needs the common ancestor
    shas = [run([*git, "rev-parse", f"refs/combine/{i}"], quiet=True).stdout.strip() for i in range(len(refs))]
    run([*git, "checkout", "-q", "--force", "--detach", shas[0]], timeout=300)
    for sha in shas[1:]:
        run([*git, "-c", "user.name=James Woglom", "-c", "user.email=192620+jwoglom@users.noreply.github.com",
             "merge", "-q", "--no-ff", "--no-edit", sha], timeout=300)
    head = run([*git, "rev-parse", "HEAD"], quiet=True).stdout.strip()
    for (_, shown), sha in zip(refs, shas):
        log(f"app: {repo} {shown} is {sha[:12]}")
    log(f"app: merged as {head[:12]}")
    return {"repo": repo, "sha": head, "ref": "-and-".join(shown for _, shown in refs)}


def _checkout(repo: str, spec: str, dest: Path) -> dict:
    specs = split_refs(spec)
    if len(specs) == 1:
        ref, shown = parse_ref(spec, repo)
    if not (dest / ".git").exists():
        dest.mkdir(parents=True, exist_ok=True)
        run(["git", "init", "-q", str(dest)])
        run(["git", "-C", str(dest), "remote", "add", "origin", f"https://github.com/{repo}.git"])
    if len(specs) > 1:
        return _checkout_merged(repo, specs, dest)
    run(["git", "-C", str(dest), "fetch", "-q", "--depth", "1", "origin", ref], timeout=900)
    run(["git", "-C", str(dest), "checkout", "-q", "--force", "--detach", "FETCH_HEAD"], timeout=300)
    sha = run(["git", "-C", str(dest), "rev-parse", "HEAD"], quiet=True).stdout.strip()
    log(f"app: {repo} {shown} is {sha[:12]}")
    return {"repo": repo, "sha": sha, "ref": shown}


def checkout(controlx2: str = "", pumpx2: str = "") -> list[dict]:
    tested = [_checkout(CONFIG.get("CH_CONTROLX2_REPO"), controlx2 or CONFIG.get("CH_CONTROLX2_REF"),
                        CONFIG.path("CONTROLX2_DIR"))]
    if pumpx2:
        tested.append(_checkout(CONFIG.get("CH_PUMPX2_REPO"), pumpx2, CONFIG.path("PUMPX2_DIR")))
    build_dir().mkdir(parents=True, exist_ok=True)
    write_json(tested_path(), tested)
    return tested


def build_dir() -> Path:
    return CONFIG.build_dir / "app"


def tested_path() -> Path:
    return build_dir() / "tested.json"


def tested() -> list[dict]:
    """What `ch app checkout` checked out: [{repo, sha, ref}], controlX2 first."""
    out = read_json(tested_path(), [])
    if not out:
        raise HarnessError("nothing checked out yet: ch app checkout")
    return out


def pinned_pumpx2(gradle: str) -> str:
    m = re.search(r'pumpx2_version\s*=\s*"([^"]+)"', gradle)
    return m.group(1) if m else ""


def build_key(repos: list[dict]) -> str:
    """One name per combination of commits, so CI builds each only once."""
    parts = [r["sha"][:20] for r in repos]
    return "-".join(["controlx2-apk", KEY_VERSION, *parts])


# ---------------- build ----------------

def _gradle(cwd: Path, *args: str, timeout: int = 3600) -> None:
    gradlew = cwd / "gradlew"
    gradlew.chmod(0o755)
    run([str(gradlew), "--console=plain", *args], cwd=cwd, capture=False, timeout=timeout,
        env={"ANDROID_HOME": str(CONFIG.path("ANDROID_HOME"))})


def _use_local_pumpx2(cx2: Path, px2: Path) -> None:
    m = re.search(r'^version\s*=\s*"([^"]+)"', (px2 / "build.gradle").read_text(), re.M)
    if not m:
        raise HarnessError("no version in pumpX2's build.gradle")
    _gradle(px2, ":shared:publishToMavenLocal", ":messages:publishToMavenLocal", ":androidLib:publishToMavenLocal")
    g = cx2 / "build.gradle"
    g.write_text(re.sub(r'(pumpx2_version\s*=\s*)"[^"]+"', rf'\g<1>"{m.group(1)}"', g.read_text(), count=1))
    log(f"app: controlX2 builds against pumpX2 {m.group(1)} from {px2}")


def build() -> Path:
    repos = tested()
    cx2 = CONFIG.path("CONTROLX2_DIR")
    props = cx2 / "local.properties"                 # its build.gradle reads this file and fails without it
    args = [":mobile:assembleDebug"]
    if len(repos) > 1:
        _use_local_pumpx2(cx2, CONFIG.path("PUMPX2_DIR"))
        args.append("-Duse_local_pumpx2=true")
    if not props.exists():
        props.write_text(f"sdk.dir={CONFIG.path('ANDROID_HOME')}\n")
    t0 = time.time()
    _gradle(cx2, *args)
    apks = sorted((cx2 / "mobile/build/outputs/apk/debug").glob("*.apk"))
    if not apks:
        raise HarnessError("the build left no apk in mobile/build/outputs/apk/debug")
    out = build_dir() / APK
    shutil.copyfile(apks[0], out)
    log(f"app: {out} ({out.stat().st_size // (1 << 20)} MB, {time.time() - t0:.0f} s)")
    return out


# ---------------- on the emulator ----------------

def prefs_xml(values: dict) -> str:
    """An Android shared preferences file: bool, int (a long) and str values."""
    rows = []
    for k, v in values.items():
        name = escape(k, {'"': "&quot;"})
        if isinstance(v, bool):
            rows.append(f'<boolean name="{name}" value="{str(v).lower()}" />')
        elif isinstance(v, int):
            rows.append(f'<long name="{name}" value="{v}" />')
        else:
            rows.append(f'<string name="{name}">{escape(str(v))}</string>')
    return "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n<map>\n    " + "\n    ".join(rows) + "\n</map>\n"


def seed(emu, extra: dict | None = None) -> dict:
    """Write the app's settings before its first start (a debug build, so `run-as` may). Replaces the file."""
    password = secrets.token_hex(12)
    values = {"check-for-updates": False, "http-debug-api-enabled": True, "http-debug-api-username": API_USER,
              "http-debug-api-password": password, **(extra or {})}
    pkg = CONFIG.get("CH_ANDROID_PACKAGE")
    emu.terminate(pkg)
    blob = base64.b64encode(prefs_xml(values).encode()).decode()
    folder = PREFS_FILE.rsplit("/", 1)[0]
    emu.shell(f"run-as {pkg} sh -c 'mkdir -p {folder} && echo {blob} | base64 -d > {PREFS_FILE}'", quiet=True)
    got = emu.shell(f"run-as {pkg} cat {PREFS_FILE}", quiet=True)
    if "http-debug-api-password" not in got:
        raise HarnessError(f"could not write {PREFS_FILE} in {pkg} (is it a debug build?)")
    p = tmp_path("app-api.json")
    p.write_text(json.dumps({"user": API_USER, "password": password}))
    p.chmod(0o600)
    return {k: v for k, v in values.items() if "password" not in k}


def install(emu, apk: Path) -> None:
    pkg = CONFIG.get("CH_ANDROID_PACKAGE")
    if emu.installed(pkg):
        emu.uninstall(pkg)
    emu.install(apk, grant=True)
    emu.grant(pkg, PERMISSIONS)


def reinstall(emu) -> str:
    """Install this run's own build over the app, keeping its data, as an update does (Android then sends the app
    MY_PACKAGE_REPLACED). It takes no path: the agent may call it, and must not choose what is installed."""
    pkg = CONFIG.get("CH_ANDROID_PACKAGE")
    if not emu.installed(pkg):
        raise HarnessError(f"{pkg} is not installed, so there is nothing to update")
    before = emu.updated_at(pkg)
    emu.install(build_dir() / APK, grant=True)
    after = emu.updated_at(pkg)
    if not after or after == before:
        raise HarnessError(f"Android did not record an update of {pkg} (lastUpdateTime {after or 'unknown'})")
    return after


class DebugApi:
    """controlX2's debug HTTP API over `adb forward`. It is up only while the app's service runs."""

    def __init__(self, emu):
        self.emu = emu
        self.port = CONFIG.int("CH_APP_API_PORT")
        self.auth = read_json(tmp_path("app-api.json"), {})

    def get(self, path: str, timeout: float = 15) -> dict | list | str:
        if not re.fullmatch(r"/api/[A-Za-z0-9/_-]+(\?[A-Za-z0-9=&_-]*)?", path):
            raise HarnessError(f"not a debug API path: {path!r}")
        if not self.auth:
            raise HarnessError("no debug API password: ch app seed")
        self.emu.adb("forward", f"tcp:{self.port}", f"tcp:{self.port}", quiet=True)
        token = base64.b64encode(f"{self.auth['user']}:{self.auth['password']}".encode()).decode()
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers={"Authorization": f"Basic {token}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raw = e.read()                                    # "not connected" is a 410 with a JSON body
            if e.code == 401:
                raise HarnessError("the debug API refused the harness's password: ch app seed") from e
        except (urllib.error.URLError, OSError) as e:
            raise HarnessError(f"controlX2's debug API is not answering: {e}") from e
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode(errors="replace")

    def connected(self) -> bool:
        try:
            got = self.get("/api/pump/connected", timeout=5)
        except HarnessError:
            return False
        return isinstance(got, dict) and bool(got.get("connected"))
