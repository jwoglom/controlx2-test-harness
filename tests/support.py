"""Test helpers: a temporary runs folder, so tests never touch runs/."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness.config import CONFIG


class TempRuns(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._saved = CONFIG.values.get("CH_RUNS_DIR")
        CONFIG.values["CH_RUNS_DIR"] = str(self.tmp / "runs")

    def tearDown(self):
        CONFIG.values["CH_RUNS_DIR"] = self._saved
        self._tmp.cleanup()
