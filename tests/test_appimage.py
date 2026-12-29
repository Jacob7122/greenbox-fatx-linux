"""Paths only the AppImage takes: the helper fed over stdin, and udisks without PyGObject."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from greenbox import atasec, devices, udisks_lite  # noqa: E402
from greenbox.fatx import FatxError  # noqa: E402


class Helper(unittest.TestCase):
    def test_runs_from_stdin_alone(self):
        with mock.patch.dict(os.environ, {"APPIMAGE": "/x.AppImage", "APPDIR": "/tmp/x"}):
            command, preamble = atasec._command(), atasec._preamble()
        self.assertEqual(command[:2], ["pkexec", "/usr/bin/python3"])
        # Not as root, and with a request that names no disk: the helper must
        # load, refuse, and answer in JSON.
        done = subprocess.run(command[1:], input=preamble + json.dumps({"action": "none"}) + "\n",
                              capture_output=True, text=True, cwd="/", timeout=30)
        self.assertIn("error", json.loads(done.stdout), done.stderr)
        self.assertEqual(done.stderr, "")

    def test_password_is_not_in_the_command(self):
        with mock.patch.dict(os.environ, {"APPIMAGE": "/x.AppImage", "APPDIR": "/tmp/x"}), \
                mock.patch.object(atasec.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout='{"error": "error", "message": "x"}')
            with self.assertRaises(FatxError):
                atasec._ask({"action": "status", "password": "ab" * 32})
        self.assertNotIn("ab" * 32, " ".join(run.call_args.args[0]))
        self.assertIn("ab" * 32, run.call_args.kwargs["input"])

    def test_normal_install_unchanged(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("APPIMAGE", None)
            self.assertEqual(atasec._preamble(), "")


class Fallback(unittest.TestCase):
    def test_used_without_pygobject(self):
        with mock.patch.dict(sys.modules, {"gi": None}), \
                mock.patch.object(udisks_lite, "available", return_value=True), \
                mock.patch.object(udisks_lite, "open_fd", return_value=7) as opened:
            self.assertEqual(devices._udisks_open("/dev/example", True), 7)
        path, writable, flags = opened.call_args.args
        self.assertTrue(writable and flags & os.O_EXCL)

    def test_clear_error_without_either(self):
        with mock.patch.dict(sys.modules, {"gi": None}), \
                mock.patch.object(udisks_lite, "available", return_value=False):
            with self.assertRaisesRegex(FatxError, "PyGObject"):
                devices._udisks_open("/dev/example", False)


if __name__ == "__main__":
    unittest.main()
