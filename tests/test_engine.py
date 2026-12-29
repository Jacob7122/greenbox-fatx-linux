import os
import random
import struct
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from greenbox import disk as diskmod  # noqa: E402
from greenbox.blockio import BlockIO  # noqa: E402
from greenbox.disk import Disk, create_image  # noqa: E402
from greenbox.fatx import (BadName, Cancelled, Corrupt, Exists, FatxError, NoSpace, NotEmpty,  # noqa: E402
                           NotFound, ReadOnly, Volume, check_name)

MB = 1 << 20
GB = 1 << 30


class Base(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = t.name
        self.ios = []
        self.addCleanup(lambda: [io.close() for io in self.ios])

    def path(self, name):
        return os.path.join(self.tmp, name)

    def io(self, name="v.img", size=None, writable=True):
        if size is not None:
            with open(self.path(name), "wb") as f:
                f.truncate(size)
        io = BlockIO(self.path(name), writable)
        self.ios.append(io)
        return io

    def vol(self, size=64 * MB, cluster=None, name="v.img"):
        io = self.io(name, size)
        Volume.format(io, 0, size, cluster)
        return Volume(io, 0, size)

    def again(self, v):
        """The same volume as a fresh reader of the disk would see it."""
        return Volume(v._io, v.offset, v.size)

    def ok(self, v):
        f = self.again(v)
        self.assertEqual(f.check(), [])
        self.assertEqual(f.free_bytes, v.free_bytes)
        return f

    def local(self, name, data):
        p = self.path(name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        return p

    def slot(self, v, path):
        """Disk offset of a dirent."""
        d, slot, _ = v._find(path)
        return next(v._segments(d.chain, slot * 64, 64))[0]


class RoundTrip(Base):
    def exercise(self, size, cluster, width):
        v = self.vol(size, cluster)
        self.assertEqual(v._width, width)
        start = v.free_bytes
        self.assertEqual(start, (v.total_clusters - 1) * v.cluster_size)
        rnd, model = random.Random(5), {}
        v.mkdir("/a")
        v.mkdir("/a/b")
        for step in range(400):
            name = f"/a/b/f{rnd.randrange(12)}"
            op = rnd.randrange(6)
            if name not in model:
                v.create(name)
                model[name] = b""
            cur = model[name]
            if op < 3:
                off = rnd.randrange(len(cur) + 3 * v.cluster_size)
                data = rnd.randbytes(rnd.randrange(1, 4 * v.cluster_size))
                self.assertEqual(v.write_at(name, off, data), len(data))
                cur = cur.ljust(off, b"\0")
                model[name] = cur[:off] + data + cur[off + len(data):]
            elif op == 3:
                n = rnd.randrange(len(cur) + v.cluster_size)
                v.truncate(name, n)
                model[name] = cur[:n].ljust(n, b"\0")
            elif op == 4:
                v.remove(name)
                del model[name]
            else:
                off = rnd.randrange(len(cur) + 10)
                self.assertEqual(v.read(name, off, 5000), cur[off:off + 5000])
        f = self.ok(v)
        self.assertEqual({e.path for e in f.listdir("/a/b")}, set(model))
        for k, data in model.items():
            self.assertEqual(f.read(k), data)
            self.assertEqual(f.stat(k).size, len(data))
        v.remove("/a", recursive=True)
        self.assertEqual(v.free_bytes, start)
        self.ok(v)

    def test_fat16(self):
        self.exercise(64 * MB, 16384, 2)

    def test_fat32(self):
        self.exercise(64 * MB, 512, 4)

    def test_trees(self):
        v = self.vol()
        files = {"t/one.bin": os.urandom(100_000), "t/empty": b"", "t/sub/deep/x": b"x" * 16384}
        for k, data in files.items():
            self.local(k, data)
        os.makedirs(self.path("t/hollow"))
        os.utime(self.path("t/one.bin"), (1_200_000_000,) * 2)
        seen = []
        v.inject(self.path("t"), "/T", progress=lambda *a: seen.append(a))
        self.assertEqual(seen[-1][0], seen[-1][1])
        f = self.ok(v)
        self.assertEqual(f.stat("/T/empty").first_cluster, 0)
        self.assertEqual(f.stat("/t/ONE.bin").modified, datetime.fromtimestamp(1_200_000_000))
        self.assertEqual([p for p, _, _ in f.walk("/T")], ["/T", "/T/hollow", "/T/sub", "/T/sub/deep"])
        f.extract("/T", self.path("out"))
        for k, data in files.items():
            with open(self.path("out" + k[1:]), "rb") as g:
                self.assertEqual(g.read(), data)
        self.assertTrue(os.path.isdir(self.path("out/hollow")))
        self.assertEqual(os.stat(self.path("out/one.bin")).st_mtime, 1_200_000_000)
        with self.assertRaises(Exists):
            v.inject(self.path("t"), "/T")
        v.inject(self.path("t"), "/T", overwrite=True)
        self.ok(v)

    def test_attributes_and_times(self):
        v = self.vol()
        v.mkdir("/d")
        v.set_attr("/d", 0x02)
        self.assertEqual(v.stat("/d").attr, 0x12)
        when = datetime(2004, 11, 9, 13, 37, 42)
        v.set_times("/d", modified=when)
        e = self.again(v).stat("/d")
        self.assertEqual(e.modified, when)
        self.assertNotEqual(e.created, when)
        v._io.pwrite(self.slot(v, "/d") + 52, b"\xff" * 12)
        self.assertIsNone(self.again(v).stat("/d").modified)


class Directories(Base):
    def test_exactly_full_cluster(self):
        v = self.vol(4 * MB, 512)
        v.mkdir("/d")
        for i in range(8):
            v.create(f"/d/f{i}")
        f = self.ok(v)
        self.assertEqual(f._load_dir(f.stat("/d").first_cluster).chain.n, 1)
        self.assertEqual(len(f.listdir("/d")), 8)
        f.create("/d/f8")
        g = self.ok(f)
        self.assertEqual(len(g.listdir("/d")), 9)
        self.assertEqual(g._load_dir(g.stat("/d").first_cluster).chain.n, 2)
        g.remove("/d/f3")
        g.create("/d/new")  # takes the freed slot
        self.assertEqual([e.name for e in self.ok(g).listdir("/d")][3], "new")

    def test_garbage_after_end_marker(self):
        v = self.vol()
        v.create("/a")
        o = self.slot(v, "/a")
        v._io.pwrite(o + 64, b"\0" * 64 + b"\x04\x20junk" * 100)
        f = self.again(v)
        f.create("/b")
        self.assertEqual([e.name for e in self.again(f).listdir()], ["a", "b"])

    def test_rename(self):
        v = self.vol()
        for d in ("/a", "/a/b", "/c"):
            v.mkdir(d)
        v.create("/a/f")
        v.write_at("/a/f", 0, b"hello")
        v.rename("/a/f", "/c/g")
        self.assertEqual(v.read("/c/g"), b"hello")
        self.assertFalse(v.exists("/a/f"))
        v.rename("/c/g", "/c/G")
        self.assertEqual(v.stat("/c/g").name, "G")
        for dst in ("/a/b/x", "/A/x", "/a/b/a"):
            with self.assertRaises(FatxError):
                v.rename("/a", dst)
        v.create("/a/z")
        with self.assertRaises(Exists):
            v.rename("/a/z", "/C/g")
        with self.assertRaises(NotFound):
            v.rename("/a/z", "/nope/z")
        with self.assertRaises(FatxError):
            v.rename("/", "/q")
        v.rename("/a", "/c/moved")
        self.assertEqual({e.name for e in self.ok(v).listdir("/c/moved")}, {"b", "z"})

    def test_case_and_errors(self):
        v = self.vol()
        v.mkdir("/UData")
        self.assertEqual(v.stat("/udata").name, "UData")
        with self.assertRaises(Exists):
            v.mkdir("/UDATA")
        v.create("/udata/F")
        self.assertEqual(v.stat("//UDATA/f/").path, "/UData/F")
        with self.assertRaises(NotEmpty):
            v.remove("/UData")
        for bad in ("", "a" * 43, "a/b", "a:b", "a\\b", "é", "\n", "..", ".", "a?", "x\x7f"):
            with self.assertRaises(BadName):
                check_name(bad)
        check_name("a" * 42)
        with self.assertRaises(BadName):
            v.stat("/UData/../x")
        with self.assertRaises(NotFound):
            v.stat("/UData/F/x")
        with self.assertRaises(FatxError):
            v.read("/UData")
        with self.assertRaises(FatxError):
            v.write_at("/UData/F", 0xFFFFFFFF, b"x")


class Space(Base):
    def test_no_space_rolls_back(self):
        v = self.vol(2 * MB)
        v.create("/f")
        v.write_at("/f", 0, b"a" * 20000)
        free = v.free_bytes
        with self.assertRaises(NoSpace):
            v.write_at("/f", 0, bytes(3 * MB))
        self.assertEqual(self.ok(v).read("/f"), b"a" * 20000)
        big = self.local("big", bytes(3 * MB))
        self.local("t/a", bytes(MB))
        self.local("t/b", bytes(MB + 1))
        for src in (big, self.path("t")):
            with self.assertRaises(NoSpace):
                v.inject(src, "/n")
            self.assertFalse(v.exists("/n"))
        self.assertEqual(self.ok(v).free_bytes, free)
        v.inject(self.local("fit", os.urandom(free)), "/fit")
        self.assertEqual(self.ok(v).free_bytes, 0)
        with self.assertRaises(NoSpace):
            v.mkdir("/d")

    def test_directory_cannot_grow_when_full(self):
        v = self.vol(MB, 512)
        for i in range(8):
            v.create(f"/f{i}")
        v.write_at("/f0", 0, bytes(v.free_bytes - 512))
        with self.assertRaises(NoSpace):
            v.inject(self.local("one", b"1"), "/new")
        self.assertEqual(self.ok(v).free_bytes, 512)

    def test_overwrite(self):
        v = self.vol(MB)
        old, new = os.urandom(300_000), os.urandom(400_000)
        v.inject(self.local("o", old), "/f")
        with self.assertRaises(Exists):
            v.inject(self.local("n", new), "/f")
        v.inject(self.path("n"), "/F", overwrite=True)
        f = self.ok(v)
        self.assertEqual(f.read("/f"), new)
        with self.assertRaises(NoSpace):  # the old copy stays until the new one is complete
            f.inject(self.local("huge", bytes(700_000)), "/f", overwrite=True)
        self.assertEqual(self.ok(f).read("/f"), new)

    def test_cancel(self):
        v = self.vol()
        free = v.free_bytes
        self.local("t/a", bytes(9 * MB))
        self.local("t/b", bytes(9 * MB))
        n = []
        with self.assertRaises(Cancelled):
            v.inject(self.path("t"), "/t", progress=lambda *a: n.append(a), cancel=lambda: len(n) > 3)
        self.assertFalse(v.exists("/t"))
        self.assertEqual(self.ok(v).free_bytes, free)
        v.inject(self.path("t/a"), "/a")
        with self.assertRaises(Cancelled):
            v.extract("/a", self.path("out"), cancel=lambda: True)
        self.assertEqual(sorted(os.listdir(self.tmp)), ["t", "v.img"])

    def test_write_failure_rolls_back(self):
        v = self.vol()
        v.create("/f")
        v.write_at("/f", 0, b"z" * 40000)
        real, v._io.pwrite = v._io.pwrite, lambda *a: (_ for _ in ()).throw(FatxError("boom"))
        for act in (lambda: v.write_at("/f", 40000, bytes(99999)), lambda: v.mkdir("/d"),
                    lambda: v.create("/c")):
            with self.assertRaisesRegex(FatxError, "boom"):
                act()
        v._io.pwrite = real
        v.flush()
        f = self.ok(v)
        self.assertEqual(f.read("/f"), b"z" * 40000)
        self.assertEqual(len(f.listdir()), 1)

    def test_links_and_bad_local_names(self):
        v = self.vol()
        self.local("secret", b"s")
        self.local("t/real", b"r")
        os.symlink(self.path("secret"), self.path("t/out"))
        os.symlink("real", self.path("t/in"))
        os.symlink("..", self.path("t/up"))
        os.mkfifo(self.path("t/pipe"))
        v.inject(self.path("t"), "/t")
        self.assertEqual({e.name for e in v.listdir("/t")}, {"real", "in"})
        self.assertEqual(len(v.skipped), 3)
        self.local("u/ok", b"")
        self.local("u/bad:name", b"")
        self.local("w/Same", b"")
        self.local("w/same", b"")
        for d in "uw":
            with self.assertRaises(BadName):
                v.inject(self.path(d), "/x")
        self.assertFalse(v.exists("/x"))


class Damage(Base):
    def setUp(self):
        super().setUp()
        self.v = self.vol()
        for n in "abc":
            self.v.create(f"/{n}")
            self.v.write_at(f"/{n}", 0, n.encode() * 50000)  # 4 clusters each
        self.v.mkdir("/d")

    def link(self, cluster, to):
        self.v._io.pwrite(self.v.offset + 4096 + cluster * self.v._width, to.to_bytes(self.v._width, "little"))

    def damaged(self, expect):
        f = self.again(self.v)
        self.assertRegex("\n".join(f.check()), expect)
        return f

    def test_chains(self):
        first = self.v.stat("/a").first_cluster
        for to, text in ((first, "loops back"), (0, "free cluster"), (0xFFF7, "invalid cluster"),
                         (0xE000, "invalid cluster"), (0xFFFF, "size mismatch")):
            with self.subTest(text):
                self.link(first + 1, to)
                f = self.damaged(text)
                self.assertEqual(f.read("/a", 0, 32768), b"a" * 32768)
                with self.assertRaises(Corrupt):
                    f.read("/a")
                with self.assertRaises(Corrupt):
                    f.write_at("/a", 0, b"x")
                with self.assertRaisesRegex(Corrupt, "1 damaged"):
                    f.extract("/", self.path("out"))
                with open(self.path("out/b"), "rb") as g:
                    self.assertEqual(g.read(), b"b" * 50000)
                self.assertFalse(os.path.exists(self.path("out/a")))
        self.link(first + 1, first)
        f = self.again(self.v)
        f.remove("/a")
        self.assertEqual(self.damaged("2 orphaned").read("/b"), b"b" * 50000)

    def test_cross_link_and_orphans(self):
        a, b = (self.v.stat(p).first_cluster for p in ("/a", "/b"))
        self.link(a + 3, b)
        self.damaged("cross-linked")
        self.link(a + 3, 0xFFFF)
        self.link(3000, 0xFFFF)
        self.damaged("^1 orphaned")

    def test_directory_loops(self):
        o = self.slot(self.v, "/d")
        self.v._io.pwrite(o + 44, struct.pack("<I", 1))  # /d is now the root itself
        f = self.damaged("loops back")
        with self.assertRaises(Corrupt):
            list(f.walk())
        with self.assertRaisesRegex(Corrupt, "loops back"):
            f.extract("/", self.path("out"))
        f.remove("/d", recursive=True)
        self.assertEqual({e.name for e in f.listdir()}, set("abc"))
        self.assertEqual(self.again(f).read("/c"), b"c" * 50000)

    def test_directory_chain_loop_without_end(self):
        c = self.v.stat("/d").first_cluster
        dirent = b"\xe5" + b"\0" * 63
        self.v._io.pwrite(self.v._data + (c - 1) * 16384, dirent * 256)
        self.link(c, c)
        f = self.damaged("loops back")
        with self.assertRaises(Corrupt):
            f.listdir("/d")

    def test_malicious_names(self):
        for i, raw in enumerate((b"../../evil", b"..", b"/etc/x", b"a\0b", b"A", b"\xe9t\xe9")):
            if i > 3:
                self.v.create(f"/n{i}")
            o = self.slot(self.v, f"/{'abcd'[i]}" if i < 4 else f"/n{i}")
            self.v._io.pwrite(o, bytes([len(raw)]))
            self.v._io.pwrite(o + 2, raw)
        f = self.damaged("unsafe")
        names = [e.name for e in f.listdir()]
        self.assertEqual(names, [".._.._evil", "__", "_etc_x", "a_b", "A", "\xe9t\xe9"])
        f.extract("/", self.path("deep/er/out"))
        self.assertEqual(os.listdir(self.path("deep/er")), ["out"])
        self.assertEqual(sorted(os.listdir(self.path("deep/er/out"))), sorted(names))
        f.rename("/.._.._evil", "/fine")
        self.assertEqual(self.again(f).read("/fine"), b"a" * 50000)

    def test_duplicate_and_impossible_entries(self):
        self.v._io.pwrite(self.slot(self.v, "/b") + 2, b"A")
        self.v._io.pwrite(self.slot(self.v, "/c"), b"\x90")
        f = self.damaged("unreadable directory entries")
        self.assertEqual([e.name for e in f.listdir()], ["a", "A~1", "d"])
        self.assertEqual(f.read("/a~1"), b"b" * 50000)

    def test_truncated(self):
        self.v.flush()
        self.v._io.close()
        os.truncate(self.path("v.img"), self.v._data + 3 * 16384)
        io = self.io()
        f = Volume(io, 0, 64 * MB)
        self.assertTrue(f.read_only)
        self.assertEqual(f.read("/a", 0, 16384), b"a" * 16384)
        with self.assertRaises(FatxError):
            f.read("/a")
        with self.assertRaises(ReadOnly):
            f.create("/x")
        self.assertIn("incomplete", f.check()[0])

    def test_garbage_superblocks(self):
        io = self.v._io
        for spc, root in ((0, 1), (3, 1), (2048, 1), (32, 0), (32, 1 << 30)):
            io.pwrite(8, struct.pack("<II", spc, root))
            with self.assertRaises(Corrupt):
                Volume(io, 0, 64 * MB)
        for size in (0, 3, 512, 5000):
            with self.assertRaises(Corrupt):
                Volume(self.io(f"s{size}", size), 0, size)

    def test_fuzz(self):
        """Random damage may raise FatxError but nothing else, and never hangs."""
        rnd = random.Random(9)
        self.v.create("/d/x")
        spans = [(4096, 64), (self.v._data, 512), (self.slot(self.v, "/d/x"), 128)]
        for _ in range(300):
            o, n = rnd.choice(spans)
            self.v._io.pwrite(o + rnd.randrange(n), rnd.randbytes(rnd.randrange(1, 5)))
            f = self.again(self.v)
            for act in (f.check, lambda: list(f.walk()), lambda: f.extract("/", self.path("fz")),
                        lambda: f.create(f"/r{rnd.randrange(99)}"),
                        lambda: f.remove(f.listdir()[0].path, recursive=True)):
                try:
                    act()
                except (FatxError, IndexError):
                    pass


class Io(Base):
    def test_bounds_lock_readonly(self):
        io = self.io(size=1000)
        for bad in (lambda: io.pread(999, 2), lambda: io.pread(-1, 1), lambda: io.pwrite(1000, b"x")):
            with self.assertRaises(FatxError):
                bad()
        with self.assertRaisesRegex(FatxError, "in use"):
            BlockIO(io.path)
        io.close()
        with self.assertRaises(FatxError):
            io.pread(0, 1)
        a, b = self.io(writable=False), self.io(writable=False)
        self.assertEqual(a.pread(0, 1), b.pread(0, 1))
        with self.assertRaises(ReadOnly):
            a.pwrite(0, b"x")
        with self.assertRaises(FatxError):
            BlockIO(self.path("missing"))
        with self.assertRaises(FatxError):
            BlockIO(self.tmp)
        fd = os.open(io.path, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        with self.assertRaises(ReadOnly):
            BlockIO(fd, writable=True)

    def test_readonly_volume(self):
        v = self.vol()
        v.create("/f")
        v._io.close()
        v = Volume(self.io(writable=False), 0, 64 * MB)
        self.assertTrue(v.read_only)
        for act in (lambda: v.create("/x"), lambda: v.remove("/f"), lambda: v.write_at("/f", 0, b"x"),
                    lambda: v.set_attr("/f", 0), lambda: v.inject(self.tmp, "/t"),
                    lambda: v.rename("/f", "/g"), lambda: v.truncate("/f", 9), lambda: v.mkdir("/m")):
            with self.assertRaises(ReadOnly):
                act()
        v.flush()

    def test_threads(self):
        v = self.vol()
        errors = []

        def work(k):
            try:
                src = self.local(f"s{k}", bytes([k]) * 700_000)
                for i in range(5):
                    v.inject(src, f"/k{k}_{i}")
                    self.assertEqual(v.read(f"/k{k}_{i}"), bytes([k]) * 700_000)
                    if i % 2:
                        v.remove(f"/k{k}_{i}")
            except Exception as e:
                errors.append(e)
        ts = [threading.Thread(target=work, args=(k,)) for k in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errors, [])
        self.assertEqual(len(self.ok(v).listdir()), 18)


class Disks(Base):
    def make(self, size, **kw):
        create_image(self.path("d.img"), size, **kw)
        return self.open()

    def open(self, writable=True):
        d = Disk(self.io("d.img", writable=writable))
        self.addCleanup(d.close)
        return d

    def test_table_round_trip(self):
        d = self.make(60 * GB, f_size=20 * GB, g_size=30 * GB)
        self.assertTrue(d.has_table)
        self.assertEqual([p.letter for p in d.partitions], list("CEXYZFG"))
        self.assertTrue(all(p.formatted and p.from_table for p in d.partitions))
        f, g = d.partition("F"), d.partition("g:")
        self.assertEqual((f.offset, f.size, g.offset, g.size),
                         (0x1DD156000, 20 * GB, 0x1DD156000 + 20 * GB, 30 * GB))
        for letter, (o, s) in diskmod.FIXED.items():
            p = d.partition(letter)
            self.assertEqual((p.offset, p.size), (o, s))
            self.assertEqual(d.volume(letter).cluster_size, 16384)
        self.assertIs(d.volume("E"), d.volume("e"))
        self.assertEqual(d.io.pread(0x600, 4), b"BRFR")
        d.volume("G").mkdir("/Games")
        d.close()
        d = self.open(False)
        self.assertTrue(d.volume("G").exists("/games"))
        self.assertEqual(d.volume("E").check(), [])
        with self.assertRaises(ReadOnly):
            d.format_partition("E")
        with self.assertRaises(Exists):
            create_image(self.path("d.img"), 60 * GB)

    def test_no_table(self):
        d = self.make(200 * GB, write_table=False)
        self.assertFalse(d.has_table)
        f = d.partition("F")
        self.assertEqual(f.offset + f.size, 0x0FFFFFFF * 512)
        self.assertTrue(f.formatted)
        Volume.format(d.io, 0x0FFFFFFF * 512, 200 * GB - 0x0FFFFFFF * 512)
        d.close()
        d = self.open()
        self.assertEqual(d.volume("G").check(), [])
        d.format_disk(g_size=10 * GB)  # to a table; the stale G must not survive
        self.assertEqual(d.partition("G").size, 10 * GB)
        self.assertEqual(d.partition("F").size, 200 * GB - 0x1DD156000 - 10 * GB)
        with self.assertRaises(FatxError):
            d.format_disk(f_size=GB, write_table=False)
        with self.assertRaises(NoSpace):
            d.format_disk(f_size=150 * GB, g_size=150 * GB)

    def test_stock_size_and_refusals(self):
        d = self.make(0x1DD156000)
        self.assertEqual([p.letter for p in d.partitions], list("CEXYZ"))
        with self.assertRaises(FatxError):
            d.format_partition("C", 32768)
        with self.assertRaises(NotFound):
            d.volume("F")
        d.volume("C").create("/x")
        d.format_partition("C")
        self.assertEqual(d.volume("C").listdir(), [])
        with self.assertRaises(NoSpace):
            create_image(self.path("small"), GB)
        self.assertFalse(os.path.exists(self.path("small")))

    def test_2tb(self):
        t = time.monotonic()
        d = self.make(2 << 40)
        v = d.volume("F")
        self.assertEqual(v.cluster_size, 128 << 10)
        self.assertGreater(v.total_clusters, 16_000_000)
        v.inject(self.local("x", os.urandom(5 * MB)), "/x")
        self.assertEqual(v.check(), [])
        d.close()
        self.assertLess(os.stat(self.path("d.img")).st_blocks * 512, 64 * MB)
        self.assertLess(time.monotonic() - t, 60)

    def test_truncated_and_foreign_images(self):
        d = self.make(20 * GB)
        d.volume("C").mkdir("/keep")
        d.close()
        for size in (15 * GB, 0xABE80000 + 100 * MB, 0x8CA80000 + 2 * MB, 0x8CA80000 + 5, 0x80000, 600, 100, 0):
            os.truncate(self.path("d.img"), size)
            d = self.open(False)
            for p in d.partitions:
                self.assertLess(p.offset, size)
                if p.formatted and p.letter == "C":
                    self.assertTrue(d.volume("C").exists("/keep"))
            d.close()
        d = Disk(self.io("blank", 10 * GB))
        self.assertFalse(d.looks_like_xbox)
        self.assertFalse(any(p.formatted for p in d.partitions))
        with self.assertRaises(Corrupt):
            d.volume("E")

    def test_hostile_table(self):
        d = self.make(20 * GB)
        entry = struct.pack("<16sIIII", b"\xff" * 16, 0x80000000, 0x400, 0xFFFFFFFF, 0)
        d.io.pwrite(48, entry * 14)
        d.close()
        d = self.open()
        self.assertEqual(len(d.partitions), 1)  # overlapping entries dropped
        d.close()

    def test_lone_partition(self):
        self.vol(name="d.img").mkdir("/hi")
        self.ios[-1].close()
        d = self.open()
        self.assertEqual([p.letter for p in d.partitions], ["FATX"])
        self.assertTrue(d.volume("fatx").exists("/hi"))


class Speed(Base):
    def test_large_appends_are_linear(self):
        v = self.vol(4 * GB)
        v.create("/f")
        block, times = bytes(128 << 10), []
        for part in range(2):
            t = time.perf_counter()
            for i in range(1500):
                v.write_at("/f", (part * 1500 + i) * len(block), block)
            times.append(time.perf_counter() - t)
        self.assertLess(times[1], times[0] * 3 + 0.2)
        self.ok(v)


if __name__ == "__main__":
    unittest.main()
