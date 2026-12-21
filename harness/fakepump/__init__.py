"""A fake Tandem Mobi on a virtual Bluetooth radio: faketandem's pump behind a Bumble BLE peripheral.

Draft engineering tooling, contributor-facing; not medical advice. Emulators and made-up data only: never a real pump.

Two processes, both started by `ch pump start` (control.py):

    faketandem   the pump (github.com/jwoglom/faketandem, GPL-3.0). The harness runs a pinned release binary and
                 talks to it only over its two local protocols: the virtual GATT link (vgatt.py, newline-delimited
                 JSON on 127.0.0.1) and its HTTP API (api.py). None of its code is in this repository.
    the bridge   `python -m harness.fakepump serve` (peripheral.py): a Bumble device on the air (radio.py: Android's
                 netsim, or an in-process link in tests) that advertises like a Mobi, mirrors faketandem's GATT
                 table, bonds Just Works, and passes every read, write and subscription through to faketandem and
                 every notification back.

What a Mobi advertises: the name `Tandem Mobi <n>` and
manufacturer data for company 0x059D whose last byte is the pairing step: 0x10 discoverable, 0x11 on the charger's
pad, 0x12 ready for the six-digit code after the double-press. faketandem's pairing states map onto those steps.
"""
from __future__ import annotations

TANDEM_COMPANY_ID = 0x059D
PUMP_SERVICE = "0000fdfb-0000-1000-8000-00805f9b34fb"
CURRENT_STATUS = "7b83fff6-9f77-4e5c-8064-aae2c24838b9"
AUTHORIZATION = "7b83fff9-9f77-4e5c-8064-aae2c24838b9"

# faketandem's pairing states (its docs/PAIRING_FLOW.md) and the step byte each advertises.
NOT_DISCOVERABLE = "NotDiscoverable"
DISCOVERABLE_ONLY = "DiscoverableOnly"
PAIR_STEP_1 = "PairStep1"
PAIR_STEP_2 = "PairStep2"
PAIRING_STATES = (NOT_DISCOVERABLE, DISCOVERABLE_ONLY, PAIR_STEP_1, PAIR_STEP_2)
STEP_BYTE = {NOT_DISCOVERABLE: 0x10, DISCOVERABLE_ONLY: 0x10, PAIR_STEP_1: 0x11, PAIR_STEP_2: 0x12}


def pairing_state(name: str) -> str:
    """A pairing state by its name, any case ("pairstep2" is PairStep2)."""
    for s in PAIRING_STATES:
        if s.lower() == (name or "").strip().lower():
            return s
    raise ValueError(f"unknown pairing state {name!r}: {', '.join(PAIRING_STATES)}")
