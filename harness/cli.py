"""`ch`: every stage and primitive of the controlX2 test harness as subcommands.

    ch app checkout|key|build|install APK|reinstall|seed|launch|api PATH        controlX2 from source, and its debug API
    ch android setup|boot|reboot|stop|status|install APK|launch|logcat       the Android emulator (emulator-<port>)
    ch radio start|stop|status|scan|gatt ADDRESS                      the virtual Bluetooth radio (netsim)
    ch pump start|stop|status|charger|double-press|code|show|set|do|fault|requests|selftest   the simulated Mobi
    ch e2e [--apk APK] [--only STAGE ...] [--keep] [--plan]           the scripted test, PASS/FAIL by stage
    ch shot|tap|tap-text|swipe|scroll|type|key|home|tree|find|ocr|wait-text   drive the phone
    ch run new|note|finish|show, ch report html|result|comment, ch wait SECONDS

In CI the agent's commands run in Claude Code's sandbox and reach the emulator and the pump through `ch daemon`
(harness/daemon.py), which the job starts outside it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .config import CONFIG
from .util import HarnessError, log

WAIT_MAX = 280


def driver():
    from .android import AndroidEmulator
    return AndroidEmulator()


def _run(args):
    from .report import Run
    return Run.current(args.run)


# ---------------- the app, the emulator, the radio, the pump ----------------

def cmd_app(args) -> int:
    from . import app
    if args.action == "checkout":
        print(json.dumps(app.checkout(args.controlx2, args.pumpx2), indent=1))
    elif args.action == "key":
        print(app.build_key(app.tested()))
    elif args.action == "build":
        print(app.build())
    elif args.action == "install":
        app.install(driver(), Path(args.path or app.build_dir() / app.APK))
    elif args.action == "reinstall":
        if args.path:
            raise HarnessError("app reinstall takes no path: it installs this run's own build")
        when = app.reinstall(driver())
        print(f"installed this run's build over the app, data kept (lastUpdateTime {when})")
    elif args.action == "seed":
        print(json.dumps(app.seed(driver())))
    elif args.action == "launch":
        driver().launch(CONFIG.get("CH_ANDROID_PACKAGE"))
    elif args.action == "api":
        if not args.path:
            raise HarnessError("app api PATH, e.g. /api/pump/current")
        got = app.DebugApi(driver()).get(args.path)
        print(got if isinstance(got, str) else json.dumps(got, indent=1))
    return 0


def cmd_android(args) -> int:
    emu = driver()
    pkg = CONFIG.get("CH_ANDROID_PACKAGE")
    if args.action == "setup":
        emu.setup()
    elif args.action == "boot":
        emu.boot(wipe=not args.keep_data)
    elif args.action == "reboot":
        print(f"rebooted, data kept ({emu.reboot():.0f} s)")
    elif args.action == "stop":
        emu.stop()
    elif args.action == "status":
        booted = emu.booted()
        print(json.dumps({"serial": emu.serial, "booted": booted, "foreground": emu.foreground() if booted else "",
                          "app_installed": emu.installed(pkg) if booted else False}))
    elif args.action == "install":
        if not args.path:
            raise HarnessError("android install APK")
        emu.install(Path(args.path), grant=args.grant)
    elif args.action == "launch":
        emu.launch(pkg)
    elif args.action == "logcat":
        print(emu.logcat_dump(grep=args.grep, lines=args.lines))
    return 0


def cmd_radio(args) -> int:
    from .radio import Radio
    radio = Radio()
    if args.action == "start":
        print(json.dumps(radio.start(), indent=1))
    elif args.action == "stop":
        print(json.dumps(radio.stop(force=args.force)))
    elif args.action == "status":
        print(json.dumps(radio.status(), indent=1))
    elif args.action == "scan":
        print(json.dumps(radio.scan(args.seconds or 5.0), indent=1))
    elif args.action == "gatt":
        if not args.address:
            raise HarnessError("radio gatt ADDRESS (random; ADDRESS/P for a public one)")
        print(json.dumps(radio.gatt(args.address, timeout=args.seconds or 20.0), indent=1))
    return 0


def cmd_pump(args) -> int:
    from .fakepump import control
    return control.command(args)


def cmd_e2e(args) -> int:
    from . import app, e2e
    if args.plan:
        print(e2e.plan())
        return 0
    apk = Path(args.apk) if args.apk else app.build_dir() / app.APK
    if not apk.exists():
        raise HarnessError(f"no apk at {apk}: ch app checkout && ch app build, or --apk")
    return e2e.run_e2e(apk, only=args.only, scenario=args.scenario, keep=args.keep)


# ---------------- driving the phone ----------------

def cmd_shot(args) -> int:
    r = _run(args)
    path = driver().screenshot(r.shot_path(f"android-{args.name or 'shot'}"))
    r.log_step("shot", args.note or args.name or "shot", path, device="android")
    print(path)
    return 0


def cmd_tap(args) -> int:
    driver().tap(args.x, args.y, duration=args.hold)
    return 0


def cmd_tap_text(args) -> int:
    d = driver()
    d.hide_keyboard()
    x, y = d.tap_text(args.text, exact=args.exact, index=args.index, ocr_fallback=not args.no_ocr)
    print(f"tapped {args.text!r} at {x},{y}")
    return 0


def cmd_swipe(args) -> int:
    driver().swipe(args.x1, args.y1, args.x2, args.y2, duration=args.duration)
    return 0


def cmd_scroll(args) -> int:
    driver().scroll(args.direction, args.amount)
    return 0


def cmd_type(args) -> int:
    driver().type_text(args.text)
    return 0


def cmd_key(args) -> int:
    for i in range(args.count):
        if i:
            time.sleep(0.25)
        driver().key(args.name)
    return 0


def cmd_home(args) -> int:
    driver().home()
    return 0


def cmd_tree(args) -> int:
    nodes = driver().ui_tree()
    if args.json:
        print(json.dumps([n.to_dict() for n in nodes], indent=1))
        return 0
    for n in nodes:
        extra = f" = {n.value!r}" if n.value else ""
        print(f"[{n.role}] {n.label!r}{extra} @ {n.center[0]},{n.center[1]} ({n.w}x{n.h})"
              f"{'' if n.enabled else ' disabled'}")
    return 0


def cmd_find(args) -> int:
    nodes = driver().find(args.text, exact=args.exact)
    for n in nodes:
        print(f"[{n.role}] {n.label!r} @ {n.center[0]},{n.center[1]}")
    return 0 if nodes else 1


def cmd_ocr(args) -> int:
    from .ocr import dump_text
    from .util import tmp_path
    print(dump_text(driver().screenshot(tmp_path("ocr-android.png"))))
    return 0


def cmd_wait_text(args) -> int:
    ok = driver().wait_for_text(args.text, timeout=args.timeout, ocr=not args.no_ocr)
    print("found" if ok else "not found")
    return 0 if ok else 1


def cmd_wait(args) -> int:
    secs = max(0, min(float(args.seconds), WAIT_MAX))
    deadline = os.environ.get("CH_AGENT_DEADLINE")
    if deadline:
        secs = min(secs, max(float(deadline) - time.time(), 10))
    if args.note:
        try:
            _run(args).log_step("wait", f"{secs:.0f} s: {args.note}")
        except HarnessError:
            pass
    time.sleep(secs)
    print(f"waited {secs:.0f} s")
    return 0


# ---------------- runs and reports ----------------

def cmd_run(args) -> int:
    from .report import Run
    if args.action == "new":
        print(Run.new(args.text or "run", {"platform": "android", "devices": ["android", "pump"]}).path)
        return 0
    r = _run(args)
    if args.action == "note":
        r.log_step("note", args.text or "")
    elif args.action == "finish":
        r.finish(args.text or "partial", args.summary or "")
        print(f"{r.path}: {args.text}")
    elif args.action == "show":
        print(json.dumps({"path": str(r.path), **r.meta, "steps": len(r.steps())}, indent=1))
    return 0


def cmd_report(args) -> int:
    from .report import render_comment, render_html, write_result
    r = _run(args)
    if args.action == "html":
        print(render_html(r))
    elif args.action == "result":
        body = Path(args.body).read_text() if args.body else None
        print(write_result(r, Path(args.out or r.path / "osaid-review-result"), verdict=args.verdict,
                           summary=args.summary, run_url=args.run_url, body=body))
    elif args.action == "comment":
        print(render_comment(r, run_url=args.run_url)[0])
    return 0


def cmd_daemon(args) -> int:
    from . import daemon
    if args.action == "status":
        print(json.dumps(daemon.status()))
    else:
        {"start": daemon.start, "stop": daemon.stop, "serve": daemon.serve}[args.action]()
    return 0


# ---------------- arguments ----------------

def parse(argv: list[str]) -> argparse.Namespace:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--run", default=argparse.SUPPRESS, help="the run directory (default $CH_RUN, then the latest)")
    p = argparse.ArgumentParser(prog="ch", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                parents=[common])
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help_: str = "") -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_, parents=[common])
        sp.set_defaults(fn=fn)
        return sp

    s = add("app", cmd_app, "controlX2: check out, build, install, its debug API")
    s.add_argument("action", choices=("checkout", "key", "build", "install", "reinstall", "seed", "launch", "api"))
    s.add_argument("path", nargs="?")
    s.add_argument("--controlx2", default="", help="branch, tag, commit, #N, owner/repo#N or PR link (default main)")
    s.add_argument("--pumpx2", default="", help="build pumpX2 from this ref too (default: the release controlX2 pins)")
    s = add("android", cmd_android, "the Android emulator")
    s.add_argument("action", choices=("setup", "boot", "reboot", "stop", "status", "install", "launch", "logcat"))
    s.add_argument("path", nargs="?")
    s.add_argument("--keep-data", action="store_true")
    s.add_argument("--grant", action="store_true")
    s.add_argument("--grep")
    s.add_argument("-n", "--lines", type=int, default=200)
    s = add("radio", cmd_radio, "the virtual Bluetooth radio")
    s.add_argument("action", choices=("start", "stop", "status", "scan", "gatt"))
    s.add_argument("address", nargs="?")
    s.add_argument("--seconds", type=float, default=0)
    s.add_argument("--force", action="store_true")
    from .fakepump import control
    control.add_arguments(add("pump", cmd_pump, "the simulated Mobi"))
    s = add("e2e", cmd_e2e, "the scripted test")
    s.add_argument("--apk", default="")
    s.add_argument("--only", action="append", metavar="STAGE", help="this stage and the ones it needs (repeatable)")
    s.add_argument("--scenario", default="", help="faketandem's -scenario: pump history before the app connects")
    s.add_argument("--keep", action="store_true", help="leave the emulator, the pump and the app running")
    s.add_argument("--plan", action="store_true", help="list the stages; runs nothing")

    s = add("shot", cmd_shot, "a screenshot into the run")
    s.add_argument("--name")
    s.add_argument("--note")
    s = add("tap", cmd_tap)
    s.add_argument("x", type=int)
    s.add_argument("y", type=int)
    s.add_argument("--hold", type=float, default=0.0)
    s = add("tap-text", cmd_tap_text)
    s.add_argument("text")
    s.add_argument("--exact", action="store_true")
    s.add_argument("--index", type=int, default=0)
    s.add_argument("--no-ocr", action="store_true")
    s = add("swipe", cmd_swipe)
    for a in ("x1", "y1", "x2", "y2"):
        s.add_argument(a, type=int)
    s.add_argument("--duration", type=float, default=0.3)
    s = add("scroll", cmd_scroll)
    s.add_argument("direction", choices=("up", "down", "left", "right"))
    s.add_argument("--amount", type=float, default=0.5)
    s = add("type", cmd_type)
    s.add_argument("text")
    s = add("key", cmd_key)
    s.add_argument("name")
    s.add_argument("--count", type=int, default=1)
    add("home", cmd_home)
    s = add("tree", cmd_tree, "every labelled element on the screen")
    s.add_argument("--json", action="store_true")
    s = add("find", cmd_find)
    s.add_argument("text")
    s.add_argument("--exact", action="store_true")
    add("ocr", cmd_ocr)
    s = add("wait-text", cmd_wait_text)
    s.add_argument("text")
    s.add_argument("--timeout", type=float, default=20)
    s.add_argument("--no-ocr", action="store_true")
    s = add("wait", cmd_wait)
    s.add_argument("seconds", type=float)
    s.add_argument("--note")

    s = add("run", cmd_run, "run bookkeeping")
    s.add_argument("action", choices=("new", "note", "finish", "show"))
    s.add_argument("text", nargs="?")
    s.add_argument("--summary")
    s = add("report", cmd_report)
    s.add_argument("action", choices=("html", "result", "comment"))
    s.add_argument("--out")
    s.add_argument("--verdict")
    s.add_argument("--summary")
    s.add_argument("--run-url", default="")
    s.add_argument("--body", help="a markdown file to use as the comment instead of the generated one")
    s = add("daemon", cmd_daemon)
    s.add_argument("action", choices=("start", "stop", "status", "serve"))
    args = p.parse_args(argv)
    args.run = getattr(args, "run", None)
    return args


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    from . import daemon
    if daemon.should_forward(argv):
        return daemon.forward(argv)
    args = parse(argv)
    try:
        return int(args.fn(args) or 0)
    except LookupError as e:
        log(f"not found: {e}")
        return 1
    except (HarnessError, RuntimeError) as e:
        log(f"error: {e}")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
