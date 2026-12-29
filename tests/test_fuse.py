"""Mounts image files in a temp dir through the real libfuse3."""
import ctypes
import errno
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from greenbox import fusefs  # noqa: E402
from greenbox.blockio import BlockIO  # noqa: E402
from greenbox.disk import Disk, create_image  # noqa: E402
from greenbox.fatx import FatxError, ReadOnly  # noqa: E402

try:
    fusefs._load()
    READY = os.access("/dev/fuse", os.R_OK | os.W_OK) and shutil.which("fusermount3")
except FatxError:
    READY = False


class Layout(unittest.TestCase):
    def test_against_headers(self):
        if not shutil.which("gcc") or not os.path.exists("/usr/include/fuse3/fuse.h"):
            self.skipTest("needs gcc and the fuse3 headers")
        pairs = [(c, py, f) for c, py in (("struct stat", fusefs.Stat), ("struct statvfs", fusefs.Statvfs),
                                          ("struct fuse_file_info", fusefs.FileInfo),
                                          ("struct fuse_operations", fusefs.Operations))
                 for f, *_ in py._fields_ if not f.startswith("_") and f != "bits"]
        lines = "".join(f'printf("%zu\\n", offsetof({c}, {f}));' for c, _, f in pairs)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "o.c").write_text(
                "#define FUSE_USE_VERSION 31\n#include <fuse.h>\n#include <stdio.h>\n#include <stddef.h>\n"
                f"#include <sys/statvfs.h>\nint main(void){{{lines}"
                'printf("%zu %zu\\n", sizeof(struct stat), sizeof(struct statvfs));}')
            subprocess.run(["gcc", "-D_FILE_OFFSET_BITS=64", "-I/usr/include/fuse3", "-o", f"{tmp}/o",
                            f"{tmp}/o.c"], check=True)
            out = subprocess.run([f"{tmp}/o"], capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual([int(x) for x in out[:-2]], [getattr(py, f).offset for _, py, f in pairs])
        self.assertEqual([int(x) for x in out[-2:]],
                         [ctypes.sizeof(fusefs.Stat), ctypes.sizeof(fusefs.Statvfs)])

    def test_other_machines_are_refused(self):
        with mock.patch.object(fusefs.platform, "machine", return_value="aarch64"), \
                self.assertRaisesRegex(FatxError, "aarch64"):
            fusefs._load()


@unittest.skipUnless(READY, "needs libfuse3, fusermount3 and /dev/fuse")
class Mounted(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="greenbox-fuse-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.img, self.mnt = str(self.tmp / "d.img"), self.tmp / "mnt"
        self.mnt.mkdir()
        create_image(self.img, 9 << 30)

    def mount(self, write=False):
        disk = Disk(BlockIO(self.img, writable=write))
        self.addCleanup(disk.close)
        live = fusefs.mount(disk, self.mnt, foreground=False, read_only=not write)
        self.addCleanup(live._at_exit)
        return disk, live

    def error(self, code, fn, *args):
        with self.assertRaises(OSError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.errno, code, caught.exception)

    def test_read_only(self):
        with Disk(BlockIO(self.img, writable=True)) as d:
            v = d.volume("E")
            v.mkdir("/Dir")
            v.create("/Dir/f")
            v.write_at("/Dir/f", 0, b"x" * 50_000 + b"end")
        disk, live = self.mount()
        self.assertEqual(set(os.listdir(self.mnt)), {"C", "E", "F", "X", "Y", "Z"})
        f = self.mnt / "E" / "Dir" / "f"
        self.assertEqual(f.read_bytes(), b"x" * 50_000 + b"end")
        self.assertEqual((self.mnt / "e" / "dir" / "F").stat().st_size, 50_003)
        self.assertEqual(f.stat().st_uid, os.getuid())
        self.error(errno.ENOENT, os.stat, self.mnt / "E" / "nope")
        self.error(errno.ENOENT, os.stat, self.mnt / "Q")
        self.error(errno.ENOTDIR, os.listdir, f)
        self.error(errno.EROFS, os.mkdir, self.mnt / "E" / "new")
        self.error(errno.EROFS, os.unlink, f)
        with self.assertRaises(OSError):
            open(f, "r+b")
        space = os.statvfs(self.mnt / "E")
        self.assertEqual(space.f_bavail * space.f_frsize, disk.volume("E").free_bytes)
        self.assertEqual(space.f_namemax, 42)
        live.unmount()
        self.assertFalse(os.path.ismount(self.mnt))

    def test_write(self):
        disk, live = self.mount(write=True)
        e = self.mnt / "E"
        data = os.urandom(3_000_001)
        (e / "big").write_bytes(data)
        self.assertEqual((e / "big").read_bytes(), data)
        with open(e / "big", "r+b") as f:
            f.seek(1_000_000)
            f.write(b"patched")
            os.fsync(f.fileno())
        data = data[:1_000_000] + b"patched" + data[1_000_007:]
        with open(e / "big", "ab") as f:
            f.write(b"tail")
        data += b"tail"
        self.assertEqual((e / "big").read_bytes(), data)
        os.truncate(e / "big", 70_000)
        data = data[:70_000]
        self.assertEqual((e / "big").read_bytes(), data)
        (e / "sparse").touch()
        os.truncate(e / "sparse", 40_000)
        self.assertEqual((e / "sparse").read_bytes(), bytes(40_000))
        (e / "sparse").write_bytes(b"short")
        self.assertEqual((e / "sparse").read_bytes(), b"short")

        os.mkdir(e / "Dir")
        self.error(errno.EEXIST, os.mkdir, e / "dir")
        os.rename(e / "sparse", e / "Dir" / "moved")
        self.error(errno.ENOTEMPTY, os.rmdir, e / "Dir")
        self.error(errno.ENOTDIR, os.rmdir, e / "big")
        self.error(errno.EISDIR, os.unlink, e / "Dir")
        self.error(errno.EINVAL, os.rename, e / "Dir", e / "Dir" / "in")
        self.error(errno.EXDEV, os.rename, e / "big", self.mnt / "C" / "big")
        self.error(errno.EINVAL, os.mkdir, e / "a?b")
        self.error(errno.ENAMETOOLONG, os.mkdir, e / ("n" * 43))
        self.error(errno.EPERM, os.mkdir, self.mnt / "New")
        self.error(errno.EPERM, os.rmdir, self.mnt / "E")
        self.error(errno.EFBIG, os.truncate, e / "big", 1 << 32)

        os.utime(e / "big", (1_100_000_000, 1_200_000_000))
        info = os.stat(e / "big")
        self.assertEqual((info.st_atime, info.st_mtime), (1_100_000_000, 1_200_000_000))
        os.chmod(e / "big", 0o444)
        self.assertEqual(os.stat(e / "big").st_mode & 0o777, 0o444)
        os.chmod(e / "big", 0o644)

        (e / "new").write_bytes(b"replacement")
        os.replace(e / "new", e / "big")
        self.assertEqual((e / "big").read_bytes(), b"replacement")
        os.rename(e / "big", e / "BIG")
        self.assertEqual(sorted(os.listdir(e)), ["BIG", "Dir"])
        with open(e / "BIG", "rb") as f:
            os.unlink(e / "BIG")
            self.assertEqual(f.read(), b"replacement")
        os.unlink(e / "Dir" / "moved")
        os.rmdir(e / "Dir")
        self.assertEqual(os.listdir(e), [])
        shutil.copytree(ROOT / "greenbox", e / "tree", ignore=shutil.ignore_patterns("__pycache__"))
        live.unmount()
        disk.close()
        with Disk(BlockIO(self.img)) as d:
            self.assertEqual(d.volume("E").check(), [])
            self.assertEqual(d.volume("E").read("/tree/fusefs.py"), Path(fusefs.__file__).read_bytes())

    def test_full(self):
        disk, live = self.mount(write=True)
        with mock.patch.object(disk.volume("C"), "write_at", side_effect=fusefs.NoSpace("full")):
            with open(self.mnt / "C" / "f", "wb", buffering=0) as f:
                self.error(errno.ENOSPC, f.write, b"x")
        live.unmount()

    def test_refusals(self):
        with Disk(BlockIO(self.img)) as disk:
            with self.assertRaises(ReadOnly):
                fusefs.mount(disk, self.mnt, foreground=False, read_only=False)
            with self.assertRaises(FatxError):
                fusefs.mount(disk, self.tmp / "none", foreground=False)
            with self.assertRaises(FatxError):
                fusefs.mount(disk, self.tmp, foreground=False)
        self.assertFalse(os.path.ismount(self.mnt))

    def test_command(self):
        for how in ("fusermount3", signal.SIGINT, signal.SIGTERM):
            with self.subTest(how):
                proc = subprocess.Popen([sys.executable, "-m", "greenbox", "mount", self.img, self.mnt],
                                        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    end = time.time() + 15
                    while not os.path.ismount(self.mnt) and time.time() < end and proc.poll() is None:
                        time.sleep(0.05)
                    self.assertTrue(os.path.ismount(self.mnt))
                    self.assertIn("E", os.listdir(self.mnt))
                    if how == "fusermount3":
                        subprocess.run(["fusermount3", "-u", self.mnt], check=True)
                    else:
                        proc.send_signal(how)
                    _, err = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, 0, err)
                    self.assertFalse(os.path.ismount(self.mnt))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                    if os.path.ismount(self.mnt):
                        subprocess.run(["fusermount3", "-uz", self.mnt])


if __name__ == "__main__":
    unittest.main()
