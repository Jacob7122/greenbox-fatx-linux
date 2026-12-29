"""Building a disk from the user's files, on images only, with made-up .xbe headers."""
import contextlib
import io
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from greenbox import builder, cli, devices, formatting  # noqa: E402
from greenbox.blockio import BlockIO  # noqa: E402
from greenbox.disk import F_START, Disk, create_image  # noqa: E402
from greenbox.fatx import Cancelled, FatxError, Volume  # noqa: E402

SIZE = F_START + (64 << 20)
CHECKER = TMP = None


def setUpModule():
    global CHECKER, TMP
    TMP = tempfile.mkdtemp(prefix="greenboxbuild")
    CHECKER = os.path.join(TMP, "fatxcheck")
    subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-o", CHECKER,
                    str(ROOT / "tools" / "fatxcheck.c")], check=True)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def xbe(size=8192, **change):
    """A header with one section filling the rest of the file, and no program in it."""
    v = {"base": 0x10000, "headers": 0x1000, "image": 0x20000, "own": 0x178, "time": 0,
         "cert": 0x10178, "count": 1, "table": 0x10400, **change}
    data = bytearray(max(size, 0x1000))
    data[:4] = b"XBEH"
    struct.pack_into("<8I", data, 0x104, *(v[k] for k in ("base", "headers", "image", "own", "time",
                                                          "cert", "count", "table")))
    struct.pack_into("<5I", data, 0x400, 0, 0x11000, 0x1000, 0x1000, size - 0x1000)
    return bytes(data)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.kit = self.dir / "kit"
        self.write("c/evoxdash.xbe", xbe())
        self.write("c/XboxDash.XBE", xbe(9000))
        self.write("c/Audio/a.wav", b"a" * 70000)
        self.write("E/udata/1/save.bin", b"s" * 20000)
        self.write("E/empty", b"")
        self.write("f/Games/One/default.xbe", xbe(5 << 20))
        self.img = self.dir / "disk.img"
        with open(self.img, "wb") as f:
            f.truncate(SIZE)

    def write(self, rel, data):
        path = self.kit / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def disk(self, writable=True):
        d = Disk(BlockIO(str(self.img), writable=writable))
        self.addCleanup(d.close)
        return d

    def plan(self, sources=None, mode="modchip", preset=None, **kw):
        return builder.make_plan(SIZE, preset, builder.read_kit(self.kit) if sources is None else sources,
                                 mode, **kw)

    def zip(self, name, files):
        path = self.dir / name
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for rel, data in files.items():
                z.writestr(rel, data)
        return path

    def texts(self, checks, level=None):
        return "\n".join(c.text for c in checks if level in (None, c.level))

    def assert_blank(self):
        self.assertEqual(self.img.stat().st_blocks, 0)
        self.assertEqual(self.img.stat().st_size, SIZE)

    def assert_valid(self):
        r = subprocess.run([CHECKER, str(self.img)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout


class Kits(Base):
    def test_read_kit(self):
        (self.kit / "readme.txt").write_text("x")
        (self.kit / "Extra").mkdir()
        (self.kit / "G").symlink_to(self.dir)
        self.assertEqual(sorted(builder.read_kit(self.kit)), ["C", "E", "F"])
        self.assertEqual(builder.kit_leftovers(self.kit), ["Extra", "G", "readme.txt"])
        (self.kit / "C").mkdir()
        with self.assertRaisesRegex(FatxError, "two folders"):
            builder.read_kit(self.kit)
        for bad in (self.dir / "none", self.kit / "c"):
            with self.assertRaises(FatxError):
                builder.read_kit(bad)

    def test_checks(self):
        checks = builder.inspect(builder.read_kit(self.kit), "modchip")
        self.assertFalse(self.texts(checks, "stop") + self.texts(checks, "warn"))
        self.assertIn("evoxdash.xbe, XboxDash.XBE", self.texts(checks, "ok"))
        soft = self.texts(builder.inspect(builder.read_kit(self.kit), "softmod"), "warn")
        self.assertIn("fonts, xodash", soft)
        self.assertIn("own key", soft)
        self.assertNotIn("no usable xboxdash", soft)
        (self.kit / "c/XboxDash.XBE").unlink()
        soft = self.texts(builder.inspect(builder.read_kit(self.kit), "softmod"), "warn")
        self.assertIn("no usable xboxdash.xbe", soft)
        self.assertIn("E has no folder TDATA", self.texts(
            builder.inspect(builder.read_kit(self.kit), None, make_folders=False), "warn"))
        with self.assertRaises(FatxError):
            builder.inspect({}, "magic")

    def test_boot_names(self):
        for n in ("evoxdash.xbe", "XboxDash.XBE"):
            (self.kit / "c" / n).unlink()
        kit = builder.read_kit(self.kit)
        self.assertIn("no usable .xbe", self.texts(builder.inspect(kit), "warn"))
        self.assertIn("wrapper", self.texts(builder.inspect(kit), "warn"))
        self.write("c/mydash.xbe", xbe())
        self.assertIn("mydash.xbe, but none", self.texts(builder.inspect(kit), "warn"))

    def test_damaged_xbe(self):
        good = xbe()
        for name, data, why in (
                ("empty", b"", "no XBEH"), ("junk", b"MZ" + bytes(9000), "no XBEH"),
                ("stub", good[:200], "cut short"), ("noheaders", good[:0x800], "cut short"),
                ("cut", good[:-1], "cut short"), ("own", xbe(own=0x100), "header sizes"),
                ("image", xbe(image=0x10), "header sizes"), ("cert", xbe(cert=4), "damaged header"),
                ("count", xbe(count=0xFFFFFFFF), "damaged header"),
                ("table", xbe(table=0xFFFFFFF0), "damaged header")):
            with self.subTest(name):
                self.assertIn(why, builder._xbe_problem(data[:builder._HEAD], len(data)))
        self.assertIsNone(builder._xbe_problem(good, len(good)))
        self.write("c/evoxdash.xbe", good[:-1])
        for source in (self.kit / "c", self.zip("c.zip", {"EVOXDASH.xbe": good[:-1]})):
            checks = builder.inspect({"C": source}, "modchip")
            self.assertRegex(self.texts(checks, "warn"), "(?i)C:/evoxdash.xbe is cut short")
            self.assertNotRegex(self.texts(checks, "ok"), "(?i)evoxdash")

    def test_stops(self):
        self.write("E/" + "n" * 43, b"")
        self.assertIn("42 characters", self.texts(builder.inspect(builder.read_kit(self.kit)), "stop"))
        plan = self.plan()
        self.assertFalse(plan.can_build)
        with self.disk() as d, self.assertRaisesRegex(FatxError, "42 characters"):
            builder.build(d, plan)
        self.assert_blank()
        for sources, text in (({"Q": self.kit}, "no partition Q"), ({"C": self.dir / "none"}, "neither"),
                              ({"E": self.zip("e.zip", {"../x": b""})}, "safe relative")):
            self.assertIn(text, self.texts(self.plan(sources).checks, "stop"))
        with self.assertRaisesRegex(FatxError, "twice"):
            self.plan({"C": self.kit / "c", "c:": self.kit / "c"})
        self.assertIn("no partition F", self.texts(self.plan({"F": self.kit / "f"}, preset="stock").checks,
                                                   "stop"))

    def test_too_little_space(self):
        with open(self.write("c/big", b""), "wb") as f:
            f.truncate(600 << 20)
        self.assertIn("only holds", self.texts(builder.inspect(builder.read_kit(self.kit)), "stop"))
        (self.kit / "c/big").unlink()
        with open(self.write("f/big", b""), "wb") as f:
            f.truncate(60 << 20)
        self.assertFalse(self.texts(builder.inspect(builder.read_kit(self.kit)), "stop"))
        plan = self.plan()
        self.assertIn("partition F", self.texts(plan.checks, "stop"))
        with self.disk() as d, self.assertRaises(FatxError):
            builder.build(d, plan)
        self.assert_blank()

    def test_folders_count_towards_space(self):
        """A source that fits exactly must stop the plan, not fail after the erasing."""
        p = formatting.plan(SIZE, "f-only-no-table").partition("F")
        room = formatting._geometry(p.size, p.cluster_size)[2] * p.cluster_size
        shutil.rmtree(self.kit / "f")
        with open(self.write("f/big", b""), "wb") as f:
            f.truncate(room - p.cluster_size)
        self.assertTrue(self.plan(make_folders=False).can_build)
        self.assertFalse(self.plan().can_build)


class Builds(Base):
    def test_kit(self):
        seen = []
        plan = self.plan()
        self.assertTrue(plan.can_build)
        self.assertEqual((plan.files, plan.partitions[0].letter), (6, "C"))
        self.assertNotIn("E:/UDATA", plan.folders)
        with self.disk() as d:
            report = builder.build(d, plan, lambda *a: seen.append(a))
            self.assertEqual(report.problems, [])
            self.assertEqual((report.files, report.bytes), (6, plan.bytes))
            e = d.volume("E")
            self.assertEqual({x.name for x in e.listdir("/")}, {"udata", "empty", "TDATA", "Apps", "Games"})
            self.assertEqual(e.read("/UDATA/1/SAVE.BIN"), b"s" * 20000)
            self.assertEqual({x.name for x in d.volume("F").listdir("/")}, {"Games", "Apps"})
            self.assertIn("XboxDash.XBE", self.texts(report.checks, "ok"))
        done = [a[0] for a in seen]
        self.assertEqual(done, sorted(done))
        self.assertEqual({a[1] for a in seen}, {done[-1]})
        out = self.assert_valid()
        self.assertIn("/Games/One/default.xbe", out)
        with self.disk(False) as d:
            self.assertFalse(self.texts(builder.inspect_disk(d, "modchip"), "stop"))

    def test_zip_and_table(self):
        plan = self.plan({"C": self.zip("c.zip", {"xboxdash.xbe": xbe(), "fonts/f.xtf": b"f"}),
                          "g:": self.kit / "f"}, "softmod", "table-split", make_folders=False)
        with self.disk() as d:
            report = builder.build(d, plan)
            self.assertEqual((report.problems, report.files), ([], 3))
            self.assertEqual(d.volume("E").listdir("/"), [])
            self.assertTrue(d.volume("G").exists("/games/one/default.xbe"))
        self.assert_valid()

    def test_folder_clash(self):
        self.write("E/games", b"a file")
        plan = self.plan()
        self.assertNotIn("E:/Games", plan.folders)
        self.assertIn("E:/Games is a file", self.texts(plan.checks, "warn"))
        with self.disk() as d:
            self.assertEqual(builder.build(d, plan).problems, [])
            self.assertEqual(d.volume("E").read("/Games"), b"a file")
        self.assert_valid()

    def test_cancel(self):
        plan = self.plan()
        with self.disk() as d:
            with self.assertRaises(Cancelled):
                builder.build(d, plan, cancel=lambda: True)
        self.assert_blank()
        for word, text in (("One", "already erased"), ("evoxdash", "not all of them")):
            hits = []

            def progress(done, total, name, word=word, hits=hits):
                if word in name and (word == "One" or done > plan.bytes):
                    hits.append(name)
            with self.subTest(word), self.disk() as d:
                with self.assertRaisesRegex(Cancelled, text):
                    builder.build(d, plan, progress, lambda hits=hits: bool(hits))
            self.assert_valid()

    def test_source_changes(self):
        path = self.kit / "c/evoxdash.xbe"
        real = Volume._inject_file

        def run(act, when="after"):
            path.write_bytes(xbe())
            os.utime(path, (1e9, 1e9))
            plan = self.plan()

            def inject(vol, local, *a):
                hit = str(local) == str(path)
                if hit and when == "before":
                    act()
                real(vol, local, *a)
                if hit and when == "after":
                    act()
            with self.disk() as d, mock.patch.object(Volume, "_inject_file", inject):
                return builder.build(d, plan)

        other = xbe()[:-1] + b"!"
        r = run(lambda: path.write_bytes(other))
        self.assertEqual((len(r.problems), r.files), (1, 5))
        self.assertRegex(r.problems[0], "evoxdash.xbe: the source changed.*does not match")
        self.assertRegex(run(lambda: path.write_bytes(other), "before").problems[0], "matches it now")
        self.assertRegex(run(path.unlink).problems[0], "could not be verified.*changed")
        with self.assertRaisesRegex(FatxError, "changed while being copied.*already erased"):
            run(lambda: path.write_bytes(b"short"), "before")
        self.assert_valid()

    def test_file_appears_after_the_checks(self):
        plan, real = self.plan(), formatting._open_sources

        def late(*a):
            self.write("f/new", b"n")
            return real(*a)
        with self.disk() as d, mock.patch.object(formatting, "_open_sources", late):
            report = builder.build(d, plan)
        self.assertRegex("\n".join(report.problems), "F:/new: appeared")
        self.assert_valid()

    def test_verification_catches_a_flipped_byte(self):
        plan = self.plan()
        real = formatting.apply

        def apply(disk, *a, **k):
            out = real(disk, *a, **k)
            start = disk.partition("E").offset
            at = start + disk.io.pread(start, 8 << 20).index(b"s" * 20000) + 12345
            disk.io.pwrite(at, b"r")
            return out
        with self.disk() as d, mock.patch.object(formatting, "apply", apply):
            report = builder.build(d, plan)
        self.assertEqual(report.problems, ["E:/udata/1/save.bin: the copy differs from its source"])
        self.assertFalse(report.ok)
        self.assertEqual(report.files, 5)

    def test_image_inside_its_own_kit(self):
        self.img = self.kit / "f" / "disk.img"
        with open(self.img, "wb") as f:
            f.truncate(SIZE)
        self.assertIn("larger than 4 GB", self.texts(self.plan().checks, "stop"))
        self.assert_blank()

    def test_refusals(self):
        plan = self.plan()
        with self.disk(False) as d, self.assertRaisesRegex(FatxError, "read-only"):
            builder.build(d, plan)
        with self.disk() as d, self.assertRaisesRegex(FatxError, "another size"):
            builder.build(d, builder.make_plan(SIZE + 4096, None, {}, "modchip"))
        self.assert_blank()
        with self.disk(False) as d:
            self.assertIn("not a complete", self.texts(builder.inspect_disk(d), "stop"))
        with self.assertRaises(FatxError):
            builder.make_plan(1 << 30, None, {}, "modchip")
        with self.assertRaises(FatxError):
            builder.make_plan(SIZE, None, {}, None)
        self.assertEqual(builder.make_plan(F_START, None, {}, "modchip").layout.preset, "stock")


class CommandLine(Base):
    def run_cli(self, *args, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)):
            code = cli.main([str(a) for a in args])
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_and_build(self):
        base = ("build", self.img, "--mode", "modchip", "--kit", self.kit)
        code, out, err = self.run_cli(*base, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("nothing was written", out)
        self.assertEqual(self.run_cli(*base, stdin="no\n")[0], 1)
        self.assertEqual(self.run_cli("build", self.img, "--kit", self.kit)[0], 1)
        self.assert_blank()
        z = self.zip("e.zip", {"TDATA/x": b"1"})
        code, out, err = self.run_cli(*base, "--from", f"E={z}", "--g-size", "16M", stdin="disk.img\n")
        self.assertEqual(code, 0, err)
        self.assertIn("5 files", out)
        self.assertIn("V\tG\t", self.assert_valid())
        code, out, _ = self.run_cli("build", "--check", self.img, "--mode", "softmod")
        self.assertEqual(code, 0)
        self.assertIn("evoxdash.xbe", out)

    def test_check(self):
        self.assertEqual(self.run_cli("build", "--check", self.kit)[0], 0)
        self.assertEqual(self.run_cli("build", "--check", "--from", f"C={self.kit / 'c'}")[0], 0)
        self.assertEqual(self.run_cli("build", "--check", self.img)[0], 1)
        for bad in ([], [self.kit, "--kit", self.kit], [self.kit, "--dry-run"], ["--from", "x"]):
            self.assertEqual(self.run_cli("build", "--check", *bad)[0], 1)
        self.write("E/bad?name", b"")
        self.assertEqual(self.run_cli("build", "--check", self.kit)[0], 1)
        self.assert_blank()

    def test_devices_use_the_guards_and_need_typing(self):
        real = os.stat

        def fake(path, *a, **k):
            if path == "/dev/sdq":
                return mock.Mock(st_mode=0o060660)
            return real(path, *a, **k)
        base = ("build", "/dev/sdq", "--mode", "modchip", "--kit", self.kit, "--yes")
        with mock.patch.object(cli.os, "stat", fake), \
                mock.patch.object(devices, "open_device", side_effect=FatxError("contains PC data")) as op:
            code, _, err = self.run_cli(*base)
            self.assertEqual(code, 1)
            self.assertIn("PC data", err)
            op.assert_called_once_with("/dev/sdq", True, allow_foreign=False)
            op.side_effect = lambda *a, **k: BlockIO(str(self.img), writable=True)
            self.assertEqual(self.run_cli(*base)[0], 1)
            self.assert_blank()
            code, _, err = self.run_cli(*base, stdin="sdq\n")
            self.assertEqual(code, 0, err)
        self.assert_valid()


if __name__ == "__main__":
    unittest.main()
