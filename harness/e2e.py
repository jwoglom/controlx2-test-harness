"""`ch e2e`: controlX2 set up and used on the Android emulator against a simulated Tandem Mobi, with no agent.

Draft engineering tooling, contributor-facing; not medical advice. An emulator, made-up values and a fake pump that
nobody wears only.

Each stage is PASS, FAIL or ---- (not run, because a stage it needs failed), and is decided on facts, not on a
screenshot's look: the app's own screen text (uiautomator), and what the pump itself holds and was asked
(faketandem's /api/state and /api/log). A dose stage passes only when both agree. The pump side comes first: a
screen that says "delivered" over a pump that delivered nothing is a FAIL.

This sits beside the agentic test (ci/agent-run.sh), which explores the change under test; neither replaces the other.
"""
from __future__ import annotations

import json
import re
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import app as cx2
from .config import CONFIG
from .driver import UINode
from .pipeline import Checks, ci_url, harness_sha
from .report import Run, render_html
from .util import HarnessError, log

# What the pump holds before the app first connects: unusual numbers, so a match on the screen is no accident.
STAGED = {"reservoir_units": 137, "battery_percent": 42, "cgm_egv": 123, "cgm_session_active": True,
          "closed_loop_enabled": False, "basal_rate": 0.8, "bolus_rate_units_per_second": 0.05}
BOLUS = 0.25                    # delivered in full
CANCELLED_BOLUS = 2.0           # 40 s at the staged rate: time to cancel it
TEMP_PERCENT, TEMP_MINUTES = 150, 30


@dataclass(frozen=True)
class Stage:
    name: str
    needs: str = ""             # the stage it cannot run without
    what: str = ""


STAGES = (
    Stage("app starts", "", "the apk installs, opens and does not crash"),
    Stage("pump found", "app starts", "past the safety warning, the pump finder lists the simulated Mobi"),
    Stage("pairing steps", "pump found", "the charging pad and the double tap, followed from the pump's adverts"),
    Stage("paired", "pairing steps", "the six-digit code, Android's bond and the pump's key exchange"),
    Stage("app setup", "paired", "insulin delivery actions turned on, then the home screen"),
    Stage("pump status", "app setup", "battery and insulin on the dashboard are the pump's"),
    Stage("CGM reading", "app setup", "the pump's CGM reading on the dashboard"),
    Stage("bolus delivered", "app setup", "a small bolus confirmed in the app and delivered in full by the pump"),
    Stage("bolus cancelled", "bolus delivered", "a second bolus stopped part-way from the app"),
    Stage("temp rate set", "app setup", "a temp rate from the Actions screen, running on the pump"),
    Stage("temp rate stopped", "temp rate set", "and stopped from the app"),
    Stage("insulin stopped", "app setup", "all delivery suspended from the app"),
    Stage("insulin resumed", "insulin stopped", "and resumed from the app"),
    Stage("reconnects", "app setup", "the link drops, comes back, and new values reach the dashboard"),
    Stage("history synced", "app setup", "the pump's history log reaches the app's database"),
)
NAMES = [s.name for s in STAGES]


@dataclass
class Result:
    name: str
    ok: bool | None = None
    detail: str = ""
    seconds: float = 0.0


@dataclass
class Results:
    stages: list[Result] = field(default_factory=list)

    def ok(self, name: str) -> bool:
        return any(s.name == name and s.ok for s in self.stages)

    def table(self) -> str:
        mark = {True: "PASS", False: "FAIL", None: "----"}
        width = max((len(s.name) for s in self.stages), default=0)
        return "\n".join(f"{mark[s.ok]}  {s.name:<{width}}  {s.detail}".rstrip() for s in self.stages)

    def verdict(self) -> str:
        """passed, failed, or partial when nothing failed but not every stage ran (`--only`)."""
        if any(s.ok is False for s in self.stages):
            return "failed"
        return "passed" if self.stages and all(s.ok for s in self.stages) else "partial"


class StageFailed(Exception):
    pass


# ---------------- reading the screen (pure, tested) ----------------

def texts(nodes: list[UINode]) -> list[str]:
    return [t for n in nodes for t in (n.label, n.value) if t]


def expander(nodes: list[UINode], title: str) -> UINode | None:
    """The Expand button of the notification titled `title`, or of the group it is folded into: the nearest one."""
    row = pick(nodes, title)
    buttons = [n for n in nodes if "Expand" in (n.label, n.value) and n.h > 0]
    if not row or not buttons:
        return None
    return min(buttons, key=lambda n: abs(n.center[1] - row.center[1]))


def has(nodes: list[UINode], pattern: str) -> bool:
    rx = re.compile(pattern)
    return any(rx.search(t) for t in texts(nodes))


def pick(nodes: list[UINode], pattern: str, *, pkg: str = "", last: bool = False) -> UINode | None:
    """The first (or last) enabled node on the screen whose whole text matches `pattern`."""
    rx = re.compile(pattern)
    hits = [n for n in nodes if n.w > 0 and n.h > 0 and n.enabled and (not pkg or n.pkg == pkg)
            and any(rx.fullmatch(t) for t in (n.label, n.value) if t)]
    return hits[-1 if last else 0] if hits else None


def bond_prompt(nodes: list[UINode], app_pkg: str) -> UINode | None:
    """The button that accepts Android's own Bluetooth pairing dialog. controlX2's code screen has a Pair button too,
    so only another package's counts."""
    system = [n for n in nodes if n.pkg != app_pkg]
    if not has(system, r"(?i)^pair with|bluetooth pairing request|wants to pair"):
        return None
    return pick(system, r"(?i)pair(?: (?:&|and) connect)?|ok|allow", last=True)


def requests_seen(entries: list[dict], message: str) -> list[dict]:
    return [e for e in entries if e.get("kind") == "request" and e.get("message") == message]


def crashes(logcat: str, pkg: str) -> list[str]:
    """The app's crashes in a logcat: the exception line after each FATAL EXCEPTION of its process."""
    out, lines = [], logcat.splitlines()
    for i, line in enumerate(lines):
        if "FATAL EXCEPTION" not in line:
            continue
        block = lines[i:i + 6]
        if any(f"Process: {pkg}" in b for b in block):
            err = next((b for b in block if "AndroidRuntime" in b and re.search(r"\w+(?:Exception|Error)\b", b)
                        and "FATAL" not in b), block[-1])
            out.append(err.split("AndroidRuntime:", 1)[-1].strip()[:300])
    return out


# ---------------- the flow ----------------

class Flow:
    def __init__(self, run: Run, apk: Path, *, scenario: str = "", start: dict | None = None):
        from .android import AndroidEmulator
        from .fakepump import control
        self.r = run
        self.c = Checks(run)
        self.apk = apk
        self.scenario = scenario
        self.results = Results()
        self.emu = AndroidEmulator()
        self.control = control
        self.pump = control.api()
        self.pkg = CONFIG.get("CH_ANDROID_PACKAGE")
        self.api = None
        self.start_options = start or {}

    # ---------- helpers ----------
    def shot(self, label: str, note: str = "") -> None:
        try:
            self.c.shot(self.emu, label, note)
        except HarnessError as e:
            log(f"e2e: no screenshot ({e})")

    def nodes(self) -> list[UINode]:
        """The screen, once Android's own prompts over it are answered."""
        try:
            nodes = self.emu.ui_tree()
        except HarnessError as e:                    # a dump taken mid-animation: the caller polls again
            log(f"e2e: {str(e)[:120]}")
            return []
        accept = bond_prompt(nodes, self.pkg)
        if accept:
            self.shot("bond-prompt", "Android's Bluetooth pairing prompt")
            self.emu.tap(*accept.center)
            self.r.log_step("tap", "accepted Android's Bluetooth pairing prompt", device="android")
            time.sleep(1)
            return self.nodes()
        if has([n for n in nodes if n.pkg != self.pkg], r"isn.t responding"):
            wait = pick(nodes, r"Wait")
            if wait:
                self.emu.tap(*wait.center)           # a slow CI emulator, not the app: its crash check is separate
                self.r.log_step("note", "Android said an app was not responding; waited", device="android")
                time.sleep(2)
                return []
        return nodes

    def wait_for(self, pattern: str, timeout: float = 30, *, fails: str = "") -> list[UINode]:
        """The screen once a text on it matches; StageFailed after `timeout`, or as soon as `fails` matches."""
        deadline = time.time() + timeout
        nodes: list[UINode] = []
        while time.time() < deadline:
            nodes = self.nodes() or nodes
            if has(nodes, pattern):
                return nodes
            if fails and has(nodes, fails):
                raise StageFailed(f"the app says {next(t for t in texts(nodes) if re.search(fails, t))!r}")
            time.sleep(1)
        raise StageFailed(f"no text matching {pattern!r} in {timeout:.0f} s; on screen: {self.on_screen(nodes)}")

    def on_screen(self, nodes: list[UINode]) -> str:
        return " | ".join(dict.fromkeys(t.replace("\n", " ")[:60] for t in texts(nodes)))[:500] or "(nothing)"

    def tap(self, pattern: str, timeout: float = 20, *, last: bool = False, scroll: bool = False) -> None:
        """Tap the enabled element whose whole text matches, waiting for it (and scrolling down to it)."""
        deadline = time.time() + timeout
        nodes: list[UINode] = []
        while time.time() < deadline:
            nodes = self.nodes() or nodes
            node = pick(nodes, pattern, pkg=self.pkg, last=last)
            if node:
                self.emu.tap(*node.center)
                self.r.log_step("tap", node.label or node.value, device="android")
                time.sleep(0.7)
                return
            if scroll:
                self.emu.scroll("down", 0.4)
            time.sleep(0.7)
        raise StageFailed(f"nothing to tap matching {pattern!r} in {timeout:.0f} s; on screen: {self.on_screen(nodes)}")

    def answer(self, button: str, question: str) -> None:
        """Press a dialog's button. A busy emulator can drop a tap, and the dialog then stays: press it once more, as a
        person would, and say so in the log. The pump's record still has to show exactly one dose."""
        self.tap(button, 40)
        deadline = time.time() + 12
        while time.time() < deadline:
            if not has(self.nodes(), question):
                return
            time.sleep(1)
        log(f"e2e: {button!r} did not take in 12 s; pressing it again")
        self.r.log_step("tap", f"{button!r} did not take, pressed again", device="android")
        self.tap(button, 10)

    def field(self, label: str, text: str) -> None:
        """Type into the field labelled `label`, a key at a time as a person does. controlX2 rewrites the text on every
        change, and on a slow emulator a key can land twice or out of order: the field is then cleared and typed again,
        which the log says."""
        self.tap(label)
        time.sleep(1.5)                     # the keyboard's animation
        shown: list[str] = []
        for attempt in range(3):
            for ch in text:
                self.emu.type_text(ch)
                time.sleep(0.6 + 0.6 * attempt)
            shown = [n.label or n.value for n in self.nodes() if "EditText" in n.role]
            if text in shown:
                self.emu.hide_keyboard()
                return
            log(f"e2e: typed {text} into {label!r} and the fields read {shown}; clearing it to type again")
            self.emu.key("KEYCODE_MOVE_END")
            for _ in range(8):
                self.emu.key("KEYCODE_DEL")
            time.sleep(1)
        raise StageFailed(f"typed {text} into {label!r} three times, and the fields read {shown}")

    def units_shown(self, timeout: float = 60) -> str:
        """The dashboard's insulin figure once it is the pump's own, which counts whole units down as basal runs."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            whole = int(self.pump.state()["insulin"]["reservoir_units"])
            if has(self.nodes(), rf"^{whole}\s?[Uu]$"):
                return f"{whole}U"
            time.sleep(1)
        raise StageFailed(f"the pump holds {whole} U; on screen: {self.on_screen(self.nodes())}")

    def tab(self, name: str) -> None:
        """A tab of the bottom bar: its label is the lowest of that text on the screen."""
        nodes = [n for n in self.nodes() if n.pkg == self.pkg and name in (n.label, n.value) and n.h > 0]
        if not nodes:
            raise StageFailed(f"no {name} tab; on screen: {self.on_screen(self.nodes())}")
        self.emu.tap(*max(nodes, key=lambda n: n.y).center)
        time.sleep(1.5)

    def pump_until(self, what: str, pred, timeout: float = 30) -> dict:
        """The pump's state once `pred` holds for it."""
        deadline = time.time() + timeout
        st: dict = {}
        while time.time() < deadline:
            st = self.pump.state()
            if pred(st):
                return st
            time.sleep(0.5)
        raise StageFailed(f"the pump never showed {what} in {timeout:.0f} s")

    def refused(self, since: int) -> str:
        """The pump's refusals since a request-log mark, for a failure's detail."""
        out = []
        for e in self.pump.log(since).get("entries", []):
            cargo = e.get("cargo") or {}
            if e.get("kind") == "response" and cargo.get("status") not in (None, 0):
                out.append(f"{e.get('message')} status {cargo['status']}")
            elif e.get("note"):
                out.append(f"{e.get('message')}: {e['note']}")
        return "; ".join(out[-4:])

    def mark(self) -> int:
        return int(self.pump.log(10 ** 9).get("last_seq", 0))

    # ---------- stages ----------
    def up(self) -> None:
        """The radio, the emulator on it, the pump on it: the harness's own part, not a stage."""
        from .radio import Radio
        Radio().start()
        self.emu.boot()
        self.emu.logcat_start(self.r.path / "logs" / "logcat.txt")
        import argparse
        p = argparse.ArgumentParser()
        self.control.add_arguments(p)
        argv = ["start"] + (["--scenario", self.scenario] if self.scenario else [])
        self.control.start(p.parse_args(argv))
        self.pump.put_state(STAGED)
        self.r.log_step("pump", "simulated Mobi on the air: " + ", ".join(f"{k}={v}" for k, v in STAGED.items()),
                        device="pump")
        self.r.update_meta(android={"describe": f"Android {self.emu.shell('getprop ro.build.version.release', quiet=True).strip()}"},
                           pump={"describe": f"Tandem Mobi, faketandem {self.control.version_name()}"})

    def app_starts(self) -> str:
        cx2.install(self.emu, self.apk)
        seeded = cx2.seed(self.emu)
        self.r.log_step("seed", json.dumps(seeded), device="android")
        self.api = cx2.DebugApi(self.emu)
        self.emu.launch(self.pkg)
        self.wait_for(r"Health and Safety Warning|Agree", 90)
        self.shot("first-launch", "the safety warning on a first launch")
        return ""

    def pump_found(self) -> str:
        self.tap(r"Agree", 60, scroll=True)
        self.wait_for(r"Tandem Mobi 123", 90)
        self.shot("pump-found", "the pump finder's list")
        return "Tandem Mobi 123 listed"

    def pairing_steps(self) -> str:
        self.tap(r"(?s)Tandem Mobi 123.*", 30)
        self.wait_for(r"charging pad", 60)
        self.shot("charging-pad", "asks for the charging pad")
        self.pump.set_pairing_state("PairStep1")
        self.wait_for(r"(?i)double-tap", 60)
        self.shot("double-tap", "asks for the double tap")
        self.pump.set_pairing_state("PairStep2")
        self.wait_for(r"(?i)pairing code|PIN", 60)
        self.shot("code-entry", "asks for the pairing code")
        return "pad, then double tap, each followed on screen"

    def paired(self) -> str:
        t0 = time.time()
        self.emu.type_text(self.pump.pairing_code())
        time.sleep(1)
        self.shot("code-typed", "the pump's made-up code typed")
        self.tap(r"Pair", 20, last=True)
        # Nothing on this screen changes while Android bonds, so watch the pump too, answering prompts meanwhile.
        deadline = time.time() + 180
        while time.time() < deadline:
            nodes = self.nodes()
            if has(nodes, r"pairing code was invalid"):
                raise StageFailed("the app says the pairing code was invalid")
            if self.pump.state()["auth"]["authenticated"]:
                break
            time.sleep(1.5)
        else:
            br = self.control.bridge_status()
            raise StageFailed(f"the pump was never authenticated; the link saw "
                              f"{[e.get('what') for e in br.get('events', [])][-10:]}; on screen: "
                              f"{self.on_screen(self.nodes())}")
        self.wait_for(r"Connected to|Next", 60)
        self.shot("paired", "the app says it is connected")
        bonded = any(e.get("what") == "bonded" for e in self.control.bridge_status().get("events", []))
        return f"authenticated in {time.time() - t0:.0f} s" + (", bonded" if bonded else "")

    def app_setup(self) -> str:
        self.tap(r"Next", 30)
        self.wait_for(r"App Setup", 30)
        self.tap(r"Insulin Delivery Actions", 20, scroll=True)
        self.tap(r"Enable", 20, last=True)
        self.shot("app-setup", "insulin delivery actions turned on")
        self.tap(r"Continue|Next|Finish|Done", 30, scroll=True)
        self.wait_for(r"Dashboard|Bolus", 60)
        time.sleep(3)
        self.shot("home", "the home screen")
        return ""

    def pump_status(self) -> str:
        battery = STAGED["battery_percent"]
        self.tab("Dashboard")
        self.wait_for(rf"^{battery}\s?%$", 60)
        units = self.units_shown()
        self.shot("dashboard", "the pump's status")
        return f"battery {battery}%, insulin {units}"

    def cgm_reading(self) -> str:
        self.wait_for(rf"^\s*{STAGED['cgm_egv']}\b", 60)
        return f"{STAGED['cgm_egv']} mg/dL"

    def _bolus(self, units: float) -> int:
        """Ask for a bolus on the screen, up to the app's own confirmation. Returns the request log's mark."""
        before = self.mark()
        self.tab("Dashboard")
        self.tap(r"Bolus icon", 20, last=True)            # the round button: its picture is all it is labelled by
        self.field(r"Units", f"{units:g}")
        self.tap(rf"Deliver {units:.2f}u bolus", 30)
        self.wait_for(rf"Deliver {units:.2f}u bolus\?", 20)
        self.shot(f"bolus-{units:g}-permission", "the bolus asked for")
        self.answer(r"Deliver", rf"Deliver {units:.2f}u bolus\?")
        self.confirm_bolus(units)
        return before

    def confirm_bolus(self, units: float) -> None:
        """The confirmation controlX2 asks of every bolus: a dialog in the app, or its notification."""
        pattern = rf"(?i)confirm {units:.2f}u?.*"
        try:
            self.tap(pattern, 25, last=True)
            return
        except StageFailed:
            pass
        self.emu.shell("cmd statusbar expand-notifications", check=False, quiet=True)
        try:
            for _ in range(4):
                time.sleep(1.5)
                nodes = self.nodes()
                if node := pick(nodes, pattern, last=True):
                    self.shot("bolus-notification", "the notification that asks to confirm it")
                    self.emu.tap(*node.center)
                    time.sleep(1)
                    return
                if not (button := expander(nodes, r"Bolus Request")):
                    break
                self.emu.tap(*button.center)       # Android folds an app's notifications into one, without buttons
            raise StageFailed(f"no {pattern!r} in the app or its notifications; on screen: {self.on_screen(nodes)}")
        finally:
            self.emu.shell("cmd statusbar collapse", check=False, quiet=True)

    def close_bolus(self) -> None:
        for _ in range(3):
            node = pick(self.nodes(), r"Done|OK", pkg=self.pkg, last=True)
            if not node:
                return
            self.emu.tap(*node.center)
            time.sleep(1.5)

    def bolus_delivered(self) -> str:
        last_id = (self.pump.state().get("last_bolus") or {}).get("bolus_id")
        before = self._bolus(BOLUS)
        try:
            st = self.pump_until("a finished bolus", lambda s: (s.get("last_bolus") or {}).get("bolus_id") not in
                                 (None, last_id) and not s["bolus"]["active"], 60)
        except StageFailed as e:
            raise StageFailed(f"{e} {self.refused(before)}".strip()) from e
        got = st["last_bolus"]
        self.shot("bolus-done", "after the bolus")
        if abs(got["delivered_units"] - BOLUS) > 0.001 or abs(got["requested_units"] - BOLUS) > 0.001:
            raise StageFailed(f"the pump recorded {got['delivered_units']:g} of {got['requested_units']:g} U, "
                              f"not {BOLUS:g} U")
        self.wait_for(r"was completed\.|Bolus Initiated", 30)
        self.close_bolus()
        return f"{BOLUS:g} U asked, {got['delivered_units']:g} U delivered by the pump"

    def bolus_cancelled(self) -> str:
        last_id = self.pump.state()["last_bolus"]["bolus_id"]
        self._bolus(CANCELLED_BOLUS)
        self.pump_until("a running bolus", lambda s: s["bolus"]["active"] and s["bolus"]["units_delivered"] > 0, 40)
        self.shot("bolus-running", "the bolus while it is delivered")
        self.tap(r"Cancel Bolus Delivery", 25)
        st = self.pump_until("the bolus ended", lambda s: not s["bolus"]["active"] and
                             s["last_bolus"]["bolus_id"] != last_id, 30)
        got = st["last_bolus"]
        if not 0 < got["delivered_units"] < CANCELLED_BOLUS:
            raise StageFailed(f"the pump delivered {got['delivered_units']:g} of {CANCELLED_BOLUS:g} U")
        nodes = self.wait_for(r"was delivered\.|No insulin was delivered", 30)
        self.shot("bolus-cancelled", "the app after the cancel")
        said = next(t for t in texts(nodes) if "delivered" in t)
        m = re.search(r"([\d.]+)u was delivered", said)
        if not m or abs(float(m.group(1)) - got["delivered_units"]) > 0.011:
            raise StageFailed(f"the pump delivered {got['delivered_units']:g} U but the app says {said!r}")
        self.close_bolus()
        return f"stopped at {got['delivered_units']:g} of {CANCELLED_BOLUS:g} U, and the app says so"

    def temp_rate_set(self) -> str:
        self.tab("Actions")
        before = self.mark()
        self.tap(r"Start Temp Rate", 60, scroll=True)
        self.field(r"percent", str(TEMP_PERCENT))
        self.field(r"mins", str(TEMP_MINUTES))
        self.shot("temp-rate-form", "the temp rate filled in")
        self.tap(r"Set temp rate", 20)
        self.wait_for(rf"Set {TEMP_PERCENT}% temp rate for 0h{TEMP_MINUTES}m\?", 15)
        self.tap(r"Set temp rate", 20, last=True)
        try:
            st = self.pump_until("a temp rate", lambda s: s["basal"]["temp_active"], 30)
        except StageFailed as e:
            raise StageFailed(f"{e} {self.refused(before)}".strip()) from e
        if st["basal"]["temp_percent"] != TEMP_PERCENT:
            raise StageFailed(f"the pump runs {st['basal']['temp_percent']}%, not {TEMP_PERCENT}%")
        self.wait_for(rf"Active: {TEMP_PERCENT}%", 45)
        self.shot("temp-rate-on", "the temp rate on the Actions screen")
        return f"{TEMP_PERCENT}% running on the pump at {st['basal']['current_rate']:g} U/hr"

    def temp_rate_stopped(self) -> str:
        self.tap(r"Stop Temp Rate", 30, scroll=True)
        self.tap(r"Stop temp rate", 20, last=True)
        self.pump_until("the temp rate ended", lambda s: not s["basal"]["temp_active"], 30)
        self.wait_for(r"^Start Temp Rate$", 45)
        self.shot("temp-rate-off", "after the stop")
        return ""

    def _actions_top(self) -> None:
        self.tab("Dashboard")
        self.tab("Actions")

    def insulin_stopped(self) -> str:
        self._actions_top()
        self.tap(r"Stop Insulin", 45)
        self.wait_for(r"Suspend all insulin deliveries\?", 15)
        self.tap(r"Stop insulin", 15, last=True)
        self.pump_until("delivery suspended", lambda s: s["basal"]["suspended"], 30)
        self.wait_for(r"^Start Insulin$", 45)
        self.shot("suspended", "after stopping insulin")
        return ""

    def insulin_resumed(self) -> str:
        self.tap(r"Start Insulin", 30)
        self.wait_for(r"Resume all insulin deliveries\?", 40)
        self.shot("resume-dialog", "the resume dialog")
        self.tap(r"Resume insulin", 20, last=True)
        self.pump_until("delivery resumed", lambda s: not s["basal"]["suspended"], 30)
        self.wait_for(r"^Stop Insulin$", 45)
        return ""

    def reconnects(self) -> str:
        self.tab("Dashboard")
        self.pump.fault("radio_off")
        self.r.log_step("pump", "the pump's radio off", device="pump")
        self.wait_for(r"(?i)disconnected", 60)
        self.shot("link-down", "the app with the pump out of reach")
        units = STAGED["reservoir_units"] - 26
        self.pump.put_state({"reservoir_units": units})
        time.sleep(5)
        t0 = time.time()
        self.pump.fault("radio_on")
        self.r.log_step("pump", f"the pump's radio back, now with {units} U", device="pump")
        self.pump_until("the app authenticated again", lambda s: s["auth"]["authenticated"], 180)
        took = time.time() - t0
        shown = self.units_shown(90)
        self.shot("reconnected", "the new value after the reconnect")
        return f"back in {took:.0f} s, showing the pump's {shown}"

    def history_synced(self) -> str:
        want = int(self.pump.state()["history"]["last_sequence"])
        deadline = time.time() + 120
        got: dict | list | str = {}
        while time.time() < deadline:
            got = self.api.get("/api/historylog/status")
            if isinstance(got, dict) and int(got.get("newestSeqId") or -1) >= want:
                return f"{got.get('totalCount')} records, up to the pump's {want}"
            time.sleep(3)
        raise StageFailed(f"the app's history is at {got}, the pump's at {want}")

    # ---------- running ----------
    def run(self, only: list[str] | None = None) -> Results:
        chosen = [s for s in STAGES if not only or s.name in with_needs(only)]
        for s in chosen:
            if s.needs and not self.results.ok(s.needs):
                self.results.stages.append(Result(s.name, None, f"not run: needs {s.needs!r}"))
                continue
            t0 = time.time()
            try:
                detail, ok = getattr(self, s.name.lower().replace(" ", "_"))(), True
            except (StageFailed, HarnessError, LookupError, KeyError, RuntimeError) as e:
                detail, ok = f"{e}".strip() or type(e).__name__, False
                if not isinstance(e, StageFailed):
                    log(traceback.format_exc())
            if ok and (died := self.crashed()):
                detail, ok = f"the app crashed: {died[-1]}", False
            if not ok:
                self.evidence(s.name)
            self.results.stages.append(Result(s.name, ok, detail, time.time() - t0))
            self.r.log_step("stage", f"{'PASS' if ok else 'FAIL'} {s.name}" + (f": {detail}" if detail else ""), ok=ok,
                            seconds=round(time.time() - t0, 1))
            log(f"e2e: {'PASS' if ok else 'FAIL'} {s.name}{': ' + detail if detail else ''}")
            if not ok:
                self.recover()
        return self.results

    def crashed(self) -> list[str]:
        try:
            text = (self.r.path / "logs" / "logcat.txt").read_text(errors="replace")
        except OSError:
            return []
        return crashes(text, self.pkg)

    def evidence(self, name: str) -> None:
        slug = re.sub(r"\W+", "-", name.lower())
        self.shot(f"failed-{slug}", f"where {name!r} stopped")
        logs = self.r.path / "logs"
        logs.mkdir(exist_ok=True)
        try:
            (logs / f"{slug}-ui.xml").write_text(self.emu.ui_xml())
            for n in self.emu.ui_tree():                       # in the job's log too: that is what one reads first
                log(f"  screen: [{n.role}] {n.label!r} {n.value!r} at {n.x},{n.y} {n.w}x{n.h}"
                    + ("" if n.enabled else " disabled"))
        except HarnessError:
            pass
        try:
            for e in self.pump.log(max(0, self.mark() - 25)).get("entries", []):
                log("  pump: " + self.control.entry_line(e)[:220])
        except RuntimeError:
            pass
        for line in self.emu.logcat_dump(grep=r" E .*(AndroidRuntime|controlx2|pumpx2)| W .*(Bolus|TempRate|Bluetooth)",
                                         lines=15).splitlines():
            log("  logcat: " + line[:220])
        try:
            (logs / f"{slug}-pump.json").write_text(json.dumps(self.pump.state(), indent=1))
        except RuntimeError:
            pass

    def recover(self) -> None:
        """After a failed stage: a dialog may be open and the pump mid-way, and the next stage did nothing wrong."""
        if not self.results.ok("app setup"):
            return
        try:
            self.pump.clear_faults()
            self.pump.fault("radio_on")
            st = self.pump.state()
            if st["bolus"]["active"]:
                self.pump.act("bolus/abort")
            if st["basal"]["temp_active"]:
                self.pump.act("tempbasal/stop")
            if st["basal"]["suspended"]:
                self.pump.act("resume")
        except RuntimeError as e:
            log(f"e2e: staging after a failure: {e}")
        try:
            self.emu.shell("cmd statusbar collapse", check=False, quiet=True)
            self.emu.launch(self.pkg)
            self.wait_for(r"Dashboard", 60)
            self.pump_until("the app connected again", lambda s: s["auth"]["authenticated"], 120)
        except (StageFailed, HarnessError) as e:
            log(f"e2e: the app did not come back after a failure: {e}")

    def save_logs(self) -> None:
        import shutil
        logs = self.r.path / "logs"
        logs.mkdir(exist_ok=True)
        w = self.control.work_dir()
        for name in ("faketandem.log", "bridge.log"):
            if (w / name).exists():
                shutil.copyfile(w / name, logs / name)
        try:
            (logs / "pump-requests.json").write_text(json.dumps(self.pump.log(), indent=1))
            (logs / "pump-state.json").write_text(json.dumps(self.pump.state(), indent=1))
        except RuntimeError:
            pass


def with_needs(only: list[str]) -> set[str]:
    """The named stages and every stage they need."""
    by = {s.name: s for s in STAGES}
    out: set[str] = set()
    for name in only:
        if name not in by:
            raise HarnessError(f"no stage {name!r}: {', '.join(NAMES)}")
        while name and name not in out:
            out.add(name)
            name = by[name].needs
    return out


def plan() -> str:
    width = max(map(len, NAMES))
    return "\n".join(f"{i:>2}. {s.name:<{width}}  {s.what}" for i, s in enumerate(STAGES, 1))


def run_e2e(apk: Path, *, only: list[str] | None = None, scenario: str = "", keep: bool = False) -> int:
    """The whole scripted test. Exit code 0: every stage passed; 1: a stage failed; 2: the harness's own setup did."""
    try:
        tested = cx2.tested()
    except HarnessError:
        tested = []
    r = Run.new("e2e", {"platform": "android", "devices": ["android", "pump"], "tested": tested,
                        "harness": harness_sha(), "ci_url": ci_url(), "title": "controlX2 on a simulated Mobi"})
    f = Flow(r, Path(apk), scenario=scenario)
    try:
        f.up()
    except Exception as e:                                       # noqa: BLE001 - reported as the harness's, not the app's
        log(traceback.format_exc())
        why = f"The test's own setup failed, so controlX2 was not tested: {e}"
        r.finish("error", why)
        r.update_meta(scripted={"status": "error", "summary": why})
        f.save_logs()
        render_html(r)
        return 2
    results = f.run(only)
    f.save_logs()
    table = results.table()
    (r.path / "stages.txt").write_text(table + "\n")
    (r.path / "stages.json").write_text(json.dumps([vars(s) for s in results.stages], indent=1))
    ok = sum(1 for s in results.stages if s.ok)
    failed = [s.name for s in results.stages if s.ok is False]
    summary = f"{ok} of {len(results.stages)} scripted stages passed." + \
        (f" Failed: {', '.join(failed)}." if failed else "")
    r.update_meta(stages=[vars(s) for s in results.stages],
                  scripted={"status": results.verdict(), "summary": summary})
    r.finish(results.verdict(), summary)
    render_html(r)
    print(table)
    print(f"\n{summary}\n{r.path}")
    if not keep:
        teardown()
    return 1 if failed else 0


def teardown() -> None:
    from .android import AndroidEmulator
    from .fakepump import control
    from .radio import Radio
    emu = AndroidEmulator()
    emu.logcat_stop()
    control.stop()
    emu.stop()
    Radio().stop()
