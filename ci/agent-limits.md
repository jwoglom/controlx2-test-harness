You are running inside a deliberately restricted, non-interactive CI sandbox. These limits are intentional; do not
try to work around them.

- Bash: only `./bin/ch ...` and `sleep ...` are allowed. Every other command (ls, cat, find, python, git, curl, adb,
  ...) is denied without asking anyone. Pipes are denied too: use the commands' own `--grep` and `-n`.
- Waiting: `./bin/ch wait <seconds> --note "why"`, up to 280 s per call. `./bin/ch wait-text "<text>" --timeout 60`
  waits for text on the screen. Never wait in the background: this is one session, and once you stop to wait for a
  notification nothing resumes it, so the run ends there.
- Files: Read, Glob and Grep work inside this harness checkout (the current directory), including the run directory,
  its screenshots and its logs/ folder. Other directories, including the app's source, are not readable.
- The phone: `shot`, `tap X Y`, `tap-text "Text"` (`--exact`, `--index N`), `swipe`, `scroll up|down`, `type "text"`,
  `key back|enter|...`, `home`, `tree` (every labelled element with its position), `find`, `ocr`, `wait-text`,
  `android status`, `android launch`, `android logcat --grep "<regex>" -n 100`. Taps are in screenshot pixels.
- The pump: `pump status`, `pump show [section]`, `pump set KEY=VALUE ...` (reservoir_units, battery_percent, cgm_egv,
  iob, ...), `pump do ACTION [KEY=VALUE ...]` (suspend, resume, bolus/start units=1, bolus/abort, tempbasal/start
  percent=50 duration_minutes=30, tempbasal/stop, ...), `pump fault KIND [KEY=VALUE ...]`, `pump fault clear`,
  `pump requests -n 20`.
- The app's own debug API: `app api /api/pump/current`, `app api /api/historylog/status`.
- An app update: `app reinstall` installs this run's own build over the app and keeps its data, so Android sends the app
  MY_PACKAGE_REPLACED, as an update does. Start the app first: Android tells a stopped app nothing. The
  update ends its process; wait, then look at what comes back by itself before `android launch`.
- A phone restart: `android reboot` restarts Android and keeps the app and its data (BOOT_COMPLETED). It returns when
  the home screen is back, after a minute or more. Do it only when the change calls for it.
- Commands that boot, stop, install anything else or build are refused: the job did those outside the sandbox.
- Time: when the minutes the prompt gives you are up, every tool result from then on carries a "TIME IS UP" note.
  Stop testing then, record what is left with `./bin/ch run note "..."`, and give your final answer. A session stopped
  before its final answer leaves the run with no findings.
- If something you need is denied, do not look for another way in. Record it with `./bin/ch run note "..."` and
  continue with what you can do.
