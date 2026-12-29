"""Mounting a disk as a folder: a small ctypes binding to libfuse3.

Each partition is a top-level folder. Only x86_64 Linux is supported because
the structures below are laid out by hand for that ABI.
"""
from __future__ import annotations

import atexit
import ctypes
import errno
import os
import platform
import signal
import stat
import subprocess
import sys
import threading
import time
from ctypes import (CFUNCTYPE, POINTER, Structure, byref, c_char_p, c_int, c_int32, c_int64,
                    c_long, c_size_t, c_uint, c_uint32, c_uint64, c_ulong, c_void_p)
from datetime import datetime

from .fatx import (BadName, Corrupt, Exists, FatxError, NoSpace, NotEmpty, NotFound,
                   ReadOnly)

ATTR_READONLY = 0x01
MAX_FILE = 0xFFFFFFFF
NAME_MAX = 42
RENAME_NOREPLACE = 1
UTIME_NOW, UTIME_OMIT = (1 << 30) - 1, (1 << 30) - 2


class Timespec(Structure):
    _fields_ = [("tv_sec", c_long), ("tv_nsec", c_long)]


class Stat(Structure):  # struct stat, x86_64: 144 bytes
    _fields_ = [("st_dev", c_ulong), ("st_ino", c_ulong), ("st_nlink", c_ulong),
                ("st_mode", c_uint), ("st_uid", c_uint), ("st_gid", c_uint), ("_pad0", c_int),
                ("st_rdev", c_ulong), ("st_size", c_long), ("st_blksize", c_long),
                ("st_blocks", c_long), ("st_atim", Timespec), ("st_mtim", Timespec),
                ("st_ctim", Timespec), ("_reserved", c_long * 3)]


class Statvfs(Structure):  # 112 bytes
    _fields_ = [("f_bsize", c_ulong), ("f_frsize", c_ulong), ("f_blocks", c_ulong),
                ("f_bfree", c_ulong), ("f_bavail", c_ulong), ("f_files", c_ulong),
                ("f_ffree", c_ulong), ("f_favail", c_ulong), ("f_fsid", c_ulong),
                ("f_flag", c_ulong), ("f_namemax", c_ulong), ("_spare", c_int * 6)]


class FileInfo(Structure):
    """struct fuse_file_info. Everything up to poll_events sits at the same
    offset in .so.3 and .so.4; the bit order differs, so the bits are unused."""
    _fields_ = [("flags", c_int32), ("bits", c_uint32), ("_pad", c_uint32 * 2),
                ("fh", c_uint64), ("lock_owner", c_uint64), ("poll_events", c_uint32)]


class Args(Structure):
    _fields_ = [("argc", c_int), ("argv", POINTER(c_char_p)), ("allocated", c_int)]


class Version(Structure):
    _fields_ = [("major", c_uint32), ("minor", c_uint32), ("hotfix", c_uint32),
                ("padding", c_uint32)]


_FI = POINTER(FileInfo)
Filler = CFUNCTYPE(c_int, c_void_p, c_char_p, POINTER(Stat), c_int64, c_int)
_P = c_char_p
_SIGNATURES = {
    "getattr": (_P, POINTER(Stat), _FI),
    "mkdir": (_P, c_uint),
    "unlink": (_P,),
    "rmdir": (_P,),
    "rename": (_P, _P, c_uint),
    "chmod": (_P, c_uint, _FI),
    "chown": (_P, c_uint, c_uint, _FI),
    "truncate": (_P, c_int64, _FI),
    "open": (_P, _FI),
    "read": (_P, c_void_p, c_size_t, c_int64, _FI),
    "write": (_P, c_void_p, c_size_t, c_int64, _FI),
    "statfs": (_P, POINTER(Statvfs)),
    "flush": (_P, _FI),
    "fsync": (_P, c_int, _FI),
    "readdir": (_P, c_void_p, Filler, c_int64, _FI, c_int),
    "fsyncdir": (_P, c_int, _FI),
    "create": (_P, c_uint, _FI),
    "utimens": (_P, POINTER(Timespec), _FI),
}
# Order of struct fuse_operations up to lseek; statx (3.18) comes after and is
# covered by passing the size of this shorter structure.
_ORDER = """getattr readlink mknod mkdir unlink rmdir symlink rename link chmod chown truncate
open read write statfs flush release fsync setxattr getxattr listxattr removexattr opendir
readdir releasedir fsyncdir init destroy access create lock utimens bmap ioctl poll write_buf
read_buf flock fallocate copy_file_range lseek""".split()
_TYPES = {name: CFUNCTYPE(c_int, *sig) for name, sig in _SIGNATURES.items()}


class Operations(Structure):
    _fields_ = [(name, _TYPES.get(name, c_void_p)) for name in _ORDER]


def _load():
    if (sys.platform != "linux" or platform.machine().lower() not in ("x86_64", "amd64")
            or ctypes.sizeof(c_void_p) != 8):
        raise FatxError(f"mounting works only on 64-bit x86 Linux, not {platform.machine()}")
    for name in ("libfuse3.so.4", "libfuse3.so.3"):
        try:
            lib = ctypes.CDLL(name)
            break
        except OSError:
            continue
    else:
        raise FatxError("mounting needs libfuse3 (package fuse3), which is not installed")
    head = [POINTER(Args), POINTER(Operations), c_size_t]
    # .so.4 has no default version of fuse_new, only the versioned entry point.
    if hasattr(lib, "_fuse_new_31"):
        call = lib._fuse_new_31
        call.argtypes = head + [POINTER(Version), c_void_p]
        version = Version(3, 17, 0, 0)
        new = lambda a, o, n: call(a, o, n, byref(version), None)  # noqa: E731
    else:
        call = lib.fuse_new
        call.argtypes = head + [c_void_p]
        new = lambda a, o, n: call(a, o, n, None)  # noqa: E731
    call.restype = c_void_p
    for fn, args, res in (("fuse_mount", [c_void_p, c_char_p], c_int),
                          ("fuse_unmount", [c_void_p], None),
                          ("fuse_destroy", [c_void_p], None),
                          ("fuse_loop", [c_void_p], c_int),
                          ("fuse_get_session", [c_void_p], c_void_p),
                          ("fuse_set_signal_handlers", [c_void_p], c_int),
                          ("fuse_remove_signal_handlers", [c_void_p], None)):
        getattr(lib, fn).argtypes = args
        getattr(lib, fn).restype = res
    return lib, new


def errno_for(exc: BaseException) -> int:
    for kind, code in ((NotFound, errno.ENOENT), (Exists, errno.EEXIST),
                       (NoSpace, errno.ENOSPC), (BadName, errno.EINVAL),
                       (ReadOnly, errno.EROFS), (NotEmpty, errno.ENOTEMPTY),
                       (Corrupt, errno.EIO)):
        if isinstance(exc, kind):
            return code
    if isinstance(exc, OSError) and exc.errno:
        return exc.errno
    return errno.EIO


def _err(code: int):
    raise OSError(code, os.strerror(code))


class Filesystem:
    """The operations, in plain Python terms; errors are raised."""

    def __init__(self, disk, read_only: bool = True):
        self.disk = disk
        self.read_only = read_only
        self.started = time.time()
        self.uid, self.gid = os.getuid(), os.getgid()
        self.letters = {p.letter.upper(): p.letter for p in disk.partitions if p.formatted}

    # paths
    def split(self, path: str):
        """(volume, path inside it); the volume is None for the root."""
        first, _, rest = path.strip("/").partition("/")
        if not first:
            return None, "/"
        letter = self.letters.get(first.upper())
        if letter is None:
            _err(errno.ENOENT)
        if any(len(os.fsencode(part)) > NAME_MAX for part in rest.split("/")):
            _err(errno.ENAMETOOLONG)
        return self.disk.volume(letter), "/" + rest

    def lookup(self, path: str):
        vol, inner = self.split(path)
        if vol is None or inner == "/":
            return vol, inner, None
        try:
            return vol, inner, vol.stat(inner)
        except BadName:
            _err(errno.ENOENT)

    def target(self, path: str):
        """A path about to be changed: never the root or a partition folder."""
        if self.read_only:
            _err(errno.EROFS)
        try:
            vol, inner = self.split(path)
        except FileNotFoundError:
            if "/" in path.strip("/"):
                raise
            _err(errno.EPERM)
        if vol is None or inner == "/":
            _err(errno.EPERM)
        return vol, inner

    # reading
    def getattr(self, path, st):
        vol, _, entry = self.lookup(path)
        self.fill(st, vol, entry)

    def fill(self, st, vol, entry):
        is_dir = entry is None or entry.is_dir
        locked = self.read_only or (entry is not None and entry.attr & ATTR_READONLY)
        st.st_mode = (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
        if locked and (self.read_only or not is_dir):
            st.st_mode &= ~0o222
        st.st_nlink = 2 if is_dir else 1
        st.st_uid, st.st_gid = self.uid, self.gid
        cluster = vol.cluster_size if vol else 4096
        st.st_blksize = cluster
        size = 0 if is_dir else entry.size
        st.st_size = size
        st.st_blocks = -(-size // cluster) * (cluster // 512)
        for field, value in (("st_mtim", entry and entry.modified),
                             ("st_atim", entry and entry.accessed),
                             ("st_ctim", entry and entry.created)):
            getattr(st, field).tv_sec = self.seconds(value)

    def seconds(self, when) -> int:
        try:
            return int(when.timestamp()) if when else int(self.started)
        except (ValueError, OverflowError, OSError):
            return int(self.started)

    def names(self, path):
        vol, inner, entry = self.lookup(path)
        if vol is None:
            return list(self.letters.values())
        if entry is not None and not entry.is_dir:
            _err(errno.ENOTDIR)
        # A damaged disk can hold names that no Linux path can express.
        return [e.name for e in vol.listdir(inner)
                if e.name not in ("", ".", "..") and "/" not in e.name and "\0" not in e.name]

    def open(self, path, flags):
        vol, inner, entry = self.lookup(path)
        if entry is None or entry.is_dir:
            _err(errno.EISDIR)
        if flags & os.O_ACCMODE != os.O_RDONLY or flags & os.O_TRUNC:
            self.target(path)
            if flags & os.O_TRUNC and entry.size:
                vol.truncate(inner, 0)

    def read(self, path, size, offset) -> bytes:
        vol, inner, entry = self.lookup(path)
        if entry is None or entry.is_dir:
            _err(errno.EISDIR)
        size = min(size, entry.size - offset)
        return bytes(vol.read(inner, offset, size)) if size > 0 else b""

    def statfs(self, path, out):
        vol, _ = self.split(path)
        vols = [vol] if vol else [self.disk.volume(x) for x in self.letters.values()]
        unit = vol.cluster_size if vol else 4096
        out.f_bsize = out.f_frsize = unit
        out.f_blocks = sum(v.total_bytes for v in vols) // unit
        out.f_bfree = out.f_bavail = sum(v.free_bytes for v in vols) // unit
        out.f_namemax = NAME_MAX

    # writing
    def write(self, path, data, offset) -> int:
        vol, inner = self.target(path)
        if offset + len(data) > MAX_FILE:
            _err(errno.EFBIG)
        return vol.write_at(inner, offset, data)

    def create(self, path):
        vol, inner = self.target(path)
        vol.create(inner)

    def mkdir(self, path):
        vol, inner = self.target(path)
        vol.mkdir(inner)

    def truncate(self, path, size):
        vol, inner = self.target(path)
        if size > MAX_FILE:
            _err(errno.EFBIG)
        if vol.stat(inner).is_dir:
            _err(errno.EISDIR)
        vol.truncate(inner, size)

    def unlink(self, path):
        vol, inner = self.target(path)
        if vol.stat(inner).is_dir:
            _err(errno.EISDIR)
        vol.remove(inner)

    def rmdir(self, path):
        vol, inner = self.target(path)
        self.need_empty(vol, inner)
        vol.remove(inner)

    @staticmethod
    def need_empty(vol, inner):
        if not vol.stat(inner).is_dir:
            _err(errno.ENOTDIR)
        if vol.listdir(inner):
            _err(errno.ENOTEMPTY)

    def rename(self, src, dst, flags):
        if flags & ~RENAME_NOREPLACE:
            _err(errno.EINVAL)
        vol, a = self.target(src)
        vol2, b = self.target(dst)
        if vol is not vol2:
            _err(errno.EXDEV)
        entry = vol.stat(a)
        if a == b:
            return
        if entry.is_dir and b.lower().startswith(a.lower() + "/"):
            _err(errno.EINVAL)
        # Names ignore case, so "a" to "A" is the same file, not a replacement.
        if a.lower() == b.lower() or not vol.exists(b):
            vol.rename(a, b)
            return
        if flags & RENAME_NOREPLACE:
            _err(errno.EEXIST)
        if entry.is_dir:
            self.need_empty(vol, b)
        elif vol.stat(b).is_dir:
            _err(errno.EISDIR)
        # Replace: set the old file aside, so a failure can put it back.
        parent = b.rsplit("/", 1)[0]
        aside = next(p for n in range(100000)
                     if not vol.exists(p := f"{parent}/.greenbox-old-{n}"))
        vol.rename(b, aside)
        try:
            vol.rename(a, b)
        except BaseException:
            vol.rename(aside, b)
            raise
        vol.remove(aside)

    def chmod(self, path, mode):
        vol, inner = self.target(path)
        entry = vol.stat(inner)
        attr = entry.attr & ~ATTR_READONLY
        if not entry.is_dir and not mode & 0o200:
            attr |= ATTR_READONLY
        if attr != entry.attr:
            vol.set_attr(inner, attr)

    def chown(self, path, uid, gid):
        self.target(path)
        keep = 0xFFFFFFFF
        if uid not in (keep, self.uid) or gid not in (keep, self.gid):
            _err(errno.EPERM)

    def utimens(self, path, accessed, modified):
        vol, inner = self.target(path)
        vol.set_times(inner, modified=modified, accessed=accessed)

    def sync(self, path):
        if self.read_only:
            return
        vol, _ = self.split(path)
        for v in [vol] if vol else [self.disk.volume(x) for x in self.letters.values()]:
            v.flush()


def _when(ts) -> datetime | None:
    if ts.tv_nsec == UTIME_OMIT:
        return None
    if ts.tv_nsec == UTIME_NOW:
        return datetime.now().replace(microsecond=0)
    try:
        when = datetime.fromtimestamp(ts.tv_sec)
    except (ValueError, OverflowError, OSError):
        when = datetime(2000, 1, 1)
    # The on-disk date covers 2000 to 2127.
    return min(max(when, datetime(2000, 1, 1)), datetime(2127, 12, 31, 23, 59, 58))


def _operations(fs: Filesystem) -> Operations:
    text = os.fsdecode

    def readdir(path, buf, filler, _off, _fi, _flags):
        for name in [".", ".."] + fs.names(text(path)):
            if filler(buf, os.fsencode(name), None, 0, 0):
                break

    def read(path, buf, size, off, _fi):
        data = fs.read(text(path), size, off)
        ctypes.memmove(buf, data, len(data))
        return len(data)

    def utimens(path, tv, _fi):
        now = Timespec(0, UTIME_NOW)
        accessed, modified = (tv[0], tv[1]) if tv else (now, now)
        fs.utimens(text(path), _when(accessed), _when(modified))

    def statfs(path, out):
        ctypes.memset(out, 0, ctypes.sizeof(Statvfs))
        fs.statfs(text(path), out.contents)

    def getattr_(path, st, _fi):
        ctypes.memset(st, 0, ctypes.sizeof(Stat))
        fs.getattr(text(path), st.contents)

    table = {
        "getattr": getattr_, "readdir": readdir, "read": read, "utimens": utimens,
        "statfs": statfs,
        "open": lambda p, fi: fs.open(text(p), fi.contents.flags),
        "write": lambda p, buf, n, off, fi: fs.write(text(p), ctypes.string_at(buf, n), off),
        "create": lambda p, mode, fi: fs.create(text(p)),
        "mkdir": lambda p, mode: fs.mkdir(text(p)),
        "unlink": lambda p: fs.unlink(text(p)),
        "rmdir": lambda p: fs.rmdir(text(p)),
        "rename": lambda a, b, flags: fs.rename(text(a), text(b), flags),
        "chmod": lambda p, mode, fi: fs.chmod(text(p), mode),
        "chown": lambda p, uid, gid, fi: fs.chown(text(p), uid, gid),
        "truncate": lambda p, size, fi: fs.truncate(text(p), size),
        "flush": lambda p, fi: fs.sync(text(p)),
        "fsync": lambda p, data, fi: fs.sync(text(p)),
        "fsyncdir": lambda p, data, fi: fs.sync(text(p)),
    }

    def guard(fn):
        def call(*args):
            try:
                return fn(*args) or 0
            except BaseException as exc:  # nothing may escape into C
                return -errno_for(exc)
        return call

    return Operations(**{name: _TYPES[name](guard(fn)) for name, fn in table.items()})


class Mount:
    """A live mount. The caller keeps ownership of the disk and must not close
    it before the mount has ended."""

    def __init__(self, disk, mountpoint, read_only=True):
        self.mountpoint = os.path.abspath(os.fspath(mountpoint))
        self._lib, new = _load()
        if not os.path.isdir(self.mountpoint):
            raise FatxError(f"{mountpoint} is not a folder")
        if os.path.ismount(self.mountpoint) or os.listdir(self.mountpoint):
            raise FatxError(f"{mountpoint} is not empty")
        self.fs = Filesystem(disk, read_only)
        if not self.fs.letters:
            raise FatxError("there is no formatted partition to mount")
        if not read_only:
            for letter in self.fs.letters.values():
                if disk.volume(letter).read_only:
                    raise ReadOnly("the disk was opened read-only")
        self._ops = _operations(self.fs)
        self.error: str | None = None
        self._thread: threading.Thread | None = None
        # Differently-cased spellings are separate names to the kernel, so
        # nothing may be cached while the contents can change.
        keep = 60 if read_only else 0
        options = (f"fsname=greenbox,subtype=fatx,default_permissions,nosuid,nodev,noexec,"
                   f"attr_timeout={keep},entry_timeout={keep}" + (",ro" if read_only else ""))
        argv = (c_char_p * 4)(b"greenbox", b"-o", options.encode(), None)
        args = Args(3, argv, 0)
        self._fuse = new(byref(args), byref(self._ops), ctypes.sizeof(Operations))
        if not self._fuse:
            raise FatxError("libfuse refused to start")
        if self._lib.fuse_mount(self._fuse, os.fsencode(self.mountpoint)):
            self._lib.fuse_destroy(self._fuse)
            raise FatxError(f"could not mount on {mountpoint}; "
                            "is fusermount3 installed and the folder yours?")

    def _serve(self, signals: bool) -> None:
        lib, session, old = self._lib, None, {}
        try:
            if signals:
                # libfuse only takes over signals that have the default action.
                for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    old[sig] = signal.signal(sig, signal.SIG_DFL)
                session = lib.fuse_get_session(self._fuse)
                lib.fuse_set_signal_handlers(session)
            code = lib.fuse_loop(self._fuse)
            if code < 0:
                self.error = f"the mount stopped: {os.strerror(-code)}"
        finally:
            if session:
                lib.fuse_remove_signal_handlers(session)
            for sig, handler in old.items():
                signal.signal(sig, handler)
            lib.fuse_unmount(self._fuse)
            lib.fuse_destroy(self._fuse)
            self._fuse = None
            try:
                self.fs.sync("/")
            except (FatxError, OSError) as exc:
                self.error = f"could not finish writing: {exc}"

    @property
    def active(self) -> bool:
        return self._fuse is not None

    def _start(self) -> None:
        self._thread = threading.Thread(target=self._serve, args=(False,),
                                        name="greenbox-fuse", daemon=True)
        self._thread.start()
        atexit.register(self._at_exit)

    def _fusermount(self, *flags) -> str:
        try:
            done = subprocess.run(["fusermount3", *flags, "--", self.mountpoint],
                                  capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return str(exc)
        return "" if done.returncode == 0 else done.stderr.strip() or "fusermount3 failed"

    def unmount(self) -> None:
        """Unmount a background mount and wait until all data is written."""
        if self.active:
            problem = self._fusermount("-u")
            if problem and self.active:
                raise FatxError(f"could not unmount: {problem}")
        if self._thread:
            self._thread.join(60)
            if self._thread.is_alive():
                raise FatxError("the mount is still finishing; do not unplug the disk")
        atexit.unregister(self._at_exit)
        if self.error:
            raise FatxError(self.error)

    def _at_exit(self) -> None:
        if self.active:
            self._fusermount("-u", "-z")
            self._thread.join(10)


def mount(disk, mountpoint, foreground: bool = True, read_only: bool = True) -> Mount:
    """Mount disk on an empty folder.

    In the foreground this returns after the folder is unmounted (Ctrl+C or
    fusermount3 -u). Otherwise a thread serves it and the returned Mount has
    .active, .error and .unmount().
    """
    live = Mount(disk, mountpoint, read_only)
    if not foreground:
        live._start()
        return live
    live._serve(threading.current_thread() is threading.main_thread())
    if live.error:
        raise FatxError(live.error)
    return live
