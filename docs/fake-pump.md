# The simulated pump

> Draft engineering tooling, contributor-facing. Not medical advice. Never a real pump.

controlX2 is unmodified and talks Bluetooth to a pump it finds by scanning. Three processes make that work without
hardware:

```
controlX2 on the Android emulator
   |  Android's own Bluetooth stack
netsim (the Android SDK's virtual radio)
   |  the bridge, harness/fakepump/peripheral.py: advertises "Tandem Mobi 123", bonds, serves the pump's GATT table
faketandem (a separate program): the pump itself. Pairing, status, boluses, temp rates, history
```

`./bin/ch pump start` runs the last two. [faketandem](https://github.com/jwoglom/faketandem) is GPL-3.0, so the harness
downloads a pinned release, checks its sha256 and runs it as its own process; none of its code is here.
`CH_FAKETANDEM_BIN` names another build to run, `CH_FAKETANDEM_VERSION` another release.

## Pairing

| What a person does | Command | What the pump advertises |
|---|---|---|
| nothing yet | `ch pump off-charger` | step 0x10 |
| puts the pump on the charging pad | `ch pump charger` | step 0x11 |
| picks it up and double-taps the T button | `ch pump double-press` | step 0x12, ready for the code |

The code is made up (123456). The link asks for encryption (`CH_PUMP_REQUIRE_ENCRYPTION=1`), which is what makes Android
bond: controlX2 never asks for the bond itself. How a real Mobi's link asks for it has not been compared, so a pass
here is not proof for real hardware.

## Staging and faults

```bash
./bin/ch pump set reservoir_units=137 battery_percent=42 cgm_egv=123   # values, with no event to the app
./bin/ch pump do suspend reason=occlusion                             # something that happens on the pump
./bin/ch pump do bolus/start units=1
./bin/ch pump fault radio_off ; ./bin/ch pump fault radio_on           # out of reach, and back
./bin/ch pump fault drop_response message=InitiateBolusRequest        # the pump acts, the app never hears
./bin/ch pump fault clear
./bin/ch pump show basal ; ./bin/ch pump requests -n 20
```

faketandem's README lists every value, action and fault. `ch e2e --scenario recent-doses` starts with hours of pump
history (its `pkg/harness/scenarios`).
