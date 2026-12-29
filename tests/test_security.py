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
import signal
import stat
import tempfile
import traceback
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
    """A pretend drive behind the ioctl. It keeps the password it is given, and can
    misbehave from the nth password command on (the first is 1)."""

    def __init__(self, enabled=True, locked=True, frozen=False, expired=False, supported=True):
        self.bits = supported | enabled << 1 | locked << 2 | frozen << 3 | expired << 4
        self.password = PASSWORD if enabled else None
        self.model, self.serial, self.sent = MODEL, SERIAL, []
        self.deaf = False       # answers nothing any more
        self.lies = False       # the adapter reports success whatever happens
        self.ignores = ()       # commands the adapter swallows without passing them on
        self.refuses = ()       # commands the drive answers with an error
        self.corrupts = {}      # nth command: function that changes the block on its way
        self.vanishes = 0       # gone after the nth command was carried out
        self.hangs = 0          # the nth command never ends; the drive carries it out
        self.freezes = 0        # frozen after the nth command
        self.resets = 0         # the link is reset just before the nth command

    def power_cycle(self):
        self.bits = self.bits & ~0b11100 | (4 if self.password else 0)
        self.deaf = False

    def opens_with(self, password):
        """What the owner cares about: is this the password after a power cycle?"""
        return self.password == password

    def command(self, code, block):
        """Carry out F1h, F2h or F6h as a real drive does; False means aborted."""
        enabled, locked, frozen = (self.bits >> n & 1 for n in (1, 2, 3))
        word, password = int.from_bytes(block[:2], "little"), block[2:34]
        if frozen or code in self.refuses:
            return False
        if code == 0xF1:
            if locked or word & 1:
                return False
            self.password = password
            self.bits = self.bits & ~(1 << 8) | 2 | word & 1 << 8
            return True
        if not enabled or word & 1 or password != self.password or (code == 0xF6 and locked):
            return False
        if code == 0xF2:
            self.bits &= ~4
        else:
            self.password = None
            self.bits &= ~(2 | 1 << 8)
        return True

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
            n = len(self.sent)
            block = self.corrupts.get(n, bytes)(block)
            if n == self.resets:
                self.power_cycle()
            if cdb[14] not in self.ignores and not self.command(cdb[14], block) and not self.lies:
                h.status = 2
            if n == self.freezes:
                self.bits |= 8
            if n in (self.vanishes, self.hangs):
                self.deaf = True
                if n == self.hangs:
                    raise OSError(110, "Connection timed out")


class Joined(unittest.TestCase):
    """The application and the helper together, joined without a process."""

    def setUp(self):
        self.drive = Drive()
        self.guard = mock.Mock(return_value=(mock.Mock(path="/dev/sdq"), "8:0"))
        self.runs, self.answers = [], []
        self.opened = []
        self.reread = mock.Mock()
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
                (devices, "_RECHECK_DIR", tmp.name + "/recheck"), (devices, "_UDEV_DIR", tmp.name + "/udev"),
                (atasec, "_reread", self.reread), (devices, "wait_examined", mock.Mock()),
                (atasec, "_volatile", lambda path: False),      # the tests save in /tmp
                (atasec.os, "open", fake_open), (atasec.subprocess, "run", self.run_helper)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_helper(self, command, input, **options):
        self.runs.append((command, input, options))
        out = io.StringIO()
        with mock.patch.object(sys, "stdin", io.StringIO(input)), mock.patch.object(sys, "stdout", out):
            code = atasec._helper()
        self.answers.append(out.getvalue())
        return subprocess.CompletedProcess(command, code, out.getvalue(), "")


class Security(Joined):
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

    def test_disk_unknown_until_examined_again(self):
        """What udev saw while the drive was locked must not pass for a blank disk."""
        os.mkdir(devices._UDEV_DIR)
        db = Path(devices._UDEV_DIR, "b8:0")
        db.write_text("I:1\n")
        os.utime(db, (1, 1))
        self.assertEqual(devices._udev("8:0"), {})
        pending = []
        ioctl = self.drive.ioctl
        self.drive.ioctl = lambda fd, h: (pending.append(devices._recheck_pending("8:0")), ioctl(fd, h))
        self.reread.side_effect = lambda fd, number: pending.append((number, devices._recheck_pending("8:0")))
        atasec.status("/dev/sdq")
        self.reread.assert_not_called()
        atasec.unlock("/dev/sdq", PASSWORD)
        # Looked at, looked at, unlocked, looked at, then the uevent.
        self.assertEqual(pending, [False, False, True, True, ("8:0", True)])
        devices.wait_examined.assert_called_once_with("8:0")
        self.assertIsNone(devices._udev("8:0"))
        self.assertEqual(devices._udev("8:1"), None)     # no data at all
        db.write_text("I:1\nE:ID_PART_TABLE_TYPE=gpt\n")
        os.utime(db)
        self.assertEqual(devices._udev("8:0"), {"ID_PART_TABLE_TYPE": "gpt"})
        # A second unlock has nothing to send, but still makes up for a lost event.
        self.reread.reset_mock()
        atasec.unlock("/dev/sdq", PASSWORD)
        self.reread.assert_called_once()
        self.assertEqual(len(self.drive.sent), 1)
        # A wrong password leaves the drive locked: nothing to examine.
        self.drive = Drive()
        self.reread.reset_mock()
        atasec.status("/dev/sdq")
        self.assertRaises(atasec.AttemptFailed, atasec.unlock, "/dev/sdq", bytes(32))
        self.reread.assert_not_called()

    def test_failed_removal_never_says_just_power_off(self):
        """The drive is open then, and a power cycle would shut its owner out."""
        def check(error, *words):
            atasec._seen["/dev/sdq"] = atasec.Security(True, True, False, False, False, MODEL, SERIAL)
            with self.assertRaises(error) as caught:
                atasec.disable("/dev/sdq", PASSWORD)
            self.assertIs(type(caught.exception), error)
            for word in words or ("power ON", "First copy off", "sleep"):
                self.assertIn(word, str(caught.exception))
        self.drive = Drive(locked=False)
        self.drive.password = bytes(32)
        check(atasec.AttemptFailed)     # refused
        check(atasec.NotSent)           # and remembered
        self.assertEqual(len(self.drive.sent), 1)
        self.drive = Drive(locked=False, expired=True)
        check(atasec.NotSent)
        for old in Path(atasec._RUN_DIR).glob("*"):
            old.unlink()
        self.drive = Drive(locked=False)
        self.drive.vanishes = 1
        check(atasec.AttemptFailed)
        silent = lambda *a, **k: subprocess.CompletedProcess([], -9, "", "")    # noqa: E731
        with mock.patch.object(atasec.subprocess, "run", silent):
            check(atasec.LockFailed)

    def test_reset_during_removal(self):
        self.drive = Drive(locked=False)
        atasec.status("/dev/sdq")
        self.drive.resets = 1
        with self.assertRaises(atasec.AttemptFailed) as caught:
            atasec.disable("/dev/sdq", PASSWORD)
        self.assertIn("Unlock it again", str(caught.exception))
        self.assertFalse(atasec.unlock("/dev/sdq", PASSWORD).locked)
        self.assertFalse(atasec.disable("/dev/sdq", PASSWORD).enabled)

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

    def test_only_four_commands(self):
        for command in range(256):
            if command != 0xEC:
                self.assertRaises(FatxError, atasec._ata, 0, command)
            if command not in (0xF1, 0xF2, 0xF6):
                self.assertRaises(FatxError, atasec._ata, 0, command, bytearray(512))
        for at in (0, 1, 34, 35, 511):      # master password, Maximum level, revision code
            block = bytearray(512)
            block[at] = 1
            self.assertRaises(FatxError, atasec._ata, 0, 0xF1, block)
        self.assertEqual(self.drive.sent, [])


class Lock(Joined):
    """Locking, from a drive without a password."""
    SET = bytes(2) + PASSWORD + bytes(478)      # word 0 clear: user password, level High

    def setUp(self):
        super().setUp()
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = Path(self.dir.name) / "recovery.json"
        self.fresh()

    def fresh(self, **more):
        self.drive = Drive(enabled=False, locked=False)
        for name, value in more.items():
            self.assertTrue(hasattr(self.drive, name), name)
            setattr(self.drive, name, value)
        self.file.unlink(missing_ok=True)
        for old in Path(atasec._RUN_DIR).glob("*"):
            old.unlink()

    def lock(self, **more):
        atasec.status("/dev/sdq")
        return atasec.lock("/dev/sdq", PASSWORD, self.file, **more)

    def codes(self):
        for _, block in self.drive.sent:
            self.assertEqual(block, self.SET)
        return [code for code, _ in self.drive.sent]

    def assertSecret(self, exc=None):
        """The password is only on the helper's stdin and in the recovery file."""
        seen = [repr(dict(os.environ)), repr(atasec._seen), *self.answers]
        seen += [repr((command, options)) for command, _, options in self.runs]
        while exc is not None:
            seen += ["".join(traceback.format_exception(exc)), repr(exc.args), repr(vars(exc))]
            exc = exc.__cause__ or exc.__context__
        for text in seen:
            for form in (PASSWORD.hex(), PASSWORD.hex().upper(), repr(PASSWORD)[2:-1],
                         str(list(PASSWORD))[1:-1], KEY.hex()):
                self.assertNotIn(form, text)

    def failure(self, codes, *words, error=atasec.LockFailed, kept=True):
        """Locking fails after exactly these commands, says so, and keeps the file."""
        with self.assertRaises(error) as caught, self.assertNoLogs():
            self.lock()
        self.assertIs(type(caught.exception), error)
        text = str(caught.exception)
        self.assertEqual(self.codes(), codes, text)
        for word in words:
            self.assertIn(word, text)
        if kept:
            self.assertNotIn("off and on", text)
        self.assertEqual(self.file.exists(), kept)
        if kept:
            self.assertIn(str(self.file), text)
            self.assertEqual(atasec.load_recovery(self.file, self.state()), PASSWORD)
            self.assertEqual(atasec._seen, {})      # what was known before no longer counts
            if not self.drive.deaf:
                atasec.status("/dev/sdq")
        self.assertSecret(caught.exception)
        return text

    def state(self, **more):
        return atasec.Security(**{**dict(supported=True, enabled=False, locked=False, frozen=False,
                                         expired=False, model=MODEL, serial=SERIAL), **more})

    # ---- when all is well

    def test_lock(self):
        order = []
        ioctl = self.drive.ioctl

        def watched(fd, h):
            before = len(self.drive.sent)
            ioctl(fd, h)
            order.append("sent" if len(self.drive.sent) > before else "looked")
            self.assertTrue(self.file.exists())
        self.drive.ioctl = watched
        atasec._seen["/dev/sdq"] = self.state()
        with self.assertNoLogs():
            after = atasec.lock("/dev/sdq", PASSWORD, self.file)
        self.assertEqual(after, self.state(enabled=True))
        self.assertEqual(self.codes(), [0xF1, 0xF6, 0xF1])
        self.assertEqual(order, ["looked"] + ["sent", "looked"] * 3)
        self.assertEqual(len(self.runs), 1)
        self.assertTrue(self.opened[-1] & os.O_EXCL)
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o600)
        self.assertSecret()
        # The next power-on locks it, and the recovery file opens it.
        self.drive.power_cycle()
        state = atasec.status("/dev/sdq")
        self.assertTrue(state.locked)
        saved = atasec.load_recovery(self.file, state)
        self.assertFalse(atasec.unlock("/dev/sdq", saved).locked)
        self.assertFalse(atasec.disable("/dev/sdq", saved).enabled)
        self.assertIsNone(self.drive.password)

    def test_lock_as_user_goes_through_pkexec(self):
        with mock.patch.object(atasec.os, "geteuid", return_value=1000), \
                mock.patch.object(atasec, "_marker", return_value=Path(self.dir.name, "marker")):
            self.lock()
        self.assertEqual(self.runs[-1][0][0], "pkexec")
        self.assertIn(PASSWORD.hex(), self.runs[-1][1])
        self.assertSecret()

    def test_not_interrupted(self):
        during = []
        ioctl = self.drive.ioctl
        self.drive.ioctl = lambda fd, h: (during.append(signal.getsignal(signal.SIGINT)), ioctl(fd, h))
        before = signal.getsignal(signal.SIGINT)
        self.lock()
        self.assertEqual(set(during[1:]), {signal.SIG_IGN})     # the first is status()
        self.assertEqual(signal.getsignal(signal.SIGINT), before)

    # ---- drives and adapters that misbehave

    def test_drive_refuses_set(self):
        for more in ({}, {"lies": True}):
            self.fresh(refuses=(0xF1,), **more)
            self.failure([0xF1], "did not take the password", "not locked", "SATA or IDE")
            self.assertIsNone(self.drive.password)

    def test_adapter_lies_about_success(self):
        self.fresh(lies=True, ignores=(0xF1,))
        self.failure([0xF1], "did not take the password", "not locked")
        self.fresh(lies=True, ignores=(0xF6,))
        self.failure([0xF1, 0xF6], "would not accept back", "power ON")
        self.assertTrue(self.drive.opens_with(PASSWORD))
        # After a better adapter is found the password can be removed, with no
        # power cycle asked for in between.
        self.drive.ignores = ()
        self.assertFalse(atasec.disable("/dev/sdq", PASSWORD).enabled)

    def test_block_corrupted_in_set(self):
        self.fresh(corrupts={1: lambda b: b[:9] + b"\xee" + b[10:]})
        self.failure([0xF1, 0xF6], "has a password that it would not accept back", "power ON",
                     "First copy off anything")
        self.assertFalse(self.drive.opens_with(PASSWORD))
        self.assertEqual(self.drive.bits & 6, 2)        # still readable
        # A further try must not advise the power cycle that would shut the drive.
        with self.assertRaises(atasec.LockFailed) as caught:
            atasec.disable("/dev/sdq", PASSWORD)
        self.assertIn("power ON", str(caught.exception))
        self.assertNotIn("off and on", str(caught.exception))
        self.assertSecret(caught.exception)

    def test_block_corrupted_in_test(self):
        self.fresh(corrupts={2: lambda b: b[::-1]})
        self.failure([0xF1, 0xF6], "would not accept back", "power ON")
        self.assertTrue(self.drive.opens_with(PASSWORD))
        self.assertFalse(atasec.disable("/dev/sdq", PASSWORD).enabled)

    def test_corrupted_control_word(self):
        self.fresh(corrupts={1: lambda b: b"\x00\x01" + b[2:]})
        self.failure([0xF1], "Maximum", "power ON")
        self.fresh(corrupts={1: lambda b: b"\x01\x00" + b[2:]})       # as the master password
        self.failure([0xF1], "did not take the password")

    def test_corruption_nobody_can_see(self):
        """Known limits, written down here: the drive reports success, but only the
        same adapter opens it, or nothing does."""
        swap = lambda b: b[:2] + b[2:34][::-1] + b[34:]     # noqa: E731
        for corrupts in ({1: swap, 2: swap, 3: swap}, {3: swap}):
            self.fresh(corrupts=corrupts)
            self.assertTrue(self.lock().enabled)
            self.assertFalse(self.drive.opens_with(PASSWORD))
            self.assertTrue(self.file.exists())
            # Removing the password at once still does not advise a power cycle.
            with self.assertRaises(atasec.LockFailed) as caught:
                atasec.disable("/dev/sdq", PASSWORD)
            self.assertIn("power ON", str(caught.exception))

    def test_vanishes_after_each_command(self):
        for how in ("vanishes", "hangs"):
            for n, words, has in ((1, "never tested", True), (2, "may still have the password", False),
                                  (3, "probably has the password now", True)):
                with self.subTest(how, n=n):
                    self.fresh(**{how: n})
                    self.failure([0xF1, 0xF6, 0xF1][:n], "stopped answering", words, "power ON")
                    self.assertEqual(self.drive.opens_with(PASSWORD), has)
                    self.drive.power_cycle()        # the worst case: it went away because power did
                    state = atasec.status("/dev/sdq")
                    self.assertEqual(state.locked, has)
                    if has:     # and no power_cycled is needed: a locked drive proves it
                        saved = atasec.load_recovery(self.file, state)
                        self.assertFalse(atasec.unlock("/dev/sdq", saved).locked)

    def test_freezes(self):
        self.fresh(freezes=1)
        self.failure([0xF1], "froze", "power ON", "First copy off anything")
        atasec.status("/dev/sdq")
        with self.assertRaises(atasec.NotSent) as caught:
            atasec.disable("/dev/sdq", PASSWORD)
        self.assertIn("first copy off", str(caught.exception))
        self.fresh(freezes=2)
        self.failure([0xF1, 0xF6], "froze", "no password")
        self.fresh(freezes=3)
        self.assertTrue(self.lock().enabled)

    def test_reset_during_the_test(self):
        """The drive locks itself; that says nothing about the password."""
        self.fresh(resets=2)
        text = self.failure([0xF1, 0xF6], "reset and locked itself", "Unlock it with the recovery file")
        self.assertNotIn("accept", text)
        saved = atasec.load_recovery(self.file, atasec.status("/dev/sdq"))
        self.assertFalse(atasec.unlock("/dev/sdq", saved).locked)

    def test_success_is_not_oversold(self):
        for word in ("could not be checked", "copy off", "off and on", "recovery file"):
            self.assertIn(word, atasec.LOCKED_NOTE)
        self.assertLess(atasec.LOCKED_NOTE.index("copy off"), atasec.LOCKED_NOTE.index("off and on"))

    def test_second_set_refused(self):
        ioctl = self.drive.ioctl

        def later(fd, h):
            self.drive.refuses = (0xF1,) if len(self.drive.sent) == 2 else ()
            ioctl(fd, h)
        self.drive.ioctl = later
        self.failure([0xF1, 0xF6, 0xF1], "passed the test", "not locked")

    def test_other_drive_answers(self):
        ioctl = self.drive.ioctl

        def swapped(fd, h):
            if self.drive.sent:
                self.drive.serial = "OTHER"
            ioctl(fd, h)
            self.drive.serial = SERIAL
        self.drive.ioctl = swapped
        self.failure([0xF1], "never tested", "power ON")

    # ---- the helper itself

    def test_helper_dies(self):
        atasec.status("/dev/sdq")
        def answer(code, out=""):
            return lambda *a, **k: subprocess.CompletedProcess([], code, out, "")
        def fail(exc):
            return mock.Mock(side_effect=exc)
        for run, error, kept in (
                (answer(126), atasec.NotSent, False), (answer(127), atasec.NotSent, False),
                (answer(-9), atasec.LockFailed, True), (answer(0, "{"), atasec.LockFailed, True),
                (answer(0, '{"error": "error", "message": "x"}'), atasec.LockFailed, True),
                (fail(FileNotFoundError(2, "no", "pkexec")), atasec.NotSent, False),
                (fail(PermissionError(1, "kill refused")), atasec.LockFailed, True)):
            self.fresh()
            atasec._seen["/dev/sdq"] = self.state()
            with mock.patch.object(atasec.subprocess, "run", run), self.assertRaises(error) as caught:
                atasec.lock("/dev/sdq", PASSWORD, self.file)
            self.assertEqual(self.file.exists(), kept)
            self.assertEqual("power ON" in str(caught.exception), kept)
            self.assertSecret(caught.exception)

    def test_helper_error_between_commands(self):
        """An unexpected error after a command must count as sent."""
        real = atasec._identify

        def broken(fd):
            if self.drive.sent:
                raise ValueError(PASSWORD.hex())
            return real(fd)
        with mock.patch.object(atasec, "_identify", broken):
            with self.assertRaises(atasec.LockFailed) as caught:
                self.lock()
        self.assertIn("ValueError", str(caught.exception))
        self.assertIn("power ON", str(caught.exception))
        self.assertTrue(self.file.exists())

    # ---- refusals: nothing sent, no file left

    def test_lock_refused(self):
        for more in (dict(supported=False), dict(enabled=True), dict(enabled=True, locked=True),
                     dict(frozen=True), dict(expired=True)):
            with self.subTest(more):
                bad = Drive(**{**dict(enabled=False, locked=False), **more})
                self.fresh()
                atasec.status("/dev/sdq")
                self.drive = bad
                self.assertRaises(atasec.NotSent, atasec.lock, "/dev/sdq", PASSWORD, self.file)
                self.assertFalse(self.file.exists())        # found by the helper
                runs = len(self.runs) + 1
                self.assertRaises(atasec.NotSent, self.lock)
                self.assertEqual(len(self.runs), runs)      # found before the password prompt
                self.assertFalse(self.file.exists())
                self.assertEqual(bad.sent, [])

    def test_lock_guard_on_both_sides(self):
        atasec.status("/dev/sdq")
        good = self.guard.return_value
        foreign = devices.ForeignDisk("/dev/sdq", ["sdq1 1G ntfs"])
        for effects, error in (([ReadOnly("busy")], ReadOnly), ([foreign], devices.ForeignDisk),
                               ([good, ReadOnly("busy")], atasec.NotSent),
                               ([good, foreign], atasec.NotSent)):
            self.guard.side_effect = effects
            self.assertRaises(error, atasec.lock, "/dev/sdq", PASSWORD, self.file)
            self.assertFalse(self.file.exists())
        self.assertEqual(self.drive.sent, [])

    def test_only_unlocking_accepts_unknown_contents(self):
        atasec.status("/dev/sdq")
        self.guard.reset_mock()
        atasec.lock("/dev/sdq", PASSWORD, self.file)
        self.assertEqual(self.guard.call_args_list, [mock.call("/dev/sdq")] * 2)
        self.guard.reset_mock()
        atasec.disable("/dev/sdq", PASSWORD)
        self.assertEqual(self.guard.call_args_list, [mock.call("/dev/sdq", allow_unknown=True)] * 2)

    def test_lock_needs_status(self):
        self.assertRaises(atasec.NotSent, atasec.lock, "/dev/sdq", PASSWORD, self.file)
        atasec.status("/dev/sdq")
        self.assertRaises(atasec.NotSent, atasec.lock, "/dev/sdq", PASSWORD[:20], self.file)
        self.assertEqual((self.drive.sent, self.file.exists()), ([], False))

    # ---- the recovery file

    def test_recovery_file_first(self):
        atasec.status("/dev/sdq")
        runs = len(self.runs)
        self.file.write_text("precious")
        link = self.file.with_name("link")
        link.symlink_to(self.file.with_name("nowhere"))
        for path in (self.file, link, self.file.parent / "none" / "f"):
            self.assertRaises(atasec.NotSent, atasec.lock, "/dev/sdq", PASSWORD, path)
        self.assertEqual(self.file.read_text(), "precious")
        self.file.unlink()
        with mock.patch.object(atasec.os, "fsync", side_effect=OSError(28, "disk full")):
            self.assertRaises(atasec.NotSent, atasec.lock, "/dev/sdq", PASSWORD, self.file)
        self.assertFalse(self.file.exists())
        with mock.patch.object(atasec, "load_recovery", return_value=bytes(32)):
            self.assertRaises(atasec.NotSent, atasec.lock, "/dev/sdq", PASSWORD, self.file)
        self.assertFalse(self.file.exists())
        self.assertEqual((len(self.runs), self.drive.sent), (runs, []))

    def test_recovery_file_not_in_memory(self):
        atasec.status("/dev/sdq")
        with mock.patch.object(atasec, "_volatile", return_value=True), \
                self.assertRaises(atasec.NotSent) as caught:
            atasec.lock("/dev/sdq", PASSWORD, self.file)
        self.assertIn("restarts", str(caught.exception))
        self.assertEqual((self.drive.sent, self.file.exists()), ([], False))

    def test_recovery_file_contents(self):
        atasec.save_recovery(self.file, self.state(), PASSWORD)
        data = json.loads(self.file.read_text())
        self.assertEqual((data["model"], data["serial"], data["password"]), (MODEL, SERIAL, PASSWORD.hex()))
        self.assertIn("unlock the disk", data["use"])
        self.assertEqual(atasec.load_recovery(self.file, self.state()), PASSWORD)
        for other in (self.state(model="X"), self.state(serial=SERIAL.strip()), self.state(model="", serial="")):
            self.assertRaises(atasec.NotSent, atasec.load_recovery, self.file, other)

    def test_malformed_recovery_file(self):
        atasec.save_recovery(self.file, self.state(), PASSWORD)
        good = json.loads(self.file.read_text())
        bad = [json.dumps({**good, **change}) for change in (
            {"format": "x"}, {"version": 2}, {"password": PASSWORD.hex()[:-2]}, {"password": None},
            {"password": PASSWORD.hex() + "\n"}, {"model": ["x"]}, {"serial": None})]
        for text in ["", "[]", "null", "\xff", "[" * 60000, self.file.read_text()[:-4],
                     self.file.read_text() + " " * 70000, *bad]:
            with self.subTest(text[:40]):
                self.file.write_text(text, "latin-1")
                with self.assertRaises(atasec.NotSent) as caught:
                    atasec.load_recovery(self.file, self.state())
                self.assertSecret(caught.exception)
        self.assertRaises(atasec.NotSent, atasec.load_recovery, self.dir.name, self.state())


class Volatile(unittest.TestCase):
    def test_mounts(self):
        table = "".join(f"1 1 0:1 / {point} rw shared:1 - {kind} src rw\n" for point, kind in (
            ("/", "ext4"), ("/zz/ram", "tmpfs"), ("/zz/ram/disk", "ext4"), ("/zz/my\\040ram", "ramfs"),
            ("/zz/twice", "tmpfs"), ("/zz/twice", "btrfs"), ("/zz/live", "overlay")))
        for path, gone in (("/zz/f", False), ("/zz/ram/f", True), ("/zz/ram/disk/f", False),
                           ("/zz/ramp/f", False), ("/zz/my ram/f", True), ("/zz/twice/f", False),
                           ("/zz/live/f", True), ("/tmp/x/f", True)):
            with self.subTest(path), mock.patch("builtins.open", mock.mock_open(read_data=table)):
                self.assertEqual(atasec._volatile(path), gone)


class LockedDrive(unittest.TestCase):
    """The real guard, on a drive udev could not look into."""

    def check(self, udev, allow_unknown, **root):
        node = {"path": "/dev/sdq", "type": "disk", "size": 10 ** 10, "maj:min": "8:0",
                "pttype": None, "fstype": None, "mountpoints": [None], **root}
        with mock.patch.object(devices, "_run_lsblk", return_value={"blockdevices": [node]}), \
                mock.patch.object(devices, "_kernel_sources", set), \
                mock.patch.object(devices, "_udev", return_value=udev):
            return devices.check_writable("/dev/sdq", allow_unknown=allow_unknown)

    def test_unknown_contents(self):
        self.assertRaises(devices.ForeignDisk, self.check, None, False)
        self.assertTrue(self.check(None, True)[0].unknown)
        self.assertFalse(self.check({}, True)[0].unknown)
        # udev examined it, but while it was locked.
        locked = {"ID_ATA_FEATURE_SET_SECURITY_LOCKED": "1"}
        self.assertRaises(devices.ForeignDisk, self.check, locked, False)
        self.assertTrue(self.check(locked, True)[0].unknown)
        self.assertRaises(devices.ForeignDisk, self.check, locked, True, fstype="ntfs")

    def test_known_contents_still_refused(self):
        part = {"path": "/dev/sdq1", "type": "part", "size": 10 ** 9, "mountpoints": [None]}
        spoof = "contents unknown (udev has no data about this disk"
        for udev in (None, {}):
            for root in ({"fstype": "ntfs", "label": spoof}, {"pttype": "gpt"}, {"children": [part]}):
                self.assertRaises(devices.ForeignDisk, self.check, udev, True, **root)
            for root in ({"mountpoints": ["/"]}, {"children": [{**part, "type": "crypt"}]}):
                self.assertRaises(ReadOnly, self.check, udev, True, **root)
        self.assertRaises(devices.ForeignDisk, self.check, {"ID_FS_TYPE": "ntfs"}, True)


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
