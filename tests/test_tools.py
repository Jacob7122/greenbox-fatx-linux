"""Backup, recovery, partition table, formatting, repair and sector tools, on images only."""
import hashlib
import io as _io
import os
import random
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from greenbox import backup, formatting, parttable, recover, repair, sectors  # noqa: E402
from greenbox.blockio import BlockIO  # noqa: E402
from greenbox.disk import F_START, LBA28_END, Disk, create_image  # noqa: E402
from greenbox.fatx import Cancelled, FatxError, NoSpace, Volume  # noqa: E402

GIB = 1 << 30
SMALL = 24 << 20
CHECKER = TMP = None


def setUpModule():
    global CHECKER, TMP
    TMP = tempfile.mkdtemp(prefix="fatxtools")
    CHECKER = os.path.join(TMP, "fatxcheck")
    subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-o", CHECKER,
                    str(ROOT / "tools" / "fatxcheck.c")], check=True)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def problems(path, *span):
    r = subprocess.run([CHECKER, str(path), *map(str, span)], capture_output=True, text=True)
    if r.returncode not in (0, 1):
        raise AssertionError(r.stderr)
    return [line for line in r.stdout.splitlines() if line.startswith("P\t")]


class After:
    """A cancel() that says yes from the n-th question on."""

    def __init__(self, n):
        self.n = n

    def __call__(self):
        self.n -= 1
        return self.n < 0


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=TMP)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def small(self, name="mu.img", size=SMALL, bpc=16384):
        path = self.dir / name
        formatting.create_memory_unit(path, size, bpc)
        return path

    def volume(self, path, writable=True):
        io = BlockIO(path, writable=writable)
        self.addCleanup(io.close)
        return Volume(io, 0, io.size)

    def put(self, vol, path, data):
        vol.put_stream(_io.BytesIO(data), path, len(data), datetime(2003, 5, 6, 7, 8, 10))

    def names(self):
        return sorted(p.name for p in self.dir.iterdir())


class Backups(Base):
    def test_round_trip_and_sparse(self):
        img = self.small()
        vol = self.volume(img)
        self.put(vol, "/a", os.urandom(300_000))
        seen = []
        digest = backup.backup(vol._io, self.dir / "b", progress=lambda *a: seen.append(a[:2]))
        self.assertEqual(digest, hashlib.sha256(img.read_bytes()).hexdigest())
        self.assertEqual(img.read_bytes(), (self.dir / "b").read_bytes())
        self.assertLess(os.stat(self.dir / "b").st_blocks * 512, 2 << 20)
        self.assertEqual(seen[-1][0], seen[-1][1])
        backup.backup(vol._io, self.dir / "full", sparse=False, verify=False)
        self.assertGreaterEqual(os.stat(self.dir / "full").st_blocks * 512, SMALL)
        saved = img.read_bytes()
        vol.remove("/a")
        self.assertEqual(backup.restore(self.dir / "b", vol._io, sha256=digest), digest)
        self.assertEqual(img.read_bytes(), saved)
        self.assertEqual(problems(img), [])

    def test_failed_backups_leave_nothing(self):
        vol = self.volume(self.small())
        dst = self.dir / "b"
        for n in range(12):
            with self.assertRaises(Cancelled):
                backup.backup(vol._io, dst, cancel=After(n))
            self.assertEqual(self.names(), ["mu.img"])
        with mock.patch.object(vol._io, "pread", side_effect=FatxError("read error")), \
                self.assertRaises(FatxError):
            backup.backup(vol._io, dst)
        with mock.patch.object(backup, "_hash_file", return_value="0"), \
                self.assertRaisesRegex(FatxError, "does not match"):
            backup.backup(vol._io, dst)
        with mock.patch.object(backup.shutil, "disk_usage", return_value=mock.Mock(free=5)), \
                self.assertRaises(NoSpace):
            backup.backup(vol._io, dst)
        self.assertEqual(self.names(), ["mu.img"])
        for name in ("b", "b.part"):
            (self.dir / name).write_bytes(b"mine")
            with self.assertRaisesRegex(FatxError, "exists"):
                backup.backup(vol._io, dst)
            self.assertEqual((self.dir / name).read_bytes(), b"mine")
            os.unlink(self.dir / name)
        (self.dir / "b").symlink_to(self.dir / "nowhere")
        with self.assertRaisesRegex(FatxError, "exists"):
            backup.backup(vol._io, dst)

    def test_name_taken_meanwhile(self):
        with backup.NewFile(self.dir / "x") as out:
            out.write(b"new")
            (self.dir / "x").write_bytes(b"old")
            with self.assertRaisesRegex(FatxError, "exists"):
                out.commit()
        self.assertEqual((self.dir / "x").read_bytes(), b"old")
        self.assertEqual(self.names(), ["x"])

    def test_restore_checks_first(self):
        img = self.small()
        vol = self.volume(img)
        before = img.read_bytes()
        good = self.dir / "good"
        digest = backup.backup(vol._io, good)
        bad = {"short": before[:-512], "long": before + bytes(512), "junk": b"x" * SMALL, "empty": b""}
        for name, data in bad.items():
            (self.dir / name).write_bytes(data)
            for kw in ({}, {"allow_smaller": True}, {"offset": 0, "size": SMALL}):
                with self.subTest(name), self.assertRaises(FatxError):
                    backup.restore(self.dir / name, vol._io, **kw)
        with self.assertRaisesRegex(FatxError, "SHA-256"):
            backup.restore(good, vol._io, sha256="0" * 64)
        with self.assertRaises(FatxError):
            backup.restore(self.dir / "none", vol._io)
        with self.assertRaises(FatxError):
            backup.restore(self.dir, vol._io)
        with BlockIO(self.small("ro.img")) as ro, self.assertRaisesRegex(FatxError, "read-only"):
            backup.restore(good, ro)
        self.assertEqual(img.read_bytes(), before)
        self.assertEqual(backup.restore(good, vol._io, sha256=digest.upper()), digest)

    def test_cut_off_restore_shows_as_unformatted(self):
        img = self.small()
        vol = self.volume(img)
        self.put(vol, "/a", os.urandom(9 << 20))
        backup.backup(vol._io, self.dir / "b")
        with self.assertRaisesRegex(Cancelled, "incomplete"):
            backup.restore(self.dir / "b", vol._io, cancel=After(2))
        self.assertNotEqual(img.read_bytes()[:4], b"FATX")
        with self.assertRaisesRegex(Cancelled, "everything was written"):
            backup.restore(self.dir / "b", vol._io, cancel=After(8))
        self.assertEqual(problems(img), [])

    def test_partition_of_a_disk(self):
        img = self.dir / "d.img"
        create_image(img, 9 * GIB)
        with Disk(BlockIO(img, writable=True)) as disk:
            c = disk.partition("C")
            self.put(disk.volume("C"), "/x", b"hello")
            backup.backup(disk.io, self.dir / "c", c.offset, c.size)
            disk.format_partition("C")
            backup.restore(self.dir / "c", disk.io, c.offset, c.size)
            disk.reload()
            self.assertEqual(disk.volume("C").read("/x"), b"hello")
            y = disk.partition("Y")
            with self.assertRaisesRegex(FatxError, "same size"):
                backup.restore(self.dir / "c", disk.io, y.offset, y.size)
            with self.assertRaises(FatxError):  # a partition is not a disk
                backup.restore(self.dir / "c", disk.io, allow_smaller=True)
        self.assertEqual(problems(self.dir / "c"), [])
        self.assertEqual(problems(img), [])

    def test_smaller_disk(self):
        big = self.dir / "big.img"
        with open(big, "wb") as f:
            f.truncate(10 * GIB)
        for table in (True, False):
            src = self.dir / f"src{table}"
            create_image(src, F_START + (64 << 20), write_table=table)
            with Disk(BlockIO(src, writable=True)) as d:
                self.put(d.volume("F"), "/deep", b"data" * 9999)
            with BlockIO(big, writable=True) as io:
                with self.assertRaisesRegex(FatxError, "less than"):
                    backup.restore(src, io)
                if not table:
                    with self.assertRaisesRegex(FatxError, "partition F would be unreadable"):
                        backup.restore(src, io, allow_smaller=True)
                    continue
                backup.restore(src, io, allow_smaller=True, verify=False)
            with Disk(BlockIO(big)) as d:
                self.assertEqual(d.volume("F").read("/deep"), b"data" * 9999)
            self.assertEqual(problems(big), [])


class Recovery(Base):
    BPC = 16384

    def setUp(self):
        super().setUp()
        self.vol = self.volume(self.small())

    def scan(self):
        return {d.path_hint: d for d in recover.scan(self.vol)}

    def test_good(self):
        data = os.urandom(100_000)
        self.put(self.vol, "/save.dat", data)
        self.put(self.vol, "/stays", b"x")
        self.vol.create("/empty")
        for name in ("/save.dat", "/empty"):
            self.vol.remove(name)
        before = (self.dir / "mu.img").read_bytes()
        found = self.scan()
        self.assertEqual(set(found), {"/save.dat", "/empty"})
        d = found["/save.dat"]
        self.assertEqual((d.name, d.size, d.chance, d.is_dir, d.modified),
                         ("save.dat", 100_000, "good", False, datetime(2003, 5, 6, 7, 8, 10)))
        self.assertEqual(recover.recover(self.vol, d, self.dir / "out"), [])
        self.assertEqual((self.dir / "out").read_bytes(), data)
        self.assertEqual(recover.recover(self.vol, found["/empty"], self.dir / "e"), [])
        self.assertEqual((self.dir / "e").read_bytes(), b"")
        with self.assertRaisesRegex(FatxError, "exists"):
            recover.recover(self.vol, d, self.dir / "out")
        self.assertEqual((self.dir / "mu.img").read_bytes(), before)

    def test_deleted_folder(self):
        tree = {"/G/default.xbe": os.urandom(50_000), "/G/media/a.bin": os.urandom(20_000)}
        self.vol.mkdir("/G")
        self.vol.mkdir("/G/media")
        self.vol.mkdir("/G/none")
        for k, v in tree.items():
            self.put(self.vol, k, v)
        self.vol.remove("/G", recursive=True)
        found = self.scan()
        self.assertEqual(set(found), {"/G", "/G/media", "/G/none", *tree})
        self.assertEqual({d.chance for d in found.values()}, {"good"})
        self.assertEqual(recover.recover(self.vol, found["/G"], self.dir / "G"), [])
        for k, v in tree.items():
            self.assertEqual((self.dir / k[1:]).read_bytes(), v)
        self.assertTrue((self.dir / "G/none").is_dir())

    def test_reused_clusters(self):
        b = self.BPC
        self.put(self.vol, "/long", b"L" * (b * 6))
        self.put(self.vol, "/first", b"F" * (b * 2))
        first = {n: self.vol.stat(n).first_cluster for n in ("/long", "/first")}
        self.vol.remove("/long")
        self.vol.remove("/first")
        # A new file on the third cluster of /long, and one on the first of /first.
        fat = self.vol._fat
        for victim, skip in (("/long", 2), ("/first", 0)):
            c = first[victim] + skip
            fat[c] = self.vol._end_mark
            self.vol._dirty.add(c * self.vol._width // 4096)
        self.vol._flush_fat()
        found = self.scan()
        self.assertEqual(found["/long"].chance, "partial")
        self.assertEqual(found["/first"].chance, "poor")
        notes = recover.recover(self.vol, found["/long"], self.dir / "long")
        self.assertIn("1 of 6 clusters", notes[0])
        self.assertEqual((self.dir / "long").read_bytes(), b"L" * b * 2 + bytes(b) + b"L" * b * 3)

    def test_overwritten_by_a_new_file(self):
        self.put(self.vol, "/old", b"O" * self.BPC)
        c = self.vol.stat("/old").first_cluster
        self.vol.remove("/old")
        self.vol._hint = c
        self.vol.mkdir("/pad")  # takes the slot in the root, and the cluster
        self.assertEqual(self.vol.stat("/pad").first_cluster, c)
        self.assertEqual(self.scan(), {})  # the entry itself is gone, too
        self.vol.mkdir("/pad/sub")
        self.put(self.vol, "/pad/one", b"1" * self.BPC)
        c = self.vol.stat("/pad/one").first_cluster
        self.vol.remove("/pad/one")
        self.vol._hint = c
        self.put(self.vol, "/two", b"2" * self.BPC)
        d = self.scan()["/pad/one"]
        self.assertEqual(d.chance, "poor")
        with self.assertRaisesRegex(FatxError, "nothing is left"):
            recover.recover(self.vol, d, self.dir / "one")
        self.assertEqual(self.names(), ["mu.img"])

    def test_fragmented_is_never_called_good(self):
        b = self.BPC
        self.put(self.vol, "/a", b"A" * b)
        self.put(self.vol, "/b", b"B" * b)
        self.vol.write_at("/a", b, b"A" * b)  # a, b, a
        self.assertEqual(len(self.vol._chain(self.vol.stat("/a").first_cluster).runs), 2)
        self.vol.remove("/a")
        self.assertEqual(self.scan()["/a"].chance, "partial")
        self.vol.remove("/b")
        found = self.scan()
        self.assertEqual({d.chance for d in found.values()}, {"partial"})
        self.assertIn("another deleted file", recover.recover(self.vol, found["/a"], self.dir / "a")[0])

    def test_moved_files_are_not_deleted(self):
        self.vol.mkdir("/d")
        self.put(self.vol, "/f", b"1" * 50)
        self.vol.rename("/f", "/d/f")
        self.assertEqual(self.scan(), {})

    def test_junk(self):
        rng = random.Random(5)
        self.vol.mkdir("/d")
        c = self.vol.stat("/d").first_cluster
        at = self.vol._data + (c - 1) * self.BPC
        for _ in range(30):
            junk = bytearray(rng.randbytes(self.BPC))
            for o in range(0, self.BPC, 64):
                junk[o] = 0xE5
            self.vol._io.pwrite(at, junk)
            self.vol.reload()
            for d in recover.scan(self.vol):
                self.assertIn(d.chance, ("good", "partial", "poor"))
        self.vol.remove("/d")
        self.vol._io.pwrite(at, rng.randbytes(self.BPC))
        self.vol.reload()
        self.assertEqual(self.scan()["/d"].chance, "poor")

    def test_folder_that_contains_itself(self):
        self.vol.mkdir("/d")
        self.vol.mkdir("/d/e")
        d, slot, e = self.vol._find("/d/e")
        self.vol._update(d, slot, first=self.vol.stat("/d").first_cluster)
        first = self.vol.stat("/d").first_cluster
        self.vol.remove("/d", recursive=True)
        self.vol._release([(first, 1)])
        self.assertEqual(set(self.scan()), {"/d", "/d/e"})

    def test_cancel_leaves_no_partial_file(self):
        self.put(self.vol, "/big", os.urandom(9 << 20))
        self.vol.remove("/big")
        d = self.scan()["/big"]
        with self.assertRaises(Cancelled):
            recover.recover(self.vol, d, self.dir / "big", cancel=After(2))
        self.assertEqual(self.names(), ["mu.img"])


class Table(Base):
    def image(self, size=F_START + (64 << 20), **kw):
        path = self.dir / "d.img"
        create_image(path, size, **kw)
        io = BlockIO(path, writable=True)
        self.addCleanup(io.close)
        return path, io

    def test_read_save_restore(self):
        path, io = self.image(f_size=32 << 20, g_size=32 << 20)
        table = parttable.read(io)
        self.assertEqual(len(table.entries), 14)
        self.assertEqual("".join(e.letter for e in table.entries if e.in_use), "ECXYZFG")
        self.assertEqual(table.warnings, [])
        sector = parttable.save(io, self.dir / "t")
        self.assertEqual((self.dir / "t").read_bytes(), sector)
        with self.assertRaisesRegex(FatxError, "exists"):
            parttable.save(io, self.dir / "t")
        with self.assertRaisesRegex(FatxError, "F, G would become unreadable"):
            parttable.remove(io, backup_path=self.dir / "old")
        self.assertFalse((self.dir / "old").exists())
        self.assertEqual(io.pread(0, 512), sector)
        self.assertEqual(parttable.remove(io, backup_path=self.dir / "old", force=True), sector)
        self.assertEqual(io.pread(0, 512), bytes(512))
        self.assertIsNone(parttable.read(io))
        parttable.restore(self.dir / "t", io, backup_path=self.dir / "blank")
        self.assertEqual(io.pread(0, 512), sector)
        self.assertEqual(problems(path), [])

    def test_add_to_a_disk_without_one(self):
        path, io = self.image(write_table=False)
        before = {p.letter: (p.offset, p.size) for p in Disk(io).partitions}
        with self.assertRaisesRegex(FatxError, "unreadable"):
            parttable.write_standard(io, 16 << 20, 16 << 20, backup_path=self.dir / "o")
        with self.assertRaisesRegex(FatxError, "exists"):
            parttable.write_standard(io, backup_path=path)
        self.assertEqual(io.pread(0, 512), bytes(512))
        rest = io.pread(512, 1 << 20)
        parttable.write_standard(io, backup_path=self.dir / "o")
        self.assertEqual({p.letter: (p.offset, p.size) for p in Disk(io).partitions}, before)
        self.assertEqual(io.pread(512, 1 << 20), rest)
        self.assertEqual(problems(path), [])
        parttable.restore(self.dir / "o", io, backup_path=self.dir / "o2")  # back to none
        self.assertIsNone(parttable.read(io))
        self.assertEqual(problems(path), [])

    def test_bad_files_refused(self):
        _, io = self.image()
        good = parttable.save(io, self.dir / "good")
        overlap = bytearray(good)
        overlap[48 + 32:48 + 64] = good[48:80]
        past = bytearray(good)
        struct.pack_into("<I", past, 48 + 5 * 32 + 24, 0x7FFFFFFF)
        for i, data in enumerate((good + b"x", good[:100], b"\x55" * 512, overlap, past)):
            (self.dir / f"b{i}").write_bytes(data)
            with self.subTest(i), self.assertRaises(FatxError):
                parttable.restore(self.dir / f"b{i}", io, backup_path=self.dir / "old")
        self.assertEqual(io.pread(0, 512), good)
        self.assertFalse((self.dir / "old").exists())

    def test_refuses_what_is_not_an_xbox_disk(self):
        with BlockIO(self.small(), writable=True) as io:
            with self.assertRaises(FatxError):
                parttable.write_standard(io, backup_path=self.dir / "o", force=True)
            self.assertEqual(io.pread(0, 4), b"FATX")
        blank = self.dir / "blank"
        with open(blank, "wb") as f:
            f.truncate(9 * GIB)
        with BlockIO(blank, writable=True) as io, self.assertRaisesRegex(FatxError, "not an Xbox"):
            parttable.write_standard(io, backup_path=self.dir / "o", force=True)


class Formatting(Base):
    def blank(self, size=F_START + (64 << 20)):
        path = self.dir / "d.img"
        with open(path, "wb") as f:
            f.truncate(size)
        disk = Disk(BlockIO(path, writable=True))
        self.addCleanup(disk.close)
        return path, disk

    def test_plans(self):
        big = 500 * 10 ** 9
        plans = {k: formatting.plan(big, k) for k in formatting.PRESETS}
        by = {k: {p.letter: p for p in v.partitions} for k, v in plans.items()}
        self.assertEqual(set(by["stock"]), set("CEXYZ"))
        f = by["f-only-no-table"]["F"]
        self.assertEqual(f.offset + f.size, LBA28_END)
        self.assertEqual(by["table-split"]["F"].size, by["table-split"]["G"].size)
        self.assertEqual(by["table-split"]["F"].cluster_size, 16 << 10)
        self.assertEqual(by["table-f-max"]["F"].cluster_size, 32 << 10)
        self.assertTrue(any("LBA48" in w for w in plans["table-f-max"].warnings))
        self.assertTrue(any("unused" in w for w in plans["f-only-no-table"].warnings))
        for args in ((big, "nope"), (GIB, "stock"), (F_START, "table-split"), (big, "stock", GIB),
                     (big, "table-custom", big), (big, "table-custom", 4096),
                     (big, "table-custom", -1), (big, "table-f-max", None, None, {"E": 32768}),
                     (big, "table-f-max", None, None, {"F": 3000}),
                     (big, "table-f-max", None, None, {"G": 32768})):
            with self.subTest(args), self.assertRaises(FatxError):
                formatting.plan(*args)

    def test_every_preset_is_valid(self):
        path, disk = self.blank()
        disk.io.pwrite(F_START, b"FATX")  # a leftover must not come back
        disk.reload()
        for preset in formatting.PRESETS:
            sizes = (24 << 20, 40 << 20) if preset == "table-custom" else ()
            plan = formatting.plan(disk.io.size, preset, *sizes,
                                   cluster_sizes={"F": 32768} if preset == "table-custom" else None)
            formatting.apply(disk, plan)
            got = {p.letter: (p.offset, p.size) for p in disk.partitions if p.formatted}
            self.assertEqual(got, {p.letter: (p.offset, p.size) for p in plan.partitions}, preset)
            bad = problems(path)
            if preset == "stock":
                self.assertEqual([p for p in bad if not p.startswith("P\tF\tSUPER")], [])
            else:
                self.assertEqual(bad, [], preset)
        self.assertEqual(disk.volume("F").cluster_size, 32768)

    def zip(self, name="p.zip", files=None, **kw):
        path = self.dir / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, **kw) as z:
            for k, v in (files or {}).items():
                z.writestr(k, v)
        return path

    def test_preload_and_wipe(self):
        path, disk = self.blank()
        disk.io.pwrite(0x100000, b"secret")
        data = os.urandom(70_000)
        tree = self.dir / "tree"
        (tree / "Apps/deep").mkdir(parents=True)
        (tree / "Apps/deep/x.bin").write_bytes(data)
        (tree / "zero").write_bytes(b"")
        (tree / "link").symlink_to("/etc/hostname")
        z = self.zip(files={"C/": b"", "dash/a/b.xbe": data, "xboxdash.xbe": b"hi"})
        seen = []
        with mock.patch.object(formatting, "_wipe",
                               lambda io, o, n, job: io.pwrite(0x100000, bytes(6))):
            skipped = formatting.apply(disk, formatting.plan(disk.io.size, "table-f-max"), wipe=True,
                                       preload={"E:": tree, "c": z},
                                       progress=lambda *a: seen.append(a))
        self.assertEqual([os.path.basename(s) for s in skipped], ["link"])
        self.assertEqual(disk.volume("E").read("/Apps/deep/x.bin"), data)
        self.assertEqual(disk.volume("C").read("/dash/a/b.xbe"), data)
        self.assertTrue(disk.volume("C").stat("/C").is_dir)
        self.assertEqual(disk.io.pread(0x100000, 6), bytes(6))
        self.assertTrue(all(a[0] <= a[1] for a in seen))
        self.assertEqual(problems(path), [])
        formatting.format_partition(disk, "C", preload=self.zip("q.zip", {"n": b"new"}))
        self.assertEqual([e.name for e in disk.volume("C").listdir()], ["n"])
        self.assertEqual(problems(path), [])

    def test_wipe_zeroes(self):
        path = self.small()
        with Disk(BlockIO(path, writable=True)) as disk:
            self.put(disk.volume("FATX"), "/s", b"SECRET" * 9999)
            formatting.format_partition(disk, "FATX", wipe=True)
        self.assertNotIn(b"SECRET", path.read_bytes())
        self.assertEqual(problems(path), [])

    def hostile(self):
        link = zipfile.ZipInfo("link")
        link.create_system, link.external_attr = 3, (stat.S_IFLNK | 0o777) << 16
        yield "link", {link: "/etc/passwd"}
        for i, name in enumerate(("../x", "/abs", "a/../../x", "a\\b", "C:/x", "a//b", "./a", "",
                                  "caf\u00e9", "x" * 43, "a?b", "nul\x01")):
            yield f"name{i}", {name: "x"}
        yield "case", {"Dir/a": "1", "dir/b": "2"}
        yield "twice", {"a": "1", "A": "2"}
        yield "both", {"a": "1", "a/b": "2"}

    def test_hostile_zips_refused_before_formatting(self):
        path, disk = self.blank()
        formatting.apply(disk, formatting.plan(disk.io.size, "table-f-max"))
        self.put(disk.volume("E"), "/keep", b"k")
        plan = formatting.plan(disk.io.size, "table-f-max")

        def refused(z, letter="E", what=FatxError):
            with self.assertRaises(what):
                formatting.apply(disk, plan, preload={letter: z})
            with self.assertRaises(what):
                formatting.format_partition(disk, letter, preload=z)
            self.assertEqual(disk.volume("E").read("/keep"), b"k")
        for name, files in self.hostile():
            with self.subTest(name):
                refused(self.zip(name + ".zip", files))
        bomb = self.dir / "bomb.zip"
        with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as z, z.open("zeros", "w") as f:
            for _ in range(300):
                f.write(bytes(1 << 20))
        refused(bomb)
        big = self.zip("big.zip", {"a": os.urandom(2 << 20)})
        raw = bytearray(big.read_bytes())
        at = raw.rindex(b"PK\x01\x02")
        for claim in (0xFFFFFFFE, 100, 3 << 20):  # lies about the unpacked size
            struct.pack_into("<I", raw, at + 24, claim)
            big.write_bytes(raw)
            refused(big)
        ok = bytearray(self.zip("crc.zip", {"a": os.urandom(5000)}).read_bytes())
        ok[600] ^= 1
        (self.dir / "crc.zip").write_bytes(ok)
        refused(self.dir / "crc.zip")
        (self.dir / "no.zip").write_bytes(b"not a zip")
        refused(self.dir / "no.zip")
        refused(self.dir / "missing")
        refused(self.zip("f.zip", {"a": os.urandom(65 << 20)}), "F", NoSpace)
        with self.assertRaises(FatxError):
            formatting.apply(disk, plan, preload={"G": self.zip("g.zip", {"a": b""})})
        self.assertEqual(problems(path), [])

    def test_cancel(self):
        path, disk = self.blank()
        formatting.apply(disk, formatting.plan(disk.io.size, "table-f-max"))
        self.put(disk.volume("E"), "/keep", b"k")
        z = self.zip(files={f"f{i}": os.urandom(5000) for i in range(5)})
        plan = formatting.plan(disk.io.size, "table-f-max")
        with self.assertRaises(Cancelled) as c:
            formatting.apply(disk, plan, preload={"E": z}, cancel=After(3))
        self.assertNotIn("erased", str(c.exception))
        self.assertEqual(disk.volume("E").read("/keep"), b"k")
        with self.assertRaisesRegex(Cancelled, "erased"):
            formatting.apply(disk, plan, preload={"E": z}, cancel=After(9))
        self.assertEqual(problems(path), [])

    def test_memory_units(self):
        for size in (8 << 20, 64 << 20):
            for bpc in (4096, 8192, 16384):
                path = self.small(f"{size}-{bpc}", size, bpc)
                vol = self.volume(path)
                self.put(vol, "/save", os.urandom(33_333))
                self.assertEqual(vol.cluster_size, bpc)
                self.assertEqual(problems(path), [])
        for args in ((8 << 20, 2048), (1000, None), (-5, None), (F_START, None)):
            with self.subTest(args), self.assertRaises(FatxError):
                formatting.create_memory_unit(self.dir / "bad", *args)
            self.assertFalse((self.dir / "bad").exists())
        with self.assertRaisesRegex(FatxError, "exists"):
            formatting.create_memory_unit(path, 8 << 20)

    def test_unit_formatted_by_a_console(self):
        """Its superblock says 4 sectors of 4096 bytes. 0.3.0 wrote 4 of 512 for 2 KB clusters."""
        for size in (8 << 20, 64 << 20, 4 << 30):
            for sector, bpc in ((4096, 16384), (512, 2048)):
                with self.subTest(size=size, sector=sector):
                    path = self.dir / f"{size}-{sector}"
                    with open(path, "xb") as f:
                        f.truncate(size)
                    with BlockIO(path, writable=True) as io:
                        Volume.format(io, 0, size, bpc, sector)
                        self.assertEqual(io.pread(8, 4), b"\4\0\0\0")
                    for i in range(3):  # empty, then with files
                        with Disk(BlockIO(path, writable=True)) as disk:
                            vol = disk.volume("FATX")
                            self.assertEqual((vol.cluster_size, disk.sector), (bpc, sector))
                            self.assertEqual(len(vol.listdir("/")), i)
                            self.put(vol, f"/save{i}", b"x" * 2_400_000)

    def test_blank_stick(self):
        path = self.dir / "stick"
        with open(path, "xb") as f:
            f.truncate(64 << 20)
        with Disk(BlockIO(path, writable=True)) as disk:
            self.assertEqual([(p.letter, p.formatted) for p in disk.partitions], [("FATX", False)])
            with self.assertRaisesRegex(FatxError, "4 KB"):
                formatting.format_partition(disk, "FATX", 2048)
            formatting.format_partition(disk, "FATX")
            self.assertEqual(disk.io.pread(8, 4), b"\4\0\0\0")
        self.assertEqual(problems(path), [])

    def test_partition_dump_keeps_hard_disk_sectors(self):
        path = self.dir / "dump"
        with open(path, "xb") as f:
            f.truncate(64 << 20)
        with BlockIO(path, writable=True) as io:
            Volume.format(io, 0, io.size, 16384)
        with Disk(BlockIO(path, writable=True)) as disk:
            formatting.format_partition(disk, "FATX", wipe=True)
            self.assertEqual(disk.io.pread(8, 4), b"\x20\0\0\0")


class Repairs(Base):
    """Damage a small volume, repair it, let the C checker judge, undo, compare bytes."""

    def setUp(self):
        super().setUp()
        self.img = self.small(bpc=4096)
        self.vol = self.volume(self.img)
        self.vol.mkdir("/d")
        self.vol.mkdir("/d/sub")
        self.data = {p: os.urandom(n) for p, n in (("/a", 20_000), ("/b", 30_000), ("/d/c", 9_000),
                                                   ("/d/sub/e", 5_000), ("/tiny", 7))}
        for p, v in self.data.items():
            self.put(self.vol, p, v)

    def first(self, path):
        return self.vol.stat(path).first_cluster

    def fat(self, i, value):
        self.vol._set(i, value)
        self.vol._flush_fat()

    def entry(self, path, **new):
        d, slot, _ = self.vol._find(path)
        self.vol._update(d, slot, **new)

    def raw(self, path, at, data):
        d, slot, _ = self.vol._find(path)
        raw = bytearray(d.raw[slot * 64:slot * 64 + 64])
        raw[at:at + len(data)] = data
        self.vol._put_slot(d, slot, raw)

    def cycle(self, *kinds, intact=()):
        self.vol.reload()
        broken = self.img.read_bytes()
        fixes = repair.plan(self.vol)
        self.assertEqual(self.img.read_bytes(), broken)
        self.assertEqual({f.kind for f in fixes}, set(kinds), fixes)
        undo = self.dir / "undo"
        self.assertEqual(repair.apply(self.vol, fixes, undo), fixes)
        self.assertEqual(problems(self.img), [])
        self.assertEqual(self.vol.check(), [])
        self.assertEqual(repair.plan(self.vol), [])
        for p in intact:
            self.assertEqual(self.vol.read(p), self.data[p], p)
        fixed = self.img.read_bytes()
        repair.undo(self.vol._io, undo)
        self.assertEqual(self.img.read_bytes(), broken)
        self.vol._io.pwrite(0, fixed)
        self.vol.reload()
        os.unlink(undo)
        return fixes

    def test_nothing_to_do(self):
        self.assertEqual(repair.plan(self.vol), [])
        self.assertEqual(repair.apply(self.vol, [], self.dir / "u"), [])
        self.assertEqual(self.names(), ["mu.img"])

    def test_orphans(self):
        c = self.vol.total_clusters
        self.fat(c, self.vol._end_mark)
        self.fat(c - 5, 0xFFF1)  # not even a valid value
        self.cycle("orphans", intact=self.data)

    def test_broken_chains(self):
        a = self.first("/a")
        for value in (0, 0xFFF0, a, self.vol._bad_mark):
            self.fat(a + 2, value)
            self.cycle("chain", "orphans", intact=("/b", "/d/c", "/d/sub/e", "/tiny"))
            keep = 2 * 4096 if value == self.vol._bad_mark else 3 * 4096
            self.assertEqual(self.vol.read("/a"), self.data["/a"][:keep])
            self.vol.remove("/a")
            self.fat(a + 2, 0)
            self.vol._hint = a
            self.put(self.vol, "/a", self.data["/a"])
            self.assertEqual(self.first("/a"), a)

    def test_chain_starts_nowhere(self):
        self.entry("/a", first=0xFFFFFF)
        self.cycle("chain", "orphans", intact=("/b",))
        self.assertEqual(self.vol.stat("/a").size, 0)

    def test_sizes(self):
        self.entry("/a", size=4096)
        self.entry("/b", size=4_000_000_000)
        self.entry("/tiny", first=0)
        self.cycle("size", "orphans", intact=("/d/c",))
        self.assertEqual(self.vol.read("/a"), self.data["/a"][:4096])
        self.assertTrue(self.vol.read("/b").startswith(self.data["/b"]))
        self.assertEqual(self.vol.stat("/tiny").size, 0)

    def test_cross_links(self):
        a, b = self.first("/a"), self.first("/b")
        self.fat(a + 1, b + 1)  # a: two of its own, then b's tail
        self.cycle("crosslink", "orphans", "size", intact=("/b",))
        want = self.data["/a"][:8192] + self.data["/b"][4096:4096 + 20_000 - 8192]
        self.assertEqual(self.vol.read("/a"), want)

    def test_shared_tail_that_nobody_keeps(self):
        self.entry("/a", size=4096)  # b runs through all of a, which only keeps one cluster
        self.fat(self.first("/b"), self.first("/a"))
        self.cycle("crosslink", "size", "orphans", intact=("/d/c",))
        self.assertEqual(self.vol.read("/a"), self.data["/a"][:4096])
        got = self.vol.read("/b")
        self.assertEqual(len(got), 6 * 4096)
        self.assertEqual(got[:4096 + 20_000], self.data["/b"][:4096] + self.data["/a"])

    def test_one_file_under_two_names(self):
        self.vol.create("/d/twin")
        self.entry("/d/twin", first=self.first("/b"), size=30_000)
        self.vol.reload()
        self.cycle("crosslink", intact=self.data)
        self.assertEqual(self.vol.read("/d/twin"), self.data["/b"])
        self.assertNotEqual(self.first("/d/twin"), self.first("/b"))

    def test_folders(self):
        self.vol.mkdir("/loop")
        self.vol.mkdir("/twin")
        self.vol.mkdir("/data")
        self.vol.mkdir("/void")
        old = [self.first(p) for p in ("/loop", "/twin", "/data", "/void")]
        self.entry("/loop", first=1)
        self.entry("/twin", first=self.first("/d"))
        self.entry("/void", first=0)
        self.vol._io.pwrite(self.vol._data + (old[2] - 1) * 4096, b"\x07text" * 800)
        self.cycle("entry", "orphans", intact=self.data)
        self.assertEqual({e.name for e in self.vol.listdir()}, {"a", "b", "d", "tiny"})

    def test_folder_chain(self):
        for i in range(70):  # /d needs a second cluster
            self.vol.create(f"/d/n{i}")
        self.fat(self.first("/d"), 0)
        self.cycle("chain", "orphans", intact=("/a", "/b", "/d/c", "/d/sub/e"))
        self.assertEqual(len(self.vol.listdir("/d")), 64)

    def test_junk_entries_and_names(self):
        self.raw("/tiny", 0, b"\x90")
        self.raw("/a", 0, b"\x03\x20x/y\xff")
        self.raw("/d/c", 0, b"\x03\x20sub\xff")
        self.vol.reload()
        self.cycle("entry", "name", "orphans")
        self.assertEqual(self.vol.read("/x_y"), self.data["/a"])
        self.assertEqual({e.name.split("~")[0] for e in self.vol.listdir("/d")}, {"sub"})

    def test_marker(self):
        self.fat(0, 0)
        self.cycle("marker", intact=self.data)

    def test_choosing(self):
        self.fat(self.vol.total_clusters, self.vol._end_mark)
        self.entry("/a", size=4096)
        self.entry("/b", size=4096)
        self.vol.reload()
        fixes = repair.plan(self.vol)
        orphans = [f for f in fixes if f.kind == "orphans"]
        before = self.img.read_bytes()
        with self.assertRaisesRegex(FatxError, "together"):
            repair.apply(self.vol, orphans, self.dir / "u")
        with self.assertRaisesRegex(FatxError, "planned"):
            repair.apply(self.vol, [repair.Fix("size", "/a", "?")], self.dir / "u")
        self.assertEqual(self.img.read_bytes(), before)
        self.assertEqual(self.names(), ["mu.img"])
        repair.apply(self.vol, [f for f in fixes if f.path == "/a"], self.dir / "u")
        self.assertEqual({f.path for f in repair.plan(self.vol)}, {"/b", ""})

    def test_no_space(self):
        self.vol.create("/twin")
        self.entry("/twin", first=self.first("/b"), size=30_000)
        self.vol.reload()
        self.put(self.vol, "/fill", bytes(self.vol.free_bytes - 4096))
        before, fixes = self.img.read_bytes(), repair.plan(self.vol)
        with self.assertRaises(NoSpace):
            repair.apply(self.vol, fixes, self.dir / "u")
        self.assertEqual(self.img.read_bytes(), before)
        self.assertEqual(self.names(), ["mu.img"])

    def test_failure_and_cancel_put_everything_back(self):
        self.vol.create("/twin")
        self.entry("/twin", first=self.first("/b"), size=30_000)
        self.entry("/a", size=1)
        self.vol.reload()
        before, fixes = self.img.read_bytes(), repair.plan(self.vol)
        real, io = self.vol._io.pwrite, self.vol._io
        for n in range(3):
            calls = []

            def flaky(off, data, calls=calls, n=n):
                calls.append(off)
                if len(calls) == n + 1:
                    real(off, bytes(data)[:100])  # a torn write
                    raise FatxError("write error")
                real(off, data)
            with mock.patch.object(io, "pwrite", flaky), \
                    self.assertRaisesRegex(FatxError, "put back"):
                repair.apply(self.vol, fixes, self.dir / "u")
            self.assertEqual(self.img.read_bytes(), before)
            self.assertEqual(self.names(), ["mu.img"])
        cancelled = 0
        for n in range(200):
            try:
                repair.apply(self.vol, fixes, self.dir / "u", cancel=After(n))
                break
            except Cancelled:
                cancelled += 1
                self.assertEqual(self.img.read_bytes(), before)
                self.assertEqual(self.names(), ["mu.img"])
        self.assertGreater(cancelled, 5)
        self.assertEqual(problems(self.img), [])

    def test_undo_refusals(self):
        self.entry("/a", size=1)
        self.vol.reload()
        undo = self.dir / "u"
        fixes = repair.plan(self.vol)
        undo.write_bytes(b"mine")
        with self.assertRaisesRegex(FatxError, "exists"):
            repair.apply(self.vol, fixes, undo)
        undo.unlink()
        repair.apply(self.vol, fixes, undo)
        good, after = undo.read_bytes(), self.img.read_bytes()
        for bad in (good[:-1], good[:60], b"", good[:80] + b"\0" + good[81:], b"\0" * 500):
            (self.dir / "bad").write_bytes(bad)
            with self.assertRaisesRegex(FatxError, "not a complete"):
                repair.undo(self.vol._io, self.dir / "bad")
        self.put(self.vol, "/newer", b"n" * 5000)
        newer = self.img.read_bytes()
        with self.assertRaisesRegex(FatxError, "changed after"):
            repair.undo(self.vol._io, undo)
        self.assertEqual(self.img.read_bytes(), newer)
        self.vol._io.pwrite(0, after)
        with BlockIO(self.small("other.img"), writable=True) as other, \
                self.assertRaisesRegex(FatxError, "another disk"):
            repair.undo(other, undo)
        repair.undo(self.vol._io, undo)

    def test_random_damage(self):
        rng = random.Random(int(os.environ.get("FATX_SEED", "3")))
        clean = self.img.read_bytes()
        rounds = int(60 * float(os.environ.get("FATX_OPS", "1")))
        done = 0
        for i in range(rounds):
            self.vol._io.pwrite(0, clean)
            self.vol.reload()
            used = [c for c in range(1, self.vol.total_clusters) if self.vol._fat[c]]
            dirs = [1, self.first("/d"), self.first("/d/sub")]
            for _ in range(rng.randint(1, 5)):
                if rng.random() < .6:
                    self.fat(rng.choice(used), rng.choice(
                        [0, 0xFFF7, 0xFFFF, rng.choice(used), rng.randrange(65536)]))
                else:
                    at = self.vol._data + (rng.choice(dirs) - 1) * 4096 + 64 * rng.randrange(6)
                    at += rng.choice([0, 1, 3, 44, 45, 48, 49])
                    self.vol._io.pwrite(at, bytes([rng.randrange(256)]))
            self.vol.reload()
            broken = self.img.read_bytes()
            with self.subTest(i):
                try:
                    fixes = repair.plan(self.vol)
                except FatxError as e:
                    self.assertIn("root folder", str(e))
                    continue
                undo = self.dir / f"u{i}"
                repair.apply(self.vol, fixes, undo)
                self.assertEqual(self.vol.check(), [])
                left = [p for p in problems(self.img)
                        if p.split("\t")[2] not in ("ATTR", "PAD", "NAME", "SIZE", "DATE")]
                self.assertEqual(left, [])
                if fixes:
                    done += 1
                    repair.undo(self.vol._io, undo)
                self.assertEqual(self.img.read_bytes(), broken)
        self.assertGreater(done, rounds // 2)


class Sectors(Base):
    def test_all(self):
        path = self.dir / "s"
        data = bytearray(9 << 20)
        data[(4 << 20) - 3:(4 << 20) + 3] = b"needle"  # across two blocks
        data[0:3] = b"abc"
        path.write_bytes(data)
        with BlockIO(path) as io:
            self.assertEqual(sectors.read(io, 0, 1)[:3], b"abc")
            self.assertEqual(sectors.find(io, b"needle"), (4 << 20) - 3)
            self.assertIsNone(sectors.find(io, b"needle", 4 << 20))
            self.assertIsNone(sectors.find(io, b"needle", 0, 4 << 20))
            self.assertEqual(sectors.find(io, b"c", 2), 2)
            for bad in ((-1, 1), ((9 << 20) // 512, 1)):
                with self.assertRaises(FatxError):
                    sectors.read(io, *bad)
            with self.assertRaises(FatxError):
                sectors.find(io, b"")
            with self.assertRaises(Cancelled):
                sectors.find(io, b"zz", cancel=After(1))
        line = sectors.hexdump(b"abc\x00\xff" + bytes(12), 0x200).splitlines()
        self.assertEqual(len(line), 2)
        self.assertTrue(line[0].startswith("0000000200  61 62 63 00 ff"))
        self.assertTrue(line[0].endswith("|abc.............|"))


if __name__ == "__main__":
    unittest.main()
