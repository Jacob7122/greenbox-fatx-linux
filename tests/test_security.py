"""EEPROM decoding and ATA security. Everything is made up here: the EEPROMs are
built from invented keys, the drive is a mock, and no device is ever opened."""
import ctypes
import hashlib
import hmac
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from greenbox import atasec, devices, eeprom  # noqa: E402
from greenbox.fatx import FatxError, ReadOnly  # noqa: E402

KEY = bytes(range(0x10, 0x20))
ONLINE = bytes(range(0xA0, 0xB0))
MODEL, SERIAL = "TEST DISK 8GB", "  AB12"
PASSWORD = eeprom.hdd_password(KEY, MODEL, SERIAL)
IV = (0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0)


def synthetic(version, region=1):
    states = eeprom._STATES[version]
    plain = b"CONFOUND" + KEY + struct.pack("<I", region)
    digest = eeprom._console_hash(states, plain)
    factory = b"000000000000" + bytes.fromhex("0050f2000001") + bytes(2) + ONLINE + \
        struct.pack("<II", 0x00400100, 0)
    user = bytes(range(92))
    return (digest + eeprom._rc4(eeprom._console_hash(states, digest), plain)
            + struct.pack("<I", eeprom._checksum(factory)) + factory
            + struct.pack("<I", eeprom._checksum(user)) + user + bytes(64))


class Crypto(unittest.TestCase):
    def test_sha1_matches_hashlib(self):
        first = bytes(range(64))
        state = eeprom._compress(IV, first)
        for n in (0, 20, 28, 55):
            data = b"q" * n
            self.assertEqual(eeprom._finish(state, data), hashlib.sha1(first + data).digest())

    def test_console_hash_is_hmac(self):
        block = KEY + bytes(48)
        states = tuple(eeprom._compress(IV, bytes(b ^ pad for b in block)) for pad in (0x36, 0x5C))
        self.assertEqual(eeprom._console_hash(states, b"x" * 28), hmac.digest(KEY, b"x" * 28, "sha1"))

    def test_rc4_published_vector(self):
        self.assertEqual(eeprom._rc4(b"Key", b"Plaintext").hex(), "bbf316e8d940af0ad3")

    def test_checksum_satisfies_console_rule(self):
        """Words plus checksum, with end-around carry, must give FFFFFFFF."""
        data = b"\xff" * 40 + b"\x12\x34\x56\x78"
        total = sum(struct.unpack("<11I", data)) + eeprom._checksum(data)
        while total >> 32:
            total = (total & 0xFFFFFFFF) + (total >> 32)
        self.assertEqual(total, 0xFFFFFFFF)


class Parse(unittest.TestCase):
    def test_every_version(self):
        for version in eeprom._STATES:
            got = eeprom.parse(synthetic(version))
            self.assertEqual((got.version, got.hdd_key, got.online_key), (version, KEY, ONLINE))
            self.assertEqual((got.serial, got.mac, got.region, got.video, got.checksums_ok),
                             ("0" * 12, "00:50:F2:00:00:01", "North America", "NTSC-M", True))

    def test_damage(self):
        for at in (0, 0x14, 0x2F):
            data = bytearray(synthetic("1.0"))
            data[at] ^= 1
            got = eeprom.parse(data)
            self.assertEqual((got.version, got.hdd_key, got.region), (None, None, None))
            self.assertEqual(got.serial, "0" * 12)
        for at in (0x34, 0x64, 0x60):
            data = bytearray(synthetic("1.0"))
            data[at] ^= 1
            got = eeprom.parse(data)
            self.assertEqual((got.checksums_ok, got.hdd_key), (False, KEY))

    def test_refused(self):
        for data in (b"", bytes(255), bytes(256), b"\xff" * 256):
            self.assertRaises(FatxError, eeprom.parse, data)

    def test_repr_has_no_keys(self):
        text = repr(eeprom.parse(synthetic("1.6")))
        for key in (KEY, ONLINE):
            self.assertNotIn(repr(key)[2:-1], text)
            self.assertNotIn(key.hex(), text.lower())

    def test_typed_key(self):
        self.assertEqual(eeprom.parse_hdd_key(KEY.hex(" ").upper() + "\n"), KEY)
        for bad in ("", "12", "zz" * 16, KEY.hex() + "00"):
            with self.assertRaises(FatxError) as caught:
                eeprom.parse_hdd_key(bad)
            if bad:
                self.assertNotIn(bad, str(caught.exception))

    def test_password(self):
        want = hmac.digest(KEY, b"TEST DISK 8GB  AB12", "sha1") + bytes(12)
        self.assertEqual(eeprom.hdd_password(KEY, "TEST DISK 8GB   ", "  AB12  "), want)
        self.assertEqual(eeprom.hdd_password(KEY, b"TEST DISK 8GB", b"  AB12"), want)
        for args in ((KEY[:5], "a", "b"), (KEY, " ", ""), (KEY, "\u2603", "b")):
            self.assertRaises(FatxError, eeprom.hdd_password, *args)


class Drive:
    """A pretend drive behind the ioctl."""

    def __init__(self, enabled=True, locked=True, frozen=False, expired=False, supported=True):
        self.bits = supported | enabled << 1 | locked << 2 | frozen << 3 | expired << 4 | 1 << 8
        self.model, self.serial, self.sent, self.lies = MODEL, SERIAL, [], False
        self.deaf = False

    def identity(self):
        data = bytearray(512)
        for word, size, text in ((27, 40, self.model), (10, 20, self.serial)):
            raw = bytearray(text.encode().ljust(size))
            raw[::2], raw[1::2] = raw[1::2], raw[::2]
            data[2 * word:2 * word + size] = raw
        data[256:258] = self.bits.to_bytes(2, "little")
        data[510] = 0xA5
        data[511] = -sum(data) & 0xFF
        return data

    def ioctl(self, fd, h):
        cdb = ctypes.string_at(h.cmdp, 16)
        assert (h.interface_id, h.cmd_len, h.dxfer_len, cdb[0], cdb[6]) == (83, 16, 512, 0x85, 1)
        if self.deaf:
            h.host_status = 7
        elif cdb[14] == 0xEC:
            assert (h.dxfer_direction, cdb[1], cdb[2]) == (-3, 8, 0x0E)
            ctypes.memmove(h.dxferp, bytes(self.identity()), 512)
        else:
            assert (h.dxfer_direction, cdb[1], cdb[2]) == (-2, 10, 0x06)
            block = ctypes.string_at(h.dxferp, 512)
            self.sent.append((cdb[14], block))
            if block == bytes(2) + PASSWORD + bytes(478):
                self.bits &= ~{0xF2: 4, 0xF6: 2}[cdb[14]]
            elif not self.lies:
                h.status = 2


class Security(unittest.TestCase):
    """The application and the helper together, joined without a process."""

    def setUp(self):
        self.drive = Drive()
        self.guard = mock.Mock(return_value=(mock.Mock(path="/dev/sdq"), "8:0"))
        self.runs = []
        self.opened = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        real_open = os.open

        def fake_open(path, flags, *more, **kw):
            if path != "/dev/sdq":
                return real_open(path, flags, *more, **kw)
            self.opened.append(flags)
            return real_open(os.devnull, os.O_RDONLY)
        for target, name, value in (
                (devices, "_find", self.guard), (devices, "check_writable", self.guard),
                (devices, "_check_fd", mock.Mock()), (atasec, "_ioctl", lambda fd, h: self.drive.ioctl(fd, h)),
                (atasec, "_RUN_DIR", tmp.name + "/run"), (atasec, "_seen", {}),
                (atasec.os, "open", fake_open), (atasec.subprocess, "run", self.run_helper)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_helper(self, command, input, **options):
        self.runs.append((command, input, options))
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(input)), mock.patch.object(sys, "stdout", out):
            code = atasec._helper()
        return subprocess.CompletedProcess(command, code, out.getvalue(), "")

    def test_status(self):
        got = atasec.status("/dev/sdq")
        self.assertEqual(got, atasec.Security(True, True, True, False, False, MODEL, SERIAL))
        self.assertEqual(eeprom.hdd_password(KEY, got.model, got.serial), PASSWORD)
        self.assertEqual(self.drive.sent, [])

    def test_unlock_then_disable(self):
        atasec.status("/dev/sdq")
        self.assertFalse(atasec.unlock("/dev/sdq", PASSWORD).locked)
        self.assertFalse(atasec.disable("/dev/sdq", PASSWORD).enabled)
        self.assertEqual([c for c, _ in self.drive.sent], [0xF2, 0xF6])
        self.assertTrue(all(f & os.O_EXCL for f in self.opened[1:]))
        self.assertFalse(any(f & (os.O_RDWR | os.O_WRONLY) for f in self.opened))

    def test_password_only_on_stdin(self):
        atasec.status("/dev/sdq")
        with mock.patch.object(atasec.os, "geteuid", return_value=1000), \
                mock.patch.object(atasec, "_marker", return_value=Path(atasec._RUN_DIR + "x")):
            atasec.unlock("/dev/sdq", PASSWORD)
        command, sent, options = self.runs[-1]
        self.assertEqual(command[0], "pkexec")
        self.assertIn(PASSWORD.hex(), sent)
        self.assertNotIn(PASSWORD.hex(), " ".join(command))
        self.assertEqual(options, {"capture_output": True, "text": True})
        self.assertNotIn(PASSWORD.hex(), repr(dict(os.environ)))

    def test_one_failure_stops(self):
        wrong = b"\x01" * 32
        for lies in (False, True):      # an adapter may claim success
            with self.subTest(lies=lies):
                self.drive = Drive()
                self.drive.lies = lies
                atasec.status("/dev/sdq")
                with self.assertRaises(atasec.AttemptFailed) as caught:
                    atasec.unlock("/dev/sdq", wrong, power_cycled=True)
                self.assertNotIn(wrong.hex(), str(caught.exception))
                for _ in range(3):
                    with self.assertRaises(atasec.NotSent):
                        atasec.unlock("/dev/sdq", PASSWORD)
                self.assertEqual(len(self.drive.sent), 1)
        self.assertFalse(atasec.unlock("/dev/sdq", PASSWORD, power_cycled=True).locked)

    def test_refused_without_sending(self):
        for drive, action in ((Drive(frozen=True), atasec.unlock), (Drive(expired=True), atasec.unlock),
                              (Drive(supported=False), atasec.unlock), (Drive(), atasec.disable),
                              (Drive(locked=False, frozen=True), atasec.disable)):
            self.drive = drive
            atasec.status("/dev/sdq")
            self.assertRaises(atasec.NotSent, action, "/dev/sdq", PASSWORD)
            self.assertEqual(drive.sent, [])

    def test_nothing_to_do(self):
        self.drive = Drive(enabled=False, locked=False)
        atasec.status("/dev/sdq")
        atasec.unlock("/dev/sdq", PASSWORD)
        atasec.disable("/dev/sdq", PASSWORD)
        self.assertEqual(self.drive.sent, [])

    def test_other_drive(self):
        self.assertRaises(atasec.NotSent, atasec.unlock, "/dev/sdq", PASSWORD)     # no status yet
        atasec.status("/dev/sdq")
        for name in ("model", "serial"):
            self.drive = Drive()
            setattr(self.drive, name, "OTHER")
            self.assertRaises(atasec.NotSent, atasec.unlock, "/dev/sdq", PASSWORD)
            self.assertEqual(self.drive.sent, [])

    def test_guard_runs_on_both_sides(self):
        atasec.status("/dev/sdq")
        good = self.guard.return_value
        for effects in ([ReadOnly("busy")], [good, ReadOnly("mounted meanwhile")]):
            self.guard.side_effect = effects
            self.assertRaises(ReadOnly, atasec.unlock, "/dev/sdq", PASSWORD)
        self.assertEqual(self.drive.sent, [])

    def test_bad_password_length(self):
        atasec.status("/dev/sdq")
        self.assertRaises(atasec.NotSent, atasec.unlock, "/dev/sdq", PASSWORD[:20])

    def test_adapter_without_passthrough(self):
        self.drive.deaf = True
        self.assertRaises(atasec.NotSent, atasec.status, "/dev/sdq")

    def test_drive_vanishes_after_command(self):
        atasec.status("/dev/sdq")
        real = self.drive.ioctl

        def once(fd, h):
            real(fd, h)
            self.drive.deaf = bool(self.drive.sent)
        self.drive.ioctl = once
        self.assertRaises(atasec.AttemptFailed, atasec.unlock, "/dev/sdq", PASSWORD)

    def test_helper_crash_hides_request(self):
        atasec.status("/dev/sdq")
        with mock.patch.object(atasec, "_perform", side_effect=ValueError(PASSWORD.hex())):
            with self.assertRaises(FatxError) as caught:
                atasec.unlock("/dev/sdq", PASSWORD)
        self.assertNotIn(PASSWORD.hex(), str(caught.exception))

    def test_prompt_dismissed_or_silent(self):
        def result(code):
            return lambda *a, **k: subprocess.CompletedProcess([], code, "", "")
        atasec.status("/dev/sdq")
        for code, error in ((126, atasec.NotSent), (1, atasec.AttemptFailed)):
            with mock.patch.object(atasec.subprocess, "run", result(code)):
                self.assertRaises(error, atasec.unlock, "/dev/sdq", PASSWORD)

    def test_only_three_commands(self):
        for command in range(256):
            if command != 0xEC:
                self.assertRaises(FatxError, atasec._ata, 0, command)
            if command not in (0xF2, 0xF6):
                self.assertRaises(FatxError, atasec._ata, 0, command, bytearray(512))
        self.assertEqual(self.drive.sent, [])


class Process(unittest.TestCase):
    def test_helper_starts(self):
        """The real command line, without pkexec, on a path that is no disk."""
        with mock.patch.object(atasec.os, "geteuid", return_value=0):
            command = atasec._command()
        request = {"action": "status", "path": "/dev/greenbox-no-such-disk", "number": "0:0"}
        done = subprocess.run(command, input=json.dumps(request) + "\n", capture_output=True,
                              text=True, cwd="/", timeout=60)
        self.assertEqual(json.loads(done.stdout)["error"], "error", done.stderr)

    def test_header_size(self):
        self.assertEqual(ctypes.sizeof(atasec._SgIo), 88 if ctypes.sizeof(ctypes.c_void_p) == 8 else 64)


if __name__ == "__main__":
    unittest.main()
