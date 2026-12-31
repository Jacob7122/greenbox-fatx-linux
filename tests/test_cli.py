"""The command line against real image files in a temp dir."""
import contextlib
import dataclasses
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from greenbox import cli, devices  # noqa: E402
from greenbox.blockio import BlockIO  # noqa: E402


class Typed(io.StringIO):
    tty = False

    def isatty(self):
        return self.tty


class Cli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.img = str(self.dir / "disk.img")
        self.ok("create-image", self.img, "9G")

    def run_cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "stdin", Typed(stdin)):
            code = cli.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args, **kw):
        code, out, err = self.run_cli(*args, **kw)
        self.assertEqual(code, 0, err)
        return out

    def fails(self, *args, **kw):
        code, _, err = self.run_cli(*args, **kw)
        self.assertEqual(code, 1, err)
        self.assertIn("greenbox:", err)
        return err

    def test_round_trip(self):
        tree = self.dir / "game"
        (tree / "sub").mkdir(parents=True)
        data = os.urandom(100_001)
        (tree / "default.xbe").write_bytes(data)
        (tree / "sub" / "empty").write_bytes(b"")
        self.ok("mkdir", "-p", self.img, "E:/Apps/Deep")
        self.ok("put", self.img, tree, "E:/Apps")
        self.assertIn("default.xbe", self.ok("ls", self.img, "e:/apps/GAME"))
        self.assertIn("100001", self.ok("ls", "-l", self.img, "E:/Apps/game"))
        self.assertIn("/Apps/game/sub:", self.ok("ls", "-R", self.img, "E:/"))
        self.ok("mv", self.img, "E:/Apps/game", "E:/Apps/Deep")
        out = self.dir / "out"
        out.mkdir()
        self.ok("get", self.img, "E:/Apps/Deep/game", out)
        self.assertEqual((out / "game" / "default.xbe").read_bytes(), data)
        self.assertEqual((out / "game" / "sub" / "empty").read_bytes(), b"")
        self.assertIn("exists", self.fails("get", self.img, "E:/Apps/Deep/game", out))
        self.assertIn("E: OK", self.ok("check", self.img))

    def test_put_does_not_overwrite_silently(self):
        f = self.dir / "a.txt"
        f.write_bytes(b"one")
        self.ok("put", self.img, f, "C:/")
        f.write_bytes(b"two!")
        self.fails("put", self.img, f, "C:/")
        self.ok("put", "--overwrite", self.img, f, "C:/")
        self.ok("get", self.img, "C:/a.txt", self.dir / "b.txt")
        self.assertEqual((self.dir / "b.txt").read_bytes(), b"two!")

    def test_put_reports_skipped_links(self):
        tree = self.dir / "t"
        tree.mkdir()
        (tree / "link").symlink_to("/etc/hostname")
        code, _, err = self.run_cli("put", self.img, tree, "E:/")
        self.assertEqual(code, 0, err)
        self.assertIn("link", err)
        self.assertEqual(self.ok("ls", self.img, "E:/t"), "")

    def test_rm_asks(self):
        self.ok("mkdir", self.img, "E:/Gone")
        self.fails("rm", self.img, "E:/Gone", "--yes")
        self.fails("rm", "-r", self.img, "E:/Gone")
        self.fails("rm", "-r", self.img, "E:/Gone", stdin="no\n")
        self.fails("rm", "-r", "--yes", self.img, "E:/")
        self.assertIn("Gone", self.ok("ls", self.img, "E:/"))
        self.ok("rm", "-r", self.img, "E:/Gone", stdin="Gone\n")
        self.assertEqual(self.ok("ls", self.img, "E:/"), "")

    def test_format_asks(self):
        self.ok("mkdir", self.img, "E:/Keep")
        self.ok("mkdir", self.img, "C:/Keep")
        self.fails("format", self.img)
        self.fails("format", self.img, "E", stdin="E\n")
        self.assertIn("Keep", self.ok("ls", self.img, "E:/"))
        self.ok("format", self.img, "E", stdin="E:\n")
        self.assertEqual(self.ok("ls", self.img, "E:/"), "")
        self.assertIn("Keep", self.ok("ls", self.img, "C:/"))
        self.ok("format", "--yes", self.img)
        self.assertEqual(self.ok("ls", self.img, "C:/"), "")

    def test_bad_input(self):
        self.fails("ls", self.img, "UDATA")
        self.fails("ls", self.img, "Q:/")
        self.fails("ls", self.img, "E:/missing")
        self.fails("ls", self.img, "E:/../x")
        self.fails("ls", self.dir / "none.img")
        self.fails("ls", self.dir)
        self.fails("mkdir", self.img, "E:/a?b")
        self.fails("mv", self.img, "E:/a", "C:/a")
        self.fails("create-image", self.img, "9G")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["create-image", "x", "huge"])

    def test_reading_leaves_the_image_alone(self):
        before = os.stat(self.img).st_mtime_ns
        os.chmod(self.img, 0o400)
        self.ok("info", self.img)
        self.ok("ls", self.img)
        self.ok("check", self.img, "E:")
        self.assertEqual(os.stat(self.img).st_mtime_ns, before)

    def test_devices(self):
        d = devices.Device("/dev/sdq", "Bad\x1b[2J", 8 * 10 ** 9, True, "usb", True, False)
        with mock.patch.object(devices, "list_devices", return_value=[d]):
            out = self.ok("devices")
        self.assertIn("in use", out)
        self.assertNotIn("\x1b", out)

    def test_block_devices_go_through_udisks(self):
        with mock.patch.object(cli.os, "stat", return_value=mock.Mock(st_mode=0o60660)), \
                mock.patch.object(devices, "open_device", side_effect=cli.FatxError("no")) as opener:
            self.fails("ls", "/dev/sdq")
            opener.assert_called_with("/dev/sdq", False, allow_foreign=False)
            self.fails("format", "--yes", "/dev/sdq")
            opener.assert_called_with("/dev/sdq", True, allow_foreign=False)

    @contextlib.contextmanager
    def pc_disk(self, tty=True, **changes):
        """/dev/sdq is a pretend NTFS disk, really the image; yields open_device."""
        d = devices.Device("/dev/sdq", "Old PC", 9 << 30, False, "sata", False, False,
                           ["sdq gpt partition table", "sdq2 238.5G ntfs"])
        d = dataclasses.replace(d, **changes)
        real = os.stat

        def fake_stat(path, *a, **k):
            return mock.Mock(st_mode=0o60660) if path == "/dev/sdq" else real(path, *a, **k)

        def opener(path, writable, *, allow_foreign=False):
            if writable and (d.in_use or d.is_system):
                raise devices.ReadOnly("busy")
            if writable and d.foreign and not allow_foreign:
                raise devices.ForeignDisk(path, d.foreign)
            return BlockIO(self.img, writable=writable)
        with mock.patch.object(cli.os, "stat", fake_stat), \
                mock.patch.object(devices, "list_devices", return_value=[d]) as listing, \
                mock.patch.object(Typed, "tty", tty), \
                mock.patch.object(devices, "open_device", side_effect=opener) as op:
            op.listing, op.device = listing, d
            yield op

    def test_devices_shows_pc_data(self):
        with self.pc_disk():
            out = self.ok("devices")
        self.assertIn("contains PC data: sdq gpt partition table; sdq2 238.5G ntfs", out)
        self.assertNotIn("free", out)

    def test_pc_disk_refused_by_every_write(self):
        f = self.dir / "f"
        f.touch()
        self.ok("mkdir", self.img, "E:/Keep")
        with self.pc_disk() as op:
            for args in (["put", "/dev/sdq", f, "E:/"], ["rm", "-r", "--yes", "/dev/sdq", "E:/Keep"],
                         ["mkdir", "/dev/sdq", "E:/x"], ["mv", "/dev/sdq", "E:/Keep", "E:/y"],
                         ["mount", "--write", "/dev/sdq", self.dir], ["format", "--yes", "/dev/sdq"],
                         ["format", "--yes", "/dev/sdq", "E"]):
                with self.subTest(args[0]):
                    op.reset_mock()
                    self.assertIn("PC data", self.fails(*args, stdin="/dev/sdq\n"))
                    op.assert_called_once_with("/dev/sdq", True, allow_foreign=False)
            self.fails("format", "--yes", "--erase-foreign", "/dev/sdq", "E", stdin="/dev/sdq\n")
        self.assertIn("Keep", self.ok("ls", self.img, "E:/"))

    def test_erase_foreign_needs_the_typed_path(self):
        self.ok("mkdir", self.img, "E:/Keep")
        erase = ("format", "--yes", "--erase-foreign", "/dev/sdq")
        with self.pc_disk() as op:
            for typed in ("", "yes\n", "sdq\n"):
                self.fails(*erase, stdin=typed)
            op.assert_not_called()
        with self.pc_disk(tty=False) as op:
            self.assertIn("terminal", self.fails(*erase, stdin="/dev/sdq\n"))
            op.assert_not_called()
        with self.pc_disk(in_use=True) as op:
            self.fails(*erase, stdin="/dev/sdq\n")
            op.assert_called_once_with("/dev/sdq", True, allow_foreign=False)
        with self.pc_disk() as op:  # another disk took the name meanwhile
            op.listing.side_effect = [[op.device], [dataclasses.replace(op.device, model="Other")]]
            self.assertIn("changed", self.fails(*erase, stdin="/dev/sdq\n"))
        self.assertIn("Keep", self.ok("ls", self.img, "E:/"))
        with open(self.img, "r+b") as f:  # old btrfs and backup GPT signatures
            f.seek(0x10040)
            f.write(b"_BHRfS_M")
            f.seek(-512, 2)
            f.write(b"EFI PART")
        with self.pc_disk() as op:
            self.ok(*erase, stdin="/dev/sdq\n")
            op.assert_called_once_with("/dev/sdq", True, allow_foreign=True)
        self.assertEqual(self.ok("ls", self.img, "E:/"), "")
        self.ok("check", self.img)
        with open(self.img, "rb") as f:
            f.seek(0x10040)
            self.assertEqual(f.read(8), bytes(8))
            f.seek(-512, 2)
            self.assertEqual(f.read(8), bytes(8))

    def test_backup_and_restore(self):
        f = self.dir / "a"
        f.write_bytes(b"kept")
        self.ok("put", self.img, f, "C:/")
        out = self.dir / "c.bak"
        self.assertIn(str(out), self.ok("backup", self.img, out, "--partition", "C"))
        self.fails("backup", self.img, out, "--partition", "C")
        self.ok("rm", "--yes", self.img, "C:/a")
        self.fails("restore", self.img, out, "--partition", "C", stdin="no\n")
        self.assertEqual(self.ok("ls", self.img, "C:/"), "")
        self.fails("restore", "--yes", self.img, out, "--partition", "E")
        self.fails("restore", "--yes", self.img, out)
        self.ok("restore", self.img, out, "--partition", "C", stdin="C:\n")
        self.assertIn("a", self.ok("ls", self.img, "C:/"))
        self.ok("check", self.img)

    def test_undelete(self):
        f = self.dir / "save"
        f.write_bytes(b"progress")
        self.ok("put", self.img, f, "E:/")
        self.assertEqual(self.ok("undelete", self.img, "E"), "")
        self.ok("rm", "--yes", self.img, "E:/save")
        self.assertRegex(self.ok("undelete", self.img, "E:"), r"1 good +8 .* /save")
        self.fails("undelete", self.img, "E", "--item", "1")
        self.fails("undelete", self.img, "E", "--item", "2", self.dir / "x")
        self.ok("undelete", self.img, "E", "--item", "1", self.dir / "x")
        self.assertEqual((self.dir / "x").read_bytes(), b"progress")

    def test_table(self):
        self.assertIn("E ", self.ok("table", "show", self.img))
        self.ok("table", "save", self.img, self.dir / "t")
        self.assertIn("--backup", self.fails("table", "remove", "--yes", self.img))
        old = ("--backup", self.dir / "old")
        self.fails("table", "remove", self.img, *old)
        self.fails("table", "write", "--yes", self.img, "--f-size", "64M", *old)
        self.ok("table", "write", "--yes", self.img, *old)
        self.ok("table", "restore", self.img, self.dir / "t", "--backup", self.dir / "o2",
                stdin="disk.img\n")
        self.ok("check", self.img)

    def test_sectors(self):
        self.assertIn("****PARTINFO****", self.ok("sectors", self.img))
        self.assertIn("sector 3", self.ok("sectors", self.img, "--find", "BRFR"))
        self.assertIn("42 52 46 52", self.ok("sectors", self.img, "0x3", "2"))
        self.ok("sectors", self.img, "--find-hex", "42 52 46 52")
        self.fails("sectors", self.img, "--find-hex", "xyz")
        self.fails("sectors", self.img, "0xffffffffff")

    def test_repair(self):
        f = self.dir / "f"
        f.write_bytes(b"x" * 40_000)
        self.ok("put", self.img, f, "E:/")
        self.assertIn("nothing to repair", self.ok("repair", self.img, "E"))
        with cli.open_disk(self.img, writable=True) as disk:
            vol = disk.volume("E")
            d, slot, _ = vol._find("/f")
            vol._update(d, slot, size=5)
        undo = self.dir / "u"
        code, out, _ = self.run_cli("repair", self.img, "E")
        self.assertEqual((code, out.split()[0]), (1, "size"))
        self.fails("repair", self.img, "E", "--undo-file", undo)
        self.assertFalse(undo.exists())
        self.ok("repair", self.img, "E", "--undo-file", undo, stdin="E:\n")
        self.ok("check", self.img, "E")
        self.fails("repair", self.img, "--undo", undo)
        self.ok("repair", self.img, "--undo", undo, "--yes")
        self.assertEqual(self.run_cli("check", self.img, "E")[0], 1)

    def test_memory_unit(self):
        mu = self.dir / "mu"
        self.ok("memory-unit", mu, "8M", "--cluster-size", "4K")
        self.assertIn("4K clusters", self.ok("info", mu))
        self.fails("memory-unit", mu)
        self.ok("memory-unit", mu, "--cluster-size", "8K", stdin="mu\n")
        self.assertIn("8K clusters", self.ok("info", mu))
        self.fails("memory-unit", mu, "8M")

    def test_memory_unit_on_a_pc_stick(self):
        self.img = str(self.dir / "stick")
        with open(self.img, "xb") as f:
            f.truncate(5 << 30)
            for at, data in ((3, b"MSDOS5.0"), (510, b"\x55\xaa"), (0x10040, b"_BHRfS_M"), ((5 << 30) - 512, b"EFI PART")):
                f.seek(at)
                f.write(data)
        make = ("memory-unit", "--yes", "--erase-foreign", "/dev/sdq")
        with self.pc_disk(size=5 << 30) as op:
            self.fails(*make, stdin="yes\n")
            op.assert_not_called()
            self.ok(*make, stdin="/dev/sdq\n")
            op.assert_called_once_with("/dev/sdq", True, allow_foreign=True)
        self.assertIn("16K clusters", self.ok("info", self.img))
        self.ok("check", self.img)
        with open(self.img, "rb") as f:
            for at in (0x10040, (5 << 30) - 512):
                f.seek(at)
                self.assertEqual(f.read(8), bytes(8))
        self.fails("memory-unit", self.dir / "new", "8M", "--erase-foreign")

    def test_format_presets(self):
        tree = self.dir / "dash"
        tree.mkdir()
        (tree / "xboxdash.xbe").write_bytes(b"xbe")
        self.ok("mkdir", self.img, "E:/Keep")
        for bad in (["--preload", "nonsense"], ["--preload", "Q=" + str(tree)], ["E", "--preset", "stock"],
                    ["--preset", "table-split", "--no-table"], ["--preload", f"C={self.dir}/none"],
                    ["E", "--preload", f"C={tree}"], ["--preset", "stock", "--f-size", "1G"]):
            with self.subTest(bad):
                self.fails("format", "--yes", self.img, *bad)
        self.fails("format", self.img, "--preset", "table-split")
        self.assertIn("Keep", self.ok("ls", self.img, "E:/"))
        self.ok("format", self.img, "--preset", "table-split", "--preload", f"C={tree}",
                stdin="disk.img\n")
        self.assertIn("G ", self.ok("info", self.img))
        self.assertIn("xboxdash.xbe", self.ok("ls", self.img, "C:/"))
        self.ok("format", "--yes", self.img, "X", "--preload", f"x:={tree}")
        self.assertIn("xboxdash.xbe", self.ok("ls", self.img, "X:/"))
        self.ok("check", self.img)

    def test_pc_disk_with_preload(self):
        tree = self.dir / "t"
        tree.mkdir()
        (tree / "f").write_bytes(b"1")
        with self.pc_disk() as op:
            erase = ("format", "--erase-foreign", "/dev/sdq", "--preload", f"E={tree}")
            self.fails(*erase, stdin="no\n")
            op.assert_not_called()
            self.ok(*erase, stdin="/dev/sdq\n")
        self.assertIn("f", self.ok("ls", self.img, "E:/"))
        self.ok("check", self.img)

    def test_new_writes_refuse_pc_disks(self):
        self.ok("backup", self.img, self.dir / "c", "--partition", "C")
        with self.pc_disk() as op:
            for args in (["restore", "--yes", "/dev/sdq", self.dir / "c", "--partition", "C"],
                         ["table", "write", "--yes", "/dev/sdq", "--backup", self.dir / "o"],
                         ["repair", "--yes", "/dev/sdq", "E", "--undo-file", self.dir / "u"],
                         ["repair", "--yes", "/dev/sdq", "--undo", self.dir / "u"],
                         ["memory-unit", "--yes", "/dev/sdq"],
                         ["format", "--yes", "/dev/sdq", "--preset", "stock"]):
                with self.subTest(args[0]):
                    op.reset_mock()
                    self.assertIn("PC data", self.fails(*args))
                    op.assert_called_once_with("/dev/sdq", True, allow_foreign=False)

    def test_eeprom_keeps_keys_to_itself(self):
        from greenbox import eeprom
        e = eeprom.Eeprom(version="v1.1", serial="123456789012", mac="00:50:F2:00:00:01",
                          region="North America", video="NTSC-M", checksums_ok=True,
                          hdd_key=b"\xab" * 16, online_key=b"\xcd" * 16)
        f = self.dir / "e.bin"
        f.write_bytes(bytes(256))
        with mock.patch.object(eeprom, "parse", return_value=e):
            out = self.ok("eeprom", f)
            self.assertIn("123456789012", out)
            self.assertNotIn("abab", out)
            self.assertNotIn("cdcd", out)
            self.assertIn("ab" * 16, self.ok("eeprom", "--show-key", f))
        self.fails("eeprom", self.dir / "none")

    def test_security(self):
        from greenbox import atasec, eeprom
        state = atasec.Security(True, True, True, False, False, "MODEL", "SERIAL")
        password = eeprom.hdd_password(b"\xab" * 16, "MODEL", "SERIAL")
        with mock.patch.object(atasec, "status", return_value=state), \
                mock.patch.object(atasec, "unlock", return_value=state) as unlock, \
                mock.patch.object(atasec, "disable", return_value=state) as disable, \
                mock.patch.object(cli.getpass, "getpass", return_value="ab" * 16):
            self.assertRegex(self.ok("security", "status", "/dev/sdq"), "locked +yes")
            unlock.assert_not_called()
            self.assertNotIn("abab", self.ok("security", "unlock", "/dev/sdq"))
            unlock.assert_called_once_with("/dev/sdq", password, power_cycled=False)
            self.fails("security", "disable", "/dev/sdq", stdin="yes\n")
            disable.assert_not_called()
            self.ok("security", "disable", "/dev/sdq", stdin="/dev/sdq\n")
            disable.assert_called_once_with("/dev/sdq", password, power_cycled=False)

    def test_security_lock(self):
        from greenbox import atasec, eeprom
        state = atasec.Security(True, False, False, False, False, "MODEL", "SERIAL")
        password = eeprom.hdd_password(b"\xab" * 16, "MODEL", "SERIAL")
        file = self.dir / "recovery.json"
        args = ("security", "lock", "/dev/sdq", "--recovery-file", file)
        with mock.patch.object(atasec, "status", return_value=state) as status, \
                mock.patch.object(atasec, "lock", return_value=state) as lock, \
                mock.patch.object(atasec, "unlock", return_value=state) as unlock, \
                mock.patch.object(cli.getpass, "getpass", return_value="ab" * 16) as getpass:
            self.assertIn("--recovery-file", self.fails("security", "lock", "/dev/sdq"))
            file.write_text("old")
            self.assertIn("already exists", self.fails(*args))
            file.unlink()
            status.assert_not_called()
            for extra in ((), ("--yes",)):      # --yes does not replace typing the disk's name
                for typed in ("", "yes\n", "/dev/sdb\n"):
                    self.fails(*args, *extra, stdin=typed)
            lock.assert_not_called()
            code, out, err = self.run_cli(*args, "--yes", stdin="/dev/sdq\n")
            self.assertEqual(code, 0, err)
            lock.assert_called_once_with("/dev/sdq", password, str(file), power_cycled=False)
            self.assertIn("until it loses power", out)
            self.assertIn(atasec.LOCKED_NOTE, out)
            self.assertIn("serial SERIAL", err)
            # A key that is typed must be typed the same way twice.
            lock.reset_mock()
            with mock.patch.object(cli.getpass, "getpass", side_effect=["ab" * 16, "ac" * 16]):
                self.assertIn("differ", self.fails(*args, stdin="/dev/sdq\n"))
            lock.assert_not_called()
            for text in (out, err):
                self.assertNotIn(password.hex()[:40], text)
                self.assertNotIn("abab", text)
            # The saved file stands in for the key.
            getpass.reset_mock()
            atasec.save_recovery(file, state, password)
            self.ok("security", "unlock", "/dev/sdq", "--recovery-file", file)
            unlock.assert_called_once_with("/dev/sdq", password, power_cycled=False)
            getpass.assert_not_called()
            self.fails("security", "unlock", "/dev/sdq", "--recovery-file", file, "--eeprom", file)
            status.return_value = dataclasses.replace(state, serial="OTHER")
            self.assertIn("another drive", self.fails("security", "unlock", "/dev/sdq", "--recovery-file", file))
            lock.side_effect = atasec.LockFailed("Keep the drive's power ON")
            self.assertIn("power ON", self.fails("security", "lock", "/dev/sdq", "--recovery-file",
                                                 self.dir / "new", stdin="/dev/sdq\n"))

    def test_health(self):
        info = {"model": "ST\x1b", "serial": "1", "firmware": "2", "note": "",
                "smart": {"passed": False, "temperature_c": 30, "power_on_hours": None,
                          "bad_sectors": 4, "failing_attributes": 0, "updated": 10 ** 9}}
        with mock.patch.object(devices, "health", return_value=info):
            out = self.ok("health", "/dev/sdq")
        self.assertRegex(out, "passed +NO")
        self.assertNotIn("\x1b", out)
        with mock.patch.object(devices, "health", return_value={**info, "smart": None, "note": "none"}):
            self.assertIn("none", self.ok("health", "/dev/sdq"))

    def test_sizes(self):
        self.assertEqual([cli.parse_size(s) for s in ("512", "64K", "1.5GiB", "2tb")],
                         [512, 65536, 3 << 29, 2 << 40])

    def test_module_entry(self):
        done = subprocess.run([sys.executable, "-m", "greenbox", "ls", self.img], cwd=ROOT,
                              capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout.split()[0]), (0, "C:"), done.stderr)


if __name__ == "__main__":
    unittest.main()
