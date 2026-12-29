"""Device discovery against canned lsblk output. udisks is never called."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from greenbox import devices  # noqa: E402
from greenbox.fatx import FatxError, ReadOnly  # noqa: E402

GB = 10 ** 9
_numbers = {}


def node(name, type="part", mount=None, fs=None, uuid=None, children=(), **more):
    number = _numbers.setdefault(name, len(_numbers))
    path = f"/dev/mapper/{name}" if type in ("crypt", "lvm") else f"/dev/{name}"
    return {"name": name, "path": path, "maj:min": f"8:{number}", "model": None,
            "size": 100 * GB, "type": type, "rm": False, "hotplug": False, "tran": None,
            "fstype": fs, "uuid": uuid, "label": None, "pttype": None, "parttypename": None, "mountpoints": [mount], "children": list(children), **more}


def disk(name, *children, **more):
    return node(name, "disk", children=children, **more)


def ntfs_disk(table):
    """An unmounted Windows disk."""
    kind = "Microsoft basic data" if table == "gpt" else "HPFS/NTFS/exFAT"
    small = ("sdq1", {"parttypename": "Microsoft reserved"}) if table == "gpt" else \
        ("sdq1", {"fs": "ntfs", "label": "System Reserved", "parttypename": kind})
    return disk("sdq", node(small[0], size=16 << 20, pttype=table, **small[1]),
                node("sdq2", fs="ntfs", uuid="64D2", size=256042336256, pttype=table,
                     parttypename=kind), pttype=table)


def scan(*roots, sources=()):
    tree = json.loads(json.dumps({"blockdevices": roots}))
    return {d.path[5:]: d for d, _ in devices._scan(tree, set(sources))}


class Blank(unittest.TestCase):
    """udev has examined every disk and found nothing."""
    udev = {}

    def setUp(self):
        p = mock.patch.object(devices, "_udev", lambda number: self.udev)
        p.start()
        self.addCleanup(p.stop)


class Foreign(Blank):
    def of(self, root):
        return scan(root)["sdq"].foreign

    def test_unmounted_ntfs(self):
        for table, first in (("gpt", "sdq1 16M Microsoft reserved"),
                             ("dos", 'sdq1 16M ntfs "System Reserved"')):
            with self.subTest(table):
                d = scan(ntfs_disk(table))["sdq"]
                self.assertEqual((d.is_system, d.in_use), (False, False))
                self.assertEqual(d.foreign, [f"sdq 93.1G {table} partition table", first,
                                             "sdq2 238.5G ntfs"])

    def test_blank_or_xbox_disk_is_clean(self):
        self.assertEqual(self.of(disk("sdq")), [])

    def test_each_sign_counts(self):
        self.assertEqual(len(self.of(disk("sdq", pttype="gpt"))), 1)
        self.assertEqual(self.of(disk("sdq", fs="ext4", label="a\nb")), ['sdq 93.1G ext4 "a?b"'])
        self.assertEqual(self.of(disk("sdq", node("sdq1"))), ["sdq1 93.1G unknown content"])
        nested = node("sdq1", fs="crypto_LUKS", children=[node("c", "crypt", fs="ext4")])
        self.assertEqual(len(self.of(disk("sdq", nested))), 2)

    def test_udev_knows_more_than_lsblk(self):
        for extra in ({"ID_FS_TYPE": "ntfs"}, {"ID_PART_TABLE_TYPE": "dos"}, {"ID_FS_AMBIVALENT": "x"}):
            self.udev = extra
            self.assertEqual(len(self.of(disk("sdq"))), 1, extra)

    def test_no_metadata_is_not_clean(self):
        self.udev = None
        self.assertIn("udev has no current data", self.of(disk("sdq"))[0])
        self.udev = {}
        for column in ("pttype", "fstype"):
            root = disk("sdq")
            del root[column]
            self.assertIn("contents unknown", self.of(root)[0])


class UdevFile(unittest.TestCase):
    def read(self, text):
        with mock.patch("builtins.open", mock.mock_open(read_data=text)):
            return devices._udev("8:0")

    def test_states(self):
        self.assertEqual(self.read("I:123\nE:ID_FS_TYPE=ntfs\nG:x\n"), {"ID_FS_TYPE": "ntfs"})
        self.assertEqual(self.read("I:123\n"), {})
        self.assertIsNone(self.read("E:ID_MODEL=x\n"))
        with mock.patch("builtins.open", side_effect=FileNotFoundError):
            self.assertIsNone(devices._udev("8:0"))


class Recheck(unittest.TestCase):
    def test_waits_for_newer_data(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(devices, "_UDEV_DIR", tmp), \
                mock.patch.object(devices, "_RECHECK_DIR", tmp + "/recheck"):
            db, note = Path(tmp, "b8:0"), Path(tmp, "recheck", "8:0")
            db.write_text("I:1\n")
            self.assertTrue(devices.wait_examined("8:0", 0))        # never unlocked here
            note.parent.mkdir()
            note.touch()
            for age, fresh in ((-1, False), (0, False), (1, True)):
                os.utime(db, ns=(0, note.stat().st_mtime_ns + age * 10 ** 9))
                self.assertEqual(devices.wait_examined("8:0", 0), fresh)
                self.assertEqual(devices._udev("8:0"), {} if fresh else None)
            db.unlink()
            self.assertFalse(devices.wait_examined("8:0", 0))
            with mock.patch.object(devices.os, "stat", side_effect=PermissionError):
                self.assertIsNone(devices._udev("8:0"))


class Scan(Blank):
    def state(self, d):
        return (d.is_system, d.in_use)

    def test_idle_disk(self):
        d = scan(disk("sdq", node("sdq1", fs="ntfs", uuid="1"), model=" ST  380 ", tran="usb",
                      hotplug=True))["sdq"]
        self.assertEqual(self.state(d), (False, False))
        self.assertEqual((d.model, d.transport, d.removable, d.size), ("ST 380", "usb", True, 100 * GB))

    def test_plain_mounts_and_swap(self):
        for where in ("/", "/boot", "/home", "/run/media/me/usb", "[SWAP]"):
            with self.subTest(where):
                self.assertEqual(self.state(scan(disk("sdq", node("sdq1", mount=where)))["sdq"]), (True, True))
        self.assertTrue(scan(disk("sdq", mount="/mnt"))["sdq"].is_system)

    def test_old_lsblk_mountpoint(self):
        n = node("sdq1")
        del n["mountpoints"]
        n["mountpoint"] = "/"
        self.assertTrue(scan(disk("sdq", n))["sdq"].is_system)

    def test_luks_lvm_stack(self):
        root = node("root", "lvm", mount="/", fs="ext4", uuid="r")
        crypt = node("luks", "crypt", fs="LVM2_member", uuid="p", children=[root])
        got = scan(disk("sdq", node("sdq1", fs="crypto_LUKS", uuid="c", children=[crypt])), disk("sdr"))
        self.assertTrue(got["sdq"].is_system)
        self.assertEqual(self.state(got["sdr"]), (False, False))

    def test_shared_children_printed_once(self):
        full = node("md0", "raid1", fs="crypto_LUKS", uuid="m",
                    children=[node("x", "crypt", mount="/home")])
        bare = node("md0", "raid1", fs="crypto_LUKS", uuid="m")
        for a, b in ((full, bare), (bare, full)):
            got = scan(disk("sdq", node("sdq1", children=[a])), disk("sdr", node("sdr1", children=[b])))
            self.assertTrue(got["sdq"].is_system and got["sdr"].is_system)

    def test_btrfs_members(self):
        got = scan(disk("sdq", node("sdq1", fs="btrfs", uuid="b", mount="/")),
                   disk("sdr", fs="btrfs", uuid="b"),
                   disk("sds", node("sds1", fs="crypto_LUKS", uuid="z", children=[
                       node("y", "crypt", fs="btrfs", uuid="b")])),
                   disk("sdt", fs="btrfs", uuid="other"))
        self.assertEqual([got[k].is_system for k in ("sdq", "sdr", "sds", "sdt")], [True] * 3 + [False])

    def test_unlocked_but_unmounted_is_busy(self):
        d = scan(disk("sdq", node("sdq1", fs="crypto_LUKS", children=[node("c", "crypt")])))["sdq"]
        self.assertEqual(self.state(d), (False, True))

    def test_spare_lvm_member_is_busy(self):
        got = scan(disk("sdq", node("sdq1", fs="LVM2_member", children=[node("v", "lvm")])),
                   disk("sdr", node("sdr1", fs="LVM2_member")))
        self.assertTrue(got["sdr"].in_use)

    def test_zfs_is_system(self):
        self.assertTrue(scan(disk("sdq", node("sdq1", fs="zfs_member")))["sdq"].is_system)

    def test_kernel_mount_table_counts(self):
        self.assertTrue(scan(disk("sdq", node("sdq1")), sources=["/dev/sdq1"])["sdq"].is_system)

    def test_only_real_disks(self):
        got = scan(disk("zram0"), node("loop0", "loop"), node("sr0", "rom"), disk("sdq", size=0), disk("sdr"))
        self.assertEqual(list(got), ["sdr"])

    def test_garbage_fails_closed(self):
        for tree in ({}, {"blockdevices": [{}]}, {"blockdevices": [None]}, []):
            with self.subTest(tree), mock.patch.object(devices, "_run_lsblk", return_value=tree), \
                    self.assertRaises(FatxError):
                devices.list_devices()

    def test_real_lsblk_marks_root(self):
        """Plain read-only lsblk on this machine."""
        try:
            found = devices.list_devices()
        except FatxError as exc:
            self.skipTest(str(exc))
        if not found or not any(s.startswith("/dev/") for s in devices._kernel_sources()):
            self.skipTest("no disks visible")
        self.assertTrue(any(d.is_system for d in found))


class Open(Blank):
    def setUp(self):
        super().setUp()
        tmp = tempfile.NamedTemporaryFile()
        self.addCleanup(tmp.close)
        tmp.truncate(1 << 20)
        self.file = tmp.name
        self.idle = {"blockdevices": [disk("sdq")]}
        self.foreign = {"blockdevices": [ntfs_disk("gpt")]}
        self.mounted = {"blockdevices": [disk("sdq", node("sdq1", fs="ext4", mount="/mnt"))]}
        self.unlocked = {"blockdevices": [disk("sdq", node("sdq1", children=[node("c", "crypt")]))]}
        self.fds = []
        for name, value in (("_kernel_sources", lambda: set()), ("_check_fd", mock.Mock())):
            p = mock.patch.object(devices, name, value)
            p.start()
            self.addCleanup(p.stop)

    def attempt(self, writable, *trees, **more):
        def opener(path, w):
            self.assertEqual((path, w), ("/dev/sdq", writable))
            self.fds.append(os.open(self.file, os.O_RDWR if w else os.O_RDONLY))
            return self.fds[-1]
        with mock.patch.object(devices, "_run_lsblk", side_effect=trees), \
                mock.patch.object(devices, "_udisks_open", side_effect=opener):
            return devices.open_device("/dev/sdq", writable, **more)

    def test_read_allowed_when_mounted(self):
        with self.attempt(False, self.mounted) as io:
            self.assertFalse(io.writable)
            self.assertEqual(io.path, "/dev/sdq")

    def test_write_idle(self):
        with self.attempt(True, self.idle, self.idle) as io:
            self.assertTrue(io.writable)

    def test_write_refused_before_udisks(self):
        for tree in (self.mounted, self.unlocked):
            with self.assertRaises(ReadOnly):
                self.attempt(True, tree)
        self.assertEqual(self.fds, [])

    def test_mounted_during_prompt(self):
        with self.assertRaises(ReadOnly):
            self.attempt(True, self.idle, self.mounted)
        with self.assertRaises(OSError):
            os.fstat(self.fds[0])

    def test_foreign_refused(self):
        for table in ("gpt", "dos"):
            with self.assertRaises(devices.ForeignDisk) as caught:
                self.attempt(True, {"blockdevices": [ntfs_disk(table)]})
            self.assertIn("sdq2 238.5G ntfs", caught.exception.foreign)
            self.assertIn("sdq2 238.5G ntfs", str(caught.exception))
        self.assertEqual(self.fds, [])
        self.attempt(False, self.foreign).close()

    def test_foreign_appears_during_prompt(self):
        with self.assertRaises(devices.ForeignDisk):
            self.attempt(True, self.idle, self.foreign)
        with self.assertRaises(OSError):
            os.fstat(self.fds[0])

    def test_unknown_metadata_refused(self):
        self.udev = None
        with self.assertRaises(devices.ForeignDisk):
            self.attempt(True, self.idle)

    def test_allow_foreign_overrides_nothing_else(self):
        self.attempt(True, self.foreign, self.foreign, allow_foreign=True).close()
        for trees in ((self.mounted,), (self.unlocked,), (self.foreign, self.mounted),
                      (self.foreign, self.unlocked)):
            with self.assertRaises(ReadOnly):
                self.attempt(True, *trees, allow_foreign=True)

    def test_unknown_path(self):
        for path in ("/dev/sdq1", self.file, "/dev/nope"):
            with mock.patch.object(devices, "_run_lsblk", return_value=self.idle), \
                    mock.patch.object(devices, "_udisks_open") as opener, self.assertRaises(FatxError):
                devices.open_device(path)
            opener.assert_not_called()


class CheckWritable(Blank):
    def test_rules(self):
        busy = disk("sdq", node("sdq1", children=[node("c", "crypt")]))
        mounted = disk("sdq", node("sdq1", mount="/"))
        for root, error in ((busy, ReadOnly), (mounted, ReadOnly),
                            (ntfs_disk("gpt"), devices.ForeignDisk), (disk("sdq"), None)):
            with mock.patch.object(devices, "_run_lsblk", return_value={"blockdevices": [root]}), \
                    mock.patch.object(devices, "_kernel_sources", set):
                if error:
                    self.assertRaises(error, devices.check_writable, "/dev/sdq")
                else:
                    device, number = devices.check_writable("/dev/sdq")
                    self.assertEqual((device.path, number), ("/dev/sdq", root["maj:min"]))


class Health(Blank):
    DRIVE = {"Model": "TESTDISK", "Serial": "S1", "Revision": "F1"}
    ATA = {"SmartSupported": True, "SmartEnabled": True, "SmartUpdated": 1700000000,
           "SmartFailing": False, "SmartTemperature": 313.15, "SmartPowerOnSeconds": 7200,
           "SmartNumBadSectors": 3, "SmartNumAttributesFailing": -1}

    def health(self, ata, drive=DRIVE):
        with mock.patch.object(devices, "_run_lsblk", return_value={"blockdevices": [disk("sdq")]}), \
                mock.patch.object(devices, "_kernel_sources", set), \
                mock.patch.object(devices, "_udisks_properties", return_value=(drive, ata)):
            return devices.health("/dev/sdq")

    def test_full(self):
        got = self.health(self.ATA)
        self.assertEqual((got["model"], got["serial"], got["firmware"]), ("TESTDISK", "S1", "F1"))
        self.assertEqual(got["smart"], {"passed": True, "temperature_c": 40, "power_on_hours": 2,
                                        "bad_sectors": 3, "failing_attributes": None,
                                        "updated": 1700000000})
        self.assertFalse(self.health({**self.ATA, "SmartFailing": True})["smart"]["passed"])

    def test_missing_is_never_healthy(self):
        for change in ({"SmartSupported": False}, {"SmartEnabled": False}, {"SmartUpdated": 0}):
            got = self.health({**self.ATA, **change})
            self.assertIsNone(got["smart"])
            self.assertTrue(got["note"])
        self.assertIn("not available", self.health({}, {})["note"])


class Descriptor(unittest.TestCase):
    def test_not_a_block_device(self):
        with tempfile.TemporaryFile() as f, self.assertRaises(FatxError):
            devices._check_fd(f.fileno(), "8:0")

    def test_number(self):
        info = mock.Mock(st_mode=0o60660, st_rdev=os.makedev(8, 16))
        with mock.patch.object(devices.os, "fstat", return_value=info):
            devices._check_fd(3, "8:16")
            with self.assertRaises(FatxError):
                devices._check_fd(3, "8:0")


if __name__ == "__main__":
    unittest.main()
