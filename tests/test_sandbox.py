import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

_spec = importlib.util.spec_from_file_location("claude_sandbox", Path(__file__).resolve().parent.parent / "ci" / "claude-sandbox.py")
sandbox = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sandbox)


class InterpreterDirs(unittest.TestCase):
    """The agent's sandbox must read every link from .venv/bin/python to the interpreter, as uv lays them out."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.t = Path(os.path.realpath(self._tmp.name))
        self._saved = sandbox.HARNESS
        sandbox.HARNESS = self.t / "harness"
        (sandbox.HARNESS / ".venv" / "bin").mkdir(parents=True)

    def tearDown(self):
        sandbox.HARNESS = self._saved
        self._tmp.cleanup()

    def test_uvs_minor_version_link_is_covered(self):
        uv = self.t / "home" / ".local" / "share" / "uv" / "python"
        real = uv / "cpython-3.12.14-macos-aarch64-none" / "bin"
        real.mkdir(parents=True)
        (real / "python3.12").touch()
        (uv / "cpython-3.12-macos-aarch64-none").symlink_to(uv / "cpython-3.12.14-macos-aarch64-none")
        (sandbox.HARNESS / ".venv" / "bin" / "python").symlink_to(uv / "cpython-3.12-macos-aarch64-none" / "bin" / "python3.12")
        self.assertEqual(sandbox.interpreter_dirs(), [str(uv)])

    def test_another_interpreter_is_its_own_install(self):
        real = self.t / "opt" / "py312" / "bin"
        real.mkdir(parents=True)
        (real / "python3.12").touch()
        (sandbox.HARNESS / ".venv" / "bin" / "python").symlink_to(real / "python3.12")
        self.assertEqual(sandbox.interpreter_dirs(), [str(self.t / "opt" / "py312")])

    def test_no_link_no_reads(self):
        self.assertEqual(sandbox.interpreter_dirs(), [])


if __name__ == "__main__":
    unittest.main()
