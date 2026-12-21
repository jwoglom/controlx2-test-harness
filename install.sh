#!/bin/bash
# Sets up the harness's virtualenv (.venv) with uv. Draft engineering tooling, not medical advice.
# The emulator comes from the Android SDK (ANDROID_HOME; `ch android setup`), text recognition from tesseract.
set -euo pipefail
cd "$(dirname "$0")"
command -v uv >/dev/null || { echo "install.sh: uv is required (https://docs.astral.sh/uv/)" >&2; exit 1; }
uv venv --quiet --allow-existing .venv
req=requirements.txt

uv pip install --quiet --python .venv/bin/python -r "$req"
echo "ok: $(.venv/bin/python --version), $(.venv/bin/python -c 'import PIL; print("pillow", PIL.__version__)')"
