import os
import unittest
from unittest import mock

from harness import daemon


class Allowlist(unittest.TestCase):
    def test_command_parsing(self):
        self.assertEqual(daemon._command(["shot", "--name", "x"]), ("shot", "x"))
        self.assertEqual(daemon._command(["--run", "/r", "android", "status"]), ("android", "status"))

    def test_allowed(self):
        for ok in (["shot"], ["tap-text", "Next"], ["tree"], ["android", "launch"], ["android", "logcat", "--grep", "x"], ["android", "reboot"],
                   ["app", "api", "/api/pump/current"], ["app", "reinstall"], ["pump", "show"], ["pump", "do", "suspend"],
                   ["pump", "fault", "radio_off"], ["radio", "status"]):
            self.assertTrue(daemon.allowed(ok), ok)
        for bad in (["android", "boot"], ["android", "install", "x.apk"], ["android", "setup"], ["app", "build"],
                    ["app", "seed"], ["app", "install", "x.apk"], ["app", "checkout"], ["pump", "start"], ["pump", "stop"], ["pump", "fetch"],
                    ["e2e"], ["daemon", "stop"], ["radio", "start"], []):
            self.assertFalse(daemon.allowed(bad), bad)

    def test_forwarding_only_for_the_agent(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CH_VIA_DAEMON", None)
            self.assertFalse(daemon.should_forward(["shot"]))
        with mock.patch.dict(os.environ, {"CH_VIA_DAEMON": "1"}):
            self.assertTrue(daemon.should_forward(["shot"]))
            self.assertTrue(daemon.should_forward(["android", "boot"]))   # forwarded, then refused
            self.assertFalse(daemon.should_forward(["run", "note", "x"]))
            self.assertFalse(daemon.should_forward(["wait", "5"]))

    def test_refused_without_contacting_the_daemon(self):
        with mock.patch.dict(os.environ, {"CH_VIA_DAEMON": "1"}):
            self.assertEqual(daemon.forward(["pump", "stop"]), 2)

    def test_handle_refuses(self):
        self.assertEqual(daemon._handle({"argv": ["app", "build"]})["code"], 2)

    def test_socket_path_is_short(self):
        self.assertLess(len(str(daemon.socket_path())), 100)


if __name__ == "__main__":
    unittest.main()
