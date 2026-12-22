# controlx2-test-harness

> Draft engineering tooling for contributors. Not medical advice. It runs an Android emulator and a simulated pump
> with made-up data only, never a real pump. A pass here says nothing about how the app behaves with a real pump.

Builds [controlX2](https://github.com/jwoglom/controlX2) from a branch, commit or PR, installs it on an Android
emulator, pairs it over Bluetooth with a simulated Tandem Mobi
([faketandem](https://github.com/jwoglom/faketandem)) and uses it the way a person would. The app is not modified, and
its real Bluetooth, pairing and message code runs ([docs/fake-pump.md](docs/fake-pump.md)).

Two tests run one after the other; neither replaces the other:

1. **Scripted** (`ch e2e`): fixed stages, each PASS or FAIL. A dose stage passes only when the pump's own record and
   the app's screen agree.
2. **Agentic** (`ci/agent-run.sh`): Claude reads the change under test, then tries it in the running app, in a
   sandbox.

## Start a run

On GitHub (Actions, "controlX2 e2e", Run workflow), or:

```bash
gh workflow run controlx2-e2e.yml -R jwoglom/controlx2-test-harness -f controlx2=main
gh workflow run controlx2-e2e.yml -R jwoglom/controlx2-test-harness \
  -f controlx2=https://github.com/jwoglom/controlX2/pull/NUMBER
gh workflow run controlx2-e2e.yml -R jwoglom/controlx2-test-harness \
  -f pumpx2=https://github.com/jwoglom/pumpX2/pull/NUMBER          # controlX2 main, built on that pumpX2
```

| Input | |
|---|---|
| `controlx2` | a branch, tag, commit, `#N` or PR link; a PR is tested at its head; `#N + #M` tests two merged together |
| `pumpx2` | also build pumpX2 from this ref; blank: the release controlX2 pins |
| `agent`, `agent_minutes`, `agent_instructions`, `claude_model` | the agentic test |
| `stages` | only these scripted stages and the ones they need, e.g. `bolus cancelled, reconnects` |
| `scenario` | hours of pump history before the app connects, e.g. `recent-doses` |
| `post_comment` | on unless turned off: post the result on the PR, and hide this harness's earlier comments there |
| `agent_check` | instead of the agent, try its sandbox and tools with a stand-in for Claude; needs no credential |

The run's page shows the result, with two files that open without unpacking: `report.html` (the verdict, every
screenshot, the stages) and `comment.md` (the PR comment). A separate Claude review reads the finished run and picks the
screenshots that show the change; the report and the comment lead with its verdict, its text and those screenshots. The
other artifacts hold the whole run (screenshots, the app's log, the pump's request log) and `osaid-review-result`, which
review.osaidprojects.org can read once it is [set up there](docs/osaid-review.md). The app is built once per commit and
cached.

To read a comment before it is posted, run with `post_comment=false`, then post it with the "PR comment from a run"
workflow (`pr-comment.yml`, inputs `run_id` and `pr`). With `post=false` that workflow only writes the two files again.

### Settings

Repository secrets, all optional:

- `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`: without one, only the scripted test runs, and the result says so.
- `HARNESS_APP_ID` and `HARNESS_APP_KEY`: a GitHub App that may write pull request comments on the repositories under
  test. Without it the comment's text is still in `comment.md`.
- `HARNESS_USER_PAT`: a user's fine-grained token that reaches only this repository. GitHub takes a comment's images from
  user tokens only, so it uploads the screenshots, and the App posts the comment. Without it the comment has captions
  and a link to the run.

## The scripted stages

| Stage | Passes when |
|---|---|
| app starts | the apk installs, opens and does not crash |
| pump found | past the safety warning, the pump finder lists the simulated Mobi |
| pairing steps | the charging pad and the double tap, followed from the pump's adverts |
| paired | the six-digit code, Android's bond and the pump's key exchange |
| app setup | insulin delivery actions turned on, then the home screen |
| pump status | battery and insulin on the dashboard are the pump's |
| CGM reading | the pump's CGM reading on the dashboard |
| bolus delivered | a small bolus confirmed in the app and delivered in full by the pump |
| bolus cancelled | a second bolus stopped part-way from the app |
| temp rate set | a temp rate from the Actions screen, running on the pump |
| temp rate stopped | and stopped from the app |
| insulin stopped | all delivery suspended from the app |
| insulin resumed | and resumed from the app |
| reconnects | the link drops, comes back, and new values reach the dashboard |
| history synced | the pump's history log reaches the app's database |

A stage whose need failed is not run. After a failure the pump and the app are put back in order, so one broken
screen does not fail the rest.

## What it does not cover

- **Real hardware.** Radio range, a real Mobi's timing and its own refusals. Where faketandem's behaviour is not
  confirmed on a real pump, its README says so.
- **The watch.** The Wear OS app is not built or tested, nor is anything that needs a watch linked to the phone.
- **The t:slim X2.** The simulated pump is a Mobi, so the t:slim's pairing and screens are not reached.
- **Newer pumpX2.** controlX2 main does not compile on pumpX2 1.9.2 or later (`BolusType.FOOD1` and `FOOD2` are gone),
  so `pumpx2` needs 1.9.0 or a branch near it until controlX2 is ported.
- **Yet to be scripted:** alerts and alarms, Control-IQ modes, profiles, cartridge changes, CGM sessions, Nightscout
  and xDrip+ uploads. The agent can try most of these with the simulated pump.
- **Long runs.** A run lasts minutes, so nothing about hours in the background, sleep or battery use.

## On your own computer

It needs [uv](https://docs.astral.sh/uv/), the Android SDK (`ANDROID_HOME`), Java 21, Go and tesseract, on Linux with
KVM or on a Mac.

```bash
./install.sh
./bin/ch android setup                          # the emulator and its system image, once
./bin/ch app checkout --controlx2 main && ./bin/ch app build
./bin/ch e2e --keep                             # CH_EMULATOR_HEADLESS=0 shows the emulator's window
./bin/ch e2e --plan                             # what the stages are; runs nothing
```

With `--keep` the emulator, the pump and the app stay up to use by hand: `ch tree`, `ch tap-text`, `ch shot`,
`ch pump do suspend`, `ch pump requests` (`ch --help` has them all). It only ever drives an emulator: a phone plugged in
over USB is refused.

## Credits

The emulator, radio, simulated-pump and sandbox parts are adapted from jwoglom/rockit-test-harness and
jwoglom/trio-test-harness. faketandem is GPL-3.0 and runs as a separate program.
