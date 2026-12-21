# controlx2-test-harness

> Draft engineering tooling, contributor-facing. Not medical advice.

End-to-end tests of controlX2 (an Android and Wear OS app for Tandem insulin pumps) on an Android emulator against a
simulated pump. README.md says how to run them and what they cover; docs/fake-pump.md how the pump is simulated.

## Rules

- **Emulator and simulated pump only.** Every adb call goes through `AndroidEmulator.adb`, which names
  `-s emulator-<port>` and refuses anything else (harness/android.py `check_serial`). The Bluetooth peripheral opens
  Android's virtual radio only (harness/fakepump/radio.py). Never add a path to a real phone, watch, pump or radio.
- **Made-up data only.** No real glucose values, doses, names, serial numbers, device ids or tokens in code, tests,
  commits, logs, reports or prompts.
- **The scripted test and the agentic test sit side by side**; neither replaces the other.
- **A dose stage is decided on the pump's own record**, and passes only when the app's screen agrees with it.
- **faketandem is GPL-3.0**: run it as a separate process; never copy its code in here.
- **The build job runs the change's own code**, so it gets no secret. The agent gets no GitHub token and no network
  (ci/claude-sandbox.py); keep the daemon's allowlist (harness/daemon.py) to driving commands.
- **Commits**: James Woglom <192620+jwoglom@users.noreply.github.com>; no Co-Authored-By, Claude-Session or
  "Generated with" lines. Write another repository's PR as owner/repo#N.
- Comments are short and say why something exists.

## Working on it

```bash
./install.sh && .venv/bin/python -m unittest discover -s tests -t .
./bin/ch pump selftest          # the simulated pump and its Bluetooth side, no emulator needed
```

A new scripted stage: a `Stage` in harness/e2e.py's STAGES and a method of the same name. Elements are found by their
text, since the app sets no test tags. A new driving command goes in harness/cli.py, and in harness/daemon.py's
FORWARD only if the agent should have it.
