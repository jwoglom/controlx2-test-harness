"""Configuration: harness.env (repo root) + environment variables + defaults.

Every value can be overridden by an environment variable of the same name. Never put a secret in the repo:
harness.env and .env are git-ignored, and CI passes tokens only as environment variables.
"""
from __future__ import annotations

import os
import platform
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / "harness.env"


def _android_home() -> str:
    for k in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if os.environ.get(k):
            return os.environ[k]
    mac = Path.home() / "Library/Android/sdk"
    return str(mac if platform.system() == "Darwin" else Path.home() / "Android/Sdk")


def _avd_abi() -> str:
    return "arm64-v8a" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"


DEFAULTS = {
    # ---- what is under test ----
    "CONTROLX2_DIR": str(REPO_ROOT / "controlx2"),  # the controlX2 checkout the harness builds from
    "CH_CONTROLX2_REPO": "jwoglom/controlX2",
    "CH_CONTROLX2_REF": "main",
    "PUMPX2_DIR": str(REPO_ROOT / "pumpx2"),        # a pumpX2 checkout, only when one is asked for (--pumpx2)
    "CH_PUMPX2_REPO": "jwoglom/pumpX2",
    "CH_ANDROID_PACKAGE": "com.jwoglom.controlx2",
    "CH_ANDROID_ACTIVITY": ".MainActivity",
    # ---- the app's own debug API (harness/app.py), reached only over `adb forward` on 127.0.0.1 ----
    "CH_APP_API_PORT": "18282",
    # ---- Android emulator ----
    "ANDROID_HOME": _android_home(),
    "ANDROID_AVD_HOME": str(Path.home() / ".android/avd"),   # one folder for avdmanager and the emulator (newer
                                                    #   cmdline-tools follow XDG_CONFIG_HOME, the emulator does not)
    "CH_AVD_NAME": "ControlX2Harness",
    "CH_AVD_API": "35",
    "CH_AVD_TAG": "google_apis",
    "CH_AVD_ABI": _avd_abi(),
    "CH_AVD_DEVICE": "pixel_6",
    "CH_AVD_DATA_SIZE": "2G",                       # userdata partition (the device profile's 6G does not fit a CI disk)
    "CH_EMULATOR_PORT": "5554",                     # console port: the emulator is adb serial emulator-<port>
    "CH_EMULATOR_HEADLESS": "1",                    # 0: show the emulator window (a desktop only)
    "CH_EMULATOR_BOOT_TIMEOUT": "600",
    # ---- Bluetooth: the virtual radio (netsim, harness/radio.py) ----
    "CH_NETSIMD": "",                               # blank = $ANDROID_HOME/emulator/netsimd
    "CH_RADIO_HCI_PORT": "0",                       # netsimd's HCI socket server when the harness starts it; 0 = any
    "CH_RADIO_INSTANCE": "0",                       # netsimd's instance; 2 or more keeps this harness's air apart
    # ---- the fake pump: faketandem behind a Bumble peripheral on netsim (ch pump; docs/fake-pump.md) ----
    "CH_FAKETANDEM_VERSION": "main-20261207-c140cc4",   # the faketandem release run (GPL-3.0: run, never vendored)
    "CH_FAKETANDEM_REF": "76252e03e98337128fab231166bf9b7dc3734340",   # a commit to build with Go instead of the
                                                    #   release: the first whose home screen and CGM answers follow the
                                                    #   pump. Blank it once a release has that, and pin the release above
    "CH_FAKETANDEM_BIN": "",                        # a faketandem binary to run instead of the release
    "CH_FAKETANDEM_API_PORT": "18080",              # its HTTP API on 127.0.0.1
    "CH_FAKETANDEM_VIRTUAL_PORT": "18081",          # its virtual GATT link on 127.0.0.1
    "CH_PUMP_TRANSPORT": "android-netsim",          # the air: android-netsim[:localhost:PORT][,instance=N][,name=..]
    "CH_PUMP_PAIRING_STATE": "DiscoverableOnly",    # at start: step 0x10, off the charger
    "CH_PUMP_NAME": "",                             # blank: faketandem's, "Tandem Mobi 123" (a made-up number)
    "CH_PUMP_ADDRESS": "",                          # blank: a static random address made from the name
    "CH_PUMP_MAX_MTU": "517",                       # the largest ATT MTU offered to a central
    "CH_PUMP_AFTER_BOND_DISCONNECT": "keep",        # keep (faketandem's state machine) | a pairing state to go to
    "CH_PUMP_BONDS": "one",                         # one (a new bond replaces the last) | many
    "CH_PUMP_REQUIRE_ENCRYPTION": "1",              # 1: the pump service needs an encrypted link, which is what
                                                    #   makes Android bond (controlX2 never calls createBond itself)
    "CH_PUMP_SECURITY_REQUEST": "0",                # 1: ask each new central to pair (SMP Security Request)
    # ---- run bookkeeping ----
    "CH_RUNS_DIR": str(REPO_ROOT / "runs"),
    "CH_BUILD_DIR": str(REPO_ROOT / "build"),
}


def _load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.split(" #", 1)[0].split("\t#", 1)[0].strip().strip('"').strip("'")
        out[k.strip()] = os.path.expanduser(v)
    return out


@dataclass
class Config:
    values: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls) -> "Config":
        vals = dict(DEFAULTS)
        vals.update(_load_env_file(ENV_FILE))
        vals.update(_load_env_file(REPO_ROOT / ".env"))
        for k in DEFAULTS:
            if k in os.environ:
                vals[k] = os.environ[k]
        return cls(vals)

    def get(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)

    def set(self, key: str, value: str) -> None:
        """Command-line override, for this process and the commands it starts."""
        self.values[key] = value
        os.environ[key] = value

    def bool(self, key: str) -> bool:
        return self.values.get(key, "").lower() in ("1", "true", "yes", "on")

    def int(self, key: str) -> int:
        return int(self.values[key])

    def path(self, key: str) -> Path:
        return Path(self.values[key]).expanduser()

    @property
    def runs_dir(self) -> Path:
        p = self.path("CH_RUNS_DIR")
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def build_dir(self) -> Path:
        p = self.path("CH_BUILD_DIR")
        p.mkdir(parents=True, exist_ok=True)
        return p


CONFIG = Config.load()
