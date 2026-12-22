"""The Android emulator, driven through adb.

Safety: this driver only ever talks to an emulator. Every adb call names its device with `-s`, the serial must be
`emulator-<port>` (adb's name for a local emulator; a phone is a hardware serial or an ip:port), and before an
install the device must say it is QEMU (`ro.kernel.qemu` or `ro.boot.qemu` is 1). A machine with phones on USB
is never touched: there is no code path here that runs adb without `-s
emulator-N`.

controlX2's phone app is Jetpack Compose without testTagsAsResourceId, so its UI tree (uiautomator) carries texts and
content descriptions, not ids: find elements by their text.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from .config import CONFIG
from .driver import Driver, UINode, clamp_to_screen
from .util import HarnessError, log, run, tmp_path, which

SERIAL_RE = re.compile(r"^emulator-\d{4,5}$")
KEYS = {"home": "KEYCODE_HOME", "back": "KEYCODE_BACK", "enter": "KEYCODE_ENTER", "return": "KEYCODE_ENTER",
        "menu": "KEYCODE_MENU", "tab": "KEYCODE_TAB", "delete": "KEYCODE_DEL", "backspace": "KEYCODE_DEL",
        "escape": "KEYCODE_ESCAPE", "app_switch": "KEYCODE_APP_SWITCH", "recents": "KEYCODE_APP_SWITCH",
        "power": "KEYCODE_POWER", "wake": "KEYCODE_WAKEUP", "sleep": "KEYCODE_SLEEP", "up": "KEYCODE_DPAD_UP",
        "down": "KEYCODE_DPAD_DOWN", "left": "KEYCODE_DPAD_LEFT", "right": "KEYCODE_DPAD_RIGHT",
        "volume_up": "KEYCODE_VOLUME_UP", "volume_down": "KEYCODE_VOLUME_DOWN"}
BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def check_serial(serial: str) -> str:
    if not SERIAL_RE.match(serial or ""):
        raise HarnessError(f"refusing adb device {serial!r}: the harness drives emulators only (emulator-<port>)")
    return serial


def sdk_tool(*parts: str) -> str:
    home = CONFIG.path("ANDROID_HOME")
    p = home.joinpath(*parts)
    if p.exists():
        return str(p)
    name = parts[-1]
    found = which(name)
    if found:
        return found
    raise HarnessError(f"{name} not found under {home} or on PATH (set ANDROID_HOME)")


def avd_env() -> dict[str, str]:
    """ANDROID_AVD_HOME for avdmanager and the emulator: without it they can disagree on where AVDs live
    (avdmanager in $XDG_CONFIG_HOME/.android/avd, the emulator in ~/.android/avd) and the emulator finds none."""
    home = CONFIG.path("ANDROID_AVD_HOME")
    home.mkdir(parents=True, exist_ok=True)
    return {"ANDROID_AVD_HOME": str(home)}


def parse_ui_xml(xml_text: str) -> list[UINode]:
    """uiautomator's dump as UINodes: label = content-desc or text, value = the text when the label is the
    content-desc, identifier = resource-id, role = the class's short name. Nodes with neither text, description nor
    id are left out (layout containers)."""
    start = xml_text.find("<?xml")
    if start < 0:
        start = xml_text.find("<hierarchy")
    if start < 0:
        raise HarnessError(f"no UI hierarchy in uiautomator's output: {xml_text[:200]!r}")
    root = ET.fromstring(xml_text[start:xml_text.rfind(">") + 1])
    out: list[UINode] = []
    for el in root.iter("node"):
        text = (el.get("text") or "").strip()
        desc = (el.get("content-desc") or "").strip()
        rid = (el.get("resource-id") or "").strip()
        if not (text or desc or rid):
            continue
        m = BOUNDS_RE.match(el.get("bounds") or "")
        if not m:
            continue
        x1, y1, x2, y2 = (int(v) for v in m.groups())
        role = (el.get("class") or "").rsplit(".", 1)[-1]
        if el.get("clickable") == "true":
            role += " clickable"
        if el.get("checkable") == "true":
            role += " checked" if el.get("checked") == "true" else " unchecked"
        label = desc or text
        value = text if desc and text and text != desc else ""
        out.append(UINode(label, value, rid, role, el.get("enabled") == "true", x1, y1, max(0, x2 - x1),
                          max(0, y2 - y1), el.get("package") or ""))
    return out


def input_text_arg(text: str) -> str:
    """`input text`'s argument, quoted for the device's shell: a space is %s to `input`."""
    if any(ord(c) > 126 or c in "\n\r\t" for c in text):
        raise HarnessError("`input text` takes printable ASCII only; type other text another way")
    return shlex.quote(text.replace("%", r"\%").replace(" ", "%s"))


class AndroidEmulator(Driver):
    kind = "android"

    def __init__(self, port: int | None = None):
        self.port = port or CONFIG.int("CH_EMULATOR_PORT")
        self.serial = check_serial(f"emulator-{self.port}")
        self._size: tuple[int, int] | None = None

    # ---------- adb, always -s emulator-N ----------
    def adb(self, *args: str, check: bool = True, timeout: int = 120, quiet: bool = False,
            capture: bool = True) -> subprocess.CompletedProcess:
        return run([sdk_tool("platform-tools", "adb"), "-s", check_serial(self.serial), *args], check=check,
                   timeout=timeout, quiet=quiet, capture=capture)

    def shell(self, cmd: str, *, check: bool = True, timeout: int = 60, quiet: bool = False) -> str:
        return self.adb("shell", cmd, check=check, timeout=timeout, quiet=quiet).stdout

    def attached(self) -> bool:
        cp = run([sdk_tool("platform-tools", "adb"), "devices"], check=False, quiet=True)
        return any(line.split("\t")[0] == self.serial and line.endswith("device")
                   for line in (cp.stdout or "").splitlines())

    def booted(self) -> bool:
        if not self.attached():
            return False
        return self.shell("getprop sys.boot_completed", check=False, quiet=True).strip() == "1"

    def assert_emulator(self) -> None:
        props = self.shell("getprop ro.kernel.qemu; getprop ro.boot.qemu", check=False, quiet=True).split()
        if "1" not in props:
            raise HarnessError(f"{self.serial} does not report itself as an emulator (ro.kernel.qemu/ro.boot.qemu); "
                               "refusing to drive it")

    # ---------- setup and lifecycle ----------
    def image(self) -> str:
        return f"system-images;android-{CONFIG.get('CH_AVD_API')};{CONFIG.get('CH_AVD_TAG')};{CONFIG.get('CH_AVD_ABI')}"

    def setup(self) -> None:
        """Install the emulator, platform-tools and the system image (sdkmanager), and create the AVD."""
        sdkmanager = sdk_tool("cmdline-tools", "latest", "bin", "sdkmanager")
        pkgs = ["emulator", "platform-tools", f"platforms;android-{CONFIG.get('CH_AVD_API')}", self.image()]
        run([sdkmanager, "--install", *pkgs], input="y\n" * 20, timeout=1800)
        self.create_avd()

    def avds(self) -> list[str]:
        cp = run([sdk_tool("emulator", "emulator"), "-list-avds"], check=False, quiet=True, env=avd_env())
        return [l.strip() for l in (cp.stdout or "").splitlines() if l.strip() and not l.startswith("INFO")]

    def create_avd(self, force: bool = False) -> None:
        name = CONFIG.get("CH_AVD_NAME")
        if name in self.avds() and not force:
            return
        avdmanager = sdk_tool("cmdline-tools", "latest", "bin", "avdmanager")
        env = avd_env()
        run([avdmanager, "create", "avd", "-n", name, "-k", self.image(), "-d", CONFIG.get("CH_AVD_DEVICE"),
             "--force"], input="no\n", timeout=300, env=env)
        ini = Path(env["ANDROID_AVD_HOME"]) / f"{name}.ini"
        if not ini.exists():
            raise HarnessError(f"avdmanager did not write {ini}: check ANDROID_AVD_HOME / ANDROID_USER_HOME")
        self.tune_avd()

    def tune_avd(self) -> None:
        """A smaller userdata partition than the device profile's (a CI runner's disk has a few GB free), and a
        hardware keyboard, so the on-screen one never covers what a test looks for."""
        cfg = CONFIG.path("ANDROID_AVD_HOME") / f"{CONFIG.get('CH_AVD_NAME')}.avd" / "config.ini"
        if not cfg.exists():
            return
        want = {"disk.dataPartition.size": CONFIG.get("CH_AVD_DATA_SIZE"), "hw.keyboard": "yes"}
        lines = [l for l in cfg.read_text().splitlines() if l.split("=", 1)[0].strip() not in want]
        cfg.write_text("\n".join(lines + [f"{k}={v}" for k, v in want.items()]) + "\n")

    def boot(self, *, wipe: bool = True, timeout: int | None = None) -> None:
        if self.booted():
            log(f"android: {self.serial} already booted")
            self.assert_emulator()
            return
        name = CONFIG.get("CH_AVD_NAME")
        if name not in self.avds():
            self.create_avd()
        self.tune_avd()
        args = [sdk_tool("emulator", "emulator"), "-avd", name, "-port", str(self.port), "-no-audio",
                "-no-boot-anim", "-no-snapshot", "-camera-back", "none", "-camera-front", "none",
                "-gpu", "swiftshader_indirect", "-no-metrics"]
        if wipe:
            args.append("-wipe-data")
        from .radio import Radio
        grpc = Radio().grpc_port()
        if grpc:                    # Bluetooth on the harness's radio (ch radio start), the fake pump's air
            args += ["-packet-streamer-endpoint", f"localhost:{grpc}"]
        if CONFIG.bool("CH_EMULATOR_HEADLESS"):
            args.append("-no-window")
        out = CONFIG.build_dir / "android"
        out.mkdir(parents=True, exist_ok=True)
        log("$ " + " ".join(shlex.quote(a) for a in args))
        with open(out / f"emulator-{self.port}.log", "ab") as fh:
            proc = subprocess.Popen(args, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True,
                                    env={**os.environ, **avd_env()})
        tmp_path(f"android-{self.port}.pid").write_text(str(proc.pid))
        deadline = time.time() + (timeout or CONFIG.int("CH_EMULATOR_BOOT_TIMEOUT"))
        while time.time() < deadline:
            if proc.poll() is not None:
                tail = (out / f"emulator-{self.port}.log").read_text(errors="replace")[-3000:]
                raise HarnessError(f"the emulator exited ({proc.returncode}):\n{tail}")
            if self.booted():
                break
            time.sleep(3)
        else:
            raise HarnessError(f"{self.serial} did not finish booting in time")
        self.assert_emulator()
        self._settle()
        log(f"android: {self.serial} booted ({self.shell('getprop ro.build.version.release', quiet=True).strip()}, "
            f"API {self.shell('getprop ro.build.version.sdk', quiet=True).strip()})")

    def _settle(self) -> None:
        """Wait for the package manager, then quiet the UI: no animations, screen on and unlocked, never sleeping."""
        for _ in range(60):
            if "package:" in self.shell("pm path android", check=False, quiet=True):
                break
            time.sleep(2)
        for cmd in ("settings put global window_animation_scale 0",
                    "settings put global transition_animation_scale 0",
                    "settings put global animator_duration_scale 0",
                    "settings put system screen_off_timeout 2147483647",
                    "settings put secure show_ime_with_hard_keyboard 0",
                    "svc power stayon true", "input keyevent KEYCODE_WAKEUP", "wm dismiss-keyguard"):
            self.shell(cmd, check=False, quiet=True)
        # A fresh image's Google apps set themselves up for minutes and starve the app under test on a CI machine.
        # Play services and the launcher stay: controlX2 needs the one, the harness the other.
        for app in ("com.google.android.apps.messaging", "com.google.android.googlequicksearchbox",
                    "com.google.android.apps.photos", "com.google.android.youtube", "com.google.android.gm",
                    "com.google.android.apps.maps", "com.google.android.as", "com.google.android.as.oss",
                    "com.google.android.configupdater", "com.android.chrome", "com.android.vending"):
            self.shell(f"pm disable-user --user 0 {app}", check=False, quiet=True)
        self._wait_home()

    def boot_id(self) -> str:
        return self.shell("cat /proc/sys/kernel/random/boot_id", check=False, quiet=True).strip()

    def reboot(self, timeout: int = 200) -> float:
        """Restart Android inside the running emulator, data kept, so apps get BOOT_COMPLETED. Seconds it took."""
        self.assert_emulator()
        before, t0 = self.boot_id(), time.time()
        if not before:
            raise HarnessError("no boot id before the reboot")
        logs = self.logcat_path()
        self.adb("reboot", timeout=30)
        while time.time() - t0 < timeout:
            time.sleep(3)
            if self.booted() and self.boot_id() not in ("", before):
                break
        else:
            raise HarnessError(f"{self.serial} did not come back within {timeout} s of a reboot")
        if logs:                                          # adb logcat ended with the old boot; go on in the same file
            self.logcat_stop()
            self.logcat_start(logs, clear=False)
        self._settle()
        return time.time() - t0

    def screen_blank(self) -> bool:
        """True when the screen is one flat colour (off, or nothing drawn yet)."""
        from PIL import Image, ImageStat
        shot = self.screenshot(tmp_path(f"android-{self.port}-blank.png"))
        return ImageStat.Stat(Image.open(shot).convert("L")).stddev[0] < 2

    def _wait_home(self, timeout: float = 120) -> None:
        """After boot: wait for a resumed activity (the launcher) and a drawn screen. sys.boot_completed comes well
        before the launcher draws on a software-rendered emulator, and a screenshot then is black."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.foreground() and not self.screen_blank():
                return
            self.shell("input keyevent KEYCODE_WAKEUP", check=False, quiet=True)
            self.shell("wm dismiss-keyguard", check=False, quiet=True)
            time.sleep(3)
        log(f"android: the screen was still blank {timeout:.0f} s after boot (foreground {self.foreground() or 'none'})")

    def stop(self) -> None:
        if self.attached():
            self.adb("emu", "kill", check=False, timeout=30)
        pidf = tmp_path(f"android-{self.port}.pid")
        if pidf.exists():
            try:
                pid = int(pidf.read_text())
                for _ in range(50):
                    os.kill(pid, 0)
                    time.sleep(0.2)
                os.kill(pid, 9)
            except (OSError, ValueError):
                pass
            pidf.unlink(missing_ok=True)

    def wake(self) -> None:
        self.shell("input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard", check=False, quiet=True)

    # ---------- apps ----------
    def install(self, app_path: Path, *, grant: bool = False) -> None:
        self.assert_emulator()
        args = ["install", "-r", "-t"]
        if grant:
            args.append("-g")
        self.adb(*args, str(app_path), timeout=600)

    def uninstall(self, package: str) -> None:
        self.adb("uninstall", package, check=False)

    def launch(self, bundle_id: str, *, terminate_first: bool = True, activity: str | None = None,
               extras: dict[str, str] | None = None) -> None:
        """Start the app; `extras` reach it as string intent extras, so they need the
        activity: the launcher fallback cannot carry them."""
        if terminate_first:
            self.terminate(bundle_id)
        act = activity or CONFIG.get("CH_ANDROID_ACTIVITY")
        comp = f"{bundle_id}/{act}" if act else ""
        if comp:
            es = "".join(f" --es {shlex.quote(k)} {shlex.quote(v)}" for k, v in (extras or {}).items())
            out = self.shell(f"am start -W -n {shlex.quote(comp)}{es}", check=False)
            if "Error" not in out:
                return
        if extras:
            raise HarnessError(f"could not start {comp or bundle_id} with its extras")
        self.shell(f"monkey -p {shlex.quote(bundle_id)} -c android.intent.category.LAUNCHER 1", quiet=True)

    def grant(self, package: str, permissions: tuple[str, ...] | list[str]) -> None:
        for perm in permissions:
            self.shell(f"pm grant {shlex.quote(package)} {shlex.quote(perm)}", check=False, quiet=True)

    def terminate(self, bundle_id: str) -> None:
        """Stop the app and wait for its process to go: Android cancels a start that finds the old one still dying."""
        self.shell(f"am force-stop {shlex.quote(bundle_id)}", check=False, quiet=True)
        deadline = time.time() + 40
        while time.time() < deadline and self.shell(f"pidof {shlex.quote(bundle_id)}", check=False, quiet=True).strip():
            time.sleep(0.5)

    def installed(self, package: str) -> bool:
        return f"package:{package}" in self.shell(f"pm list packages {shlex.quote(package)}", check=False, quiet=True)

    def updated_at(self, package: str) -> str:
        out = self.shell(f"dumpsys package {shlex.quote(package)}", check=False, quiet=True)
        m = re.search(r"lastUpdateTime=(.+)", out)
        return m.group(1).strip() if m else ""

    def foreground(self) -> str:
        out = self.shell("dumpsys activity activities | grep -E 'topResumedActivity|mResumedActivity'", check=False,
                         quiet=True)
        m = re.search(r"\s([\w.]+)/([\w.$]+)", out)
        return f"{m.group(1)}/{m.group(2)}" if m else ""

    # ---------- screen ----------
    def screenshot(self, path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "wb") as fh:
            cp = subprocess.run([sdk_tool("platform-tools", "adb"), "-s", check_serial(self.serial), "exec-out",
                                 "screencap", "-p"], stdout=fh, stderr=subprocess.PIPE, timeout=60)
        if cp.returncode != 0 or path.stat().st_size < 100:
            raise HarnessError(f"screencap failed: {cp.stderr.decode(errors='replace')[-500:]}")
        return path

    def screen_size(self) -> tuple[int, int]:
        if self._size is None:
            out = self.shell("wm size", quiet=True)
            sizes = re.findall(r"(\d+)x(\d+)", out)
            if not sizes:
                raise HarnessError(f"wm size: {out!r}")
            w, h = sizes[-1]                                     # an override, when set, comes last
            self._size = (int(w), int(h))
        return self._size

    # ---------- input ----------
    def tap(self, x: int, y: int, *, duration: float = 0.0) -> None:
        if duration > 0:
            self.shell(f"input swipe {int(x)} {int(y)} {int(x)} {int(y)} {int(duration * 1000)}", quiet=True)
        else:
            self.shell(f"input tap {int(x)} {int(y)}", quiet=True)

    def swipe(self, x1: int, y1: int, x2: int, y2: int, *, duration: float = 0.3) -> None:
        size = self.screen_size()
        x1, y1 = clamp_to_screen(size, x1, y1)
        x2, y2 = clamp_to_screen(size, x2, y2)
        self.shell(f"input swipe {x1} {y1} {x2} {y2} {max(1, int(duration * 1000))}", quiet=True)

    def drag(self, x1: int, y1: int, x2: int, y2: int, *, hold: float = 0.8, duration: float = 0.8,
             settle: float = 0.5) -> None:
        self.shell(f"input draganddrop {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int((hold + duration) * 1000)}",
                   quiet=True)

    def type_text(self, text: str) -> None:
        self.shell(f"input text {input_text_arg(text)}", quiet=True)

    def key(self, name: str) -> None:
        code = KEYS.get(name.lower(), name.upper() if name.upper().startswith("KEYCODE_") else
                        f"KEYCODE_{name.upper()}")
        self.shell(f"input keyevent {shlex.quote(code)}", quiet=True)

    def hide_keyboard(self) -> None:
        """Put the on-screen keyboard away, if it is up. The accessibility tree lists what it covers, so a tap there
        would type a key instead."""
        for _ in range(3):
            if "mInputShown=true" not in self.shell("dumpsys input_method", check=False, quiet=True):
                return
            self.key("KEYCODE_BACK")        # with the keyboard up, Back only closes it
            time.sleep(1)

    def home(self) -> None:
        self.key("home")

    # ---------- accessibility ----------
    def ui_xml(self, tries: int = 6) -> str:
        """uiautomator's dump. "null root node" comes while no window has focus (an app starting, an install just
        done: the driver run 50226963017 hit it after the link helper's install), so it is asked again for a while."""
        last = ""
        for _ in range(tries):
            out = self.adb("exec-out", "uiautomator dump /dev/tty", check=False, quiet=True, timeout=60).stdout or ""
            if "<hierarchy" in out:
                return out
            last = out
            time.sleep(1.5)
        raise HarnessError(f"uiautomator dump failed: {last[-300:]!r}")

    def ui_tree(self) -> list[UINode]:
        return parse_ui_xml(self.ui_xml())

    def window_packages(self) -> set[str]:
        """The packages whose views are in uiautomator's window tree (the active window: an app still showing its
        starting window, a black or blank splash, has none of its own views there yet)."""
        try:
            return set(re.findall(r'package="([^"]+)"', self.ui_xml()))
        except HarnessError:
            return set()

    def wait_drawn(self, pkg: str, timeout: float = 90) -> bool:
        """Wait until `pkg` is resumed and its views are in the window tree: launched and drawn, not a splash."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.foreground().startswith(pkg + "/") and pkg in self.window_packages():
                return True
            time.sleep(2)
        return False

    # ---------- logs ----------
    def logcat_path(self) -> Path | None:
        p = tmp_path(f"logcat-{self.port}.path")
        return Path(p.read_text()) if p.exists() else None

    def logcat_start(self, path: Path, *, clear: bool = True) -> int:
        """logcat into a file in the background (cleared first). The emulator holds made-up data only."""
        if clear:
            self.adb("logcat", "-c", check=False, quiet=True)
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "ab")
        proc = subprocess.Popen([sdk_tool("platform-tools", "adb"), "-s", check_serial(self.serial), "logcat", "-v",
                                 "threadtime"], stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
        tmp_path(f"logcat-{self.port}.pid").write_text(str(proc.pid))
        tmp_path(f"logcat-{self.port}.path").write_text(str(path))
        return proc.pid

    def logcat_stop(self) -> None:
        tmp_path(f"logcat-{self.port}.path").unlink(missing_ok=True)
        pidf = tmp_path(f"logcat-{self.port}.pid")
        if pidf.exists():
            try:
                os.kill(int(pidf.read_text()), 15)
            except (OSError, ValueError):
                pass
            pidf.unlink(missing_ok=True)

    def logcat_dump(self, *, grep: str | None = None, lines: int = 200) -> str:
        out = self.adb("logcat", "-d", "-v", "threadtime", "-t", str(max(lines * 20, 2000)), quiet=True,
                       timeout=60).stdout or ""
        rows = out.splitlines()
        if grep:
            rx = re.compile(grep, re.I)
            rows = [r for r in rows if rx.search(r)]
        return "\n".join(rows[-lines:])
