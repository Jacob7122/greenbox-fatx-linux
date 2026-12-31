"""The FATX filesystem of the original Xbox."""
import functools
import os
import secrets
import stat as _stat
import struct
import threading
from array import array
from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime

from .blockio import BlockIO, FatxError, ReadOnly  # noqa: F401  (re-exported)


class NotFound(FatxError):
    pass


class Exists(FatxError):
    pass


class NoSpace(FatxError):
    pass


class BadName(FatxError):
    pass


class Corrupt(FatxError):
    pass


class Cancelled(FatxError):
    pass


class NotEmpty(FatxError):
    pass


ATTR_READONLY, ATTR_HIDDEN, ATTR_SYSTEM, ATTR_DIR, ATTR_ARCHIVE = 1, 2, 4, 0x10, 0x20
MAX_FILE = 0xFFFFFFFF
MAX_NAME = 42
_PAGE = 4096
_CHUNK = 4 << 20
_DIR_LIMIT = 64 << 20
_GIB = 1 << 30
_FORBIDDEN = set('<>=?:;"*+,/\\|')
_DIRENT = struct.Struct("<BB42sII6H")
_UNSAFE = {c: "_" for c in [*range(0x20), 0x2F, *range(0x7F, 0xA0)]}


@dataclass
class Entry:
    name: str
    path: str
    is_dir: bool
    size: int
    attr: int
    first_cluster: int
    modified: datetime | None = None
    created: datetime | None = None
    accessed: datetime | None = None


def check_name(name):
    """Raise BadName unless `name` may be stored on a FATX volume."""
    if not 1 <= len(name) <= MAX_NAME:
        raise BadName(f"{name!r}: names must be 1 to {MAX_NAME} characters long")
    if name in (".", "..") or any(not 0x20 <= ord(c) < 0x7F or c in _FORBIDDEN for c in name):
        raise BadName(f"{name!r} contains characters the Xbox does not allow")
    return name


def default_cluster_size(size):
    for limit, kib in ((256, 16), (512, 32), (1024, 64)):
        if size <= limit * _GIB:
            return kib << 10
    return 128 << 10


def _pack_time(dt):
    if dt is None:
        return 0, 0
    if dt.tzinfo:
        dt = dt.astimezone().replace(tzinfo=None)
    if dt.year < 2000:
        dt = datetime(2000, 1, 1)
    elif dt.year > 2127:
        dt = datetime(2127, 12, 31)
    return dt.hour << 11 | dt.minute << 5 | dt.second // 2, (dt.year - 2000) << 9 | dt.month << 5 | dt.day


def _unpack_time(t, d):
    try:
        return datetime(2000 + (d >> 9), d >> 5 & 15, d & 31, t >> 11, t >> 5 & 63, (t & 31) * 2)
    except ValueError:
        return None


def _geometry(size, bpc):
    """-> (bytes per FAT entry, FAT bytes, data clusters)"""
    entries = size // bpc + 1
    width = 2 if entries < 0xFFF0 else 4
    fat = -(-entries * width // _PAGE) * _PAGE
    return width, fat, max(0, (size - _PAGE - fat) // bpc)


def sector_size(io, offset, size):
    """Bytes per sector in a superblock's cluster size. Consoles count in 4096-byte sectors on memory
    units and USB sticks, which start at byte 0, and in 512-byte sectors on hard disks."""
    spc = struct.unpack("<I", io.pread(offset + 8, 4))[0]
    if offset or spc not in (1, 2, 4):
        return 512

    def has_root(unit):
        try:
            slot = io.pread(_PAGE + _geometry(size, spc * unit)[1], 64)
        except FatxError:
            return False
        n = slot[0]
        return slot == b"\xff" * 64 or n == 0xE5 or 1 <= n <= MAX_NAME and min(slot[2:2 + n]) >= 0x20

    # Also a partition with clusters of 2 KB or less, such as a unit made by Greenbox 0.3.0.
    return 512 if has_root(512) and not has_root(4096) else 4096


def _split(path):
    parts = [p for p in path.split("/") if p and p != "."]
    if ".." in parts:
        raise BadName("'..' is not allowed in paths")
    return parts


def _tick(cancel):
    if cancel and cancel():
        raise Cancelled("cancelled")


def plan_tree(root, skipped, cancel=None):
    """List a local tree for copying in -> (relative folders, [(local path, relative path, size)]).

    Checks every name; links leading out of the tree and special files go to `skipped`.
    """
    dirs, files, stack = [], [], [(root, "")]
    while stack:
        _tick(cancel)
        here, rel = stack.pop()
        names = set()
        with os.scandir(here) as it:
            items = sorted(it, key=lambda e: e.name)
        for e in items:
            path = e.path
            if e.is_symlink():
                path = os.path.realpath(path)
                if not (path.startswith(root.rstrip("/") + "/") and os.path.isfile(path)):
                    skipped.append(e.path)
                    continue
            st = os.stat(path, follow_symlinks=False)
            if not (_stat.S_ISREG(st.st_mode) or _stat.S_ISDIR(st.st_mode)):
                skipped.append(e.path)
                continue
            check_name(e.name)
            if e.name.lower() in names:
                raise BadName(f"{e.path}: another item differs only in upper/lower case")
            names.add(e.name.lower())
            sub = f"{rel}/{e.name}"
            if _stat.S_ISDIR(st.st_mode):
                dirs.append(sub)
                stack.append((path, sub))
            else:
                files.append((path, sub, st.st_size))
    return dirs, files


class _Chain:
    """Cluster chain as runs: file cluster starts[i] lives at runs[i] = (cluster, count)."""
    __slots__ = ("starts", "runs", "n", "problem")

    def __init__(self, runs=(), problem=None):
        self.starts, self.runs, self.n, self.problem = [], [], 0, problem
        self.extend(runs)

    def extend(self, runs):
        for c, k in runs:
            if self.runs and sum(self.runs[-1]) == c:
                self.runs[-1] = (self.runs[-1][0], self.runs[-1][1] + k)
            else:
                self.starts.append(self.n)
                self.runs.append((c, k))
            self.n += k

    def cut(self, n):
        """Keep n clusters; return the runs dropped."""
        dropped = []
        while self.n > n:
            s, (c, k) = self.starts.pop(), self.runs.pop()
            keep = max(0, n - s)
            if keep:
                self.starts.append(s)
                self.runs.append((c, keep))
            dropped.append((c + keep, k - keep))
            self.n = s + keep
        return dropped[::-1]

    @property
    def first(self):
        return self.runs[0][0] if self.runs else 0

    @property
    def last(self):
        return sum(self.runs[-1]) - 1


class _Dir:
    __slots__ = ("chain", "raw", "end", "names", "deleted", "bad")

    def __init__(self, chain, raw):
        self.chain, self.raw, self.end = chain, raw, len(raw) // 64
        self.names = {}     # lower-case name -> (name shown, slot)
        self.deleted = []   # reusable slots, lowest last
        self.bad = 0
        lens = raw[::64]
        for i, n in enumerate(lens):
            if n == 0xE5:
                self.deleted.append(i)
            elif n > MAX_NAME:
                self.bad += 1
            else:
                name = raw[i * 64 + 2:i * 64 + 2 + n].decode("latin-1").translate(_UNSAFE)
                if name in (".", ".."):
                    name = "_" * len(name)
                while name.lower() in self.names:
                    name = f"{name}~{i}"
                self.names[name.lower()] = (name, i)
        self.deleted.reverse()


def _locked(f):
    @functools.wraps(f)
    def g(self, *a, **k):
        with self._lock:
            return f(self, *a, **k)
    return g


class Volume:
    """One FATX partition.

    `dst` in inject, extract and rename is the exact target path, never a folder to put things in.
    Names read from disk are made safe in Entry.name ("/", control characters, "." and ".."
    replaced; duplicates get a ~N suffix), and those are the names to use in paths.
    """

    def __init__(self, io, offset, size):
        self._io, self.offset, self.size = io, offset, size
        self._lock = threading.RLock()
        self._load()

    def reload(self):
        """Read everything again after the partition was changed behind this object's back."""
        with self._lock:
            self._load()

    def _load(self):
        io, offset, size = self._io, self.offset, self.size
        try:
            sb = io.pread(offset, 16)
        except FatxError as e:
            raise Corrupt(f"cannot read the superblock: {e}") from e
        magic, self.volume_id, spc, self._root = struct.unpack("<4sIII", sb)
        if magic != b"FATX":
            raise Corrupt("not a FATX partition (no FATX signature)")
        if not 1 <= spc <= 1024 or spc & (spc - 1):
            raise Corrupt(f"invalid cluster size in the superblock ({spc} sectors)")
        self.cluster_size = bpc = spc * sector_size(io, offset, size)
        width, fat_bytes, self.total_clusters = _geometry(size, bpc)
        if not 1 <= self._root <= self.total_clusters:
            raise Corrupt("the root directory lies outside the partition")
        self.truncated = offset + size > io.size
        self.read_only = not io.writable or self.truncated
        self._width = width
        self._data = offset + _PAGE + fat_bytes
        self._end_mark = 0xFFFF if width == 2 else 0xFFFFFFFF
        self._bad_mark = self._end_mark - 8
        self._max_chain = (1 << 32) // bpc
        # FAT entries stay in host order: every supported host is little-endian, like the disk.
        self._fat = array("H" if width == 2 else "I")
        try:
            for o in range(0, fat_bytes, _CHUNK):
                self._fat.frombytes(io.pread(offset + _PAGE + o, min(_CHUNK, fat_bytes - o)))
        except FatxError as e:
            raise Corrupt(f"cannot read the allocation table: {e}") from e
        self._dirty = set()
        self._free = self._count_free()
        self._hint = 1
        self._shared = None  # first cluster -> number of names, only where above one
        self._chains = OrderedDict()
        self._dirs = OrderedDict()
        self.skipped = []  # local links and special files the last inject left out

    # ---- allocation table

    def _count_free(self):
        step, free, end = 1 << 18, 0, self.total_clusters + 1
        zeros = bytes(step * self._width)
        with memoryview(self._fat) as m, m.cast("B") as raw:
            for a in range(1, end, step):
                b = min(end, a + step)
                n = (b - a) * self._width
                if raw[a * self._width:b * self._width] == zeros[:n]:
                    free += b - a
                else:
                    free += self._fat[a:b].count(0)
        return free

    @property
    def total_bytes(self):
        return self.total_clusters * self.cluster_size

    @property
    def free_bytes(self):
        return self._free * self.cluster_size

    def _set(self, i, value):
        self._fat[i] = value
        self._dirty.add(i * self._width // _PAGE)

    def _set_run(self, start, values):
        end = start + len(values)
        self._fat[start:end] = values
        self._dirty.update(range(start * self._width // _PAGE, (end * self._width - 1) // _PAGE + 1))

    def _alloc(self, n, near=None):
        """Allocate and link n clusters in memory; return their runs."""
        if n > self._free:
            raise NoSpace(f"not enough space: {n * self.cluster_size:,} bytes needed, "
                          f"{self.free_bytes:,} free")
        fat, stop, code = self._fat, self.total_clusters + 1, self._fat.typecode
        pos = near if near and near < stop else self._hint
        runs, prev, wrapped = [], 0, False
        while n:
            try:
                s = fat.index(0, pos, stop)
            except ValueError:
                if wrapped:
                    self._release(runs)
                    raise Corrupt("free space count does not match the allocation table") from None
                pos, wrapped = 1, True
                continue
            limit, e = min(stop, s + n), s + 1
            while e < limit:
                part = fat[e:min(limit, e + 4096)]
                if part.count(0) == len(part):
                    e += len(part)
                    continue
                while fat[e] == 0:
                    e += 1
                break
            self._set_run(s, array(code, range(s + 1, e + 1)))
            self._set(e - 1, self._end_mark)
            if prev:
                self._set(prev, s)
            prev, pos = e - 1, e
            runs.append((s, e - s))
            self._free -= e - s
            n -= e - s
        self._hint = pos if pos < stop else 1
        return runs

    def _release(self, runs):
        for c, k in runs:
            self._free += k - self._fat[c:c + k].count(0)
            self._set_run(c, array(self._fat.typecode, bytes(k * self._width)))
            self._chains.pop(c, None)
            self._dirs.pop(c, None)

    def _link(self, last, first):
        """Append an allocated run to a chain. The run reaches the disk before the link to it."""
        if self._dirty - {last * self._width // _PAGE}:
            self._flush_fat()
        self._set(last, first)
        self._flush_fat()

    def _unlink(self, last, runs):
        """Drop runs from the end of a chain. The new end reaches the disk before they are freed."""
        self._set(last, self._end_mark)
        here, w = last * self._width // _PAGE, self._width
        if any(c * w // _PAGE != here or (c + k - 1) * w // _PAGE != here for c, k in runs):
            self._flush_fat()
        self._release(runs)

    def _undo_link(self, last, runs):
        """Best-effort rollback of _link, keeping the same order on disk."""
        self._set(last, self._end_mark)
        try:
            self._flush_fat()
        except FatxError:
            pass
        self._undo(runs)

    def _flush_fat(self):
        pages = sorted(self._dirty)
        with memoryview(self._fat) as m, m.cast("B") as raw:
            i = 0
            while i < len(pages):
                j = i + 1
                while j < len(pages) and pages[j] == pages[j - 1] + 1:
                    j += 1
                a, b = pages[i] * _PAGE, (pages[j - 1] + 1) * _PAGE
                self._io.pwrite(self.offset + _PAGE + a, raw[a:b])
                i = j
        self._dirty.clear()

    # ---- chains

    def _walk_chain(self, first):
        fat, total, eoc = self._fat, self.total_clusters, self._end_mark - 7
        if not 1 <= first <= total:
            return _Chain(problem=f"starts at invalid cluster {first}")
        runs, seen, problem = [], set(), None
        start = c = first
        while True:
            seen.add(c)
            nxt = fat[c]
            if nxt == c + 1 and nxt <= total and nxt not in seen and len(seen) < self._max_chain:
                c = nxt
                continue
            runs.append((start, c - start + 1))
            if nxt >= eoc:
                break
            if nxt == 0:
                problem = f"runs into free cluster after {c}"
            elif nxt > total:
                problem = f"points to invalid cluster {nxt}"
            elif nxt in seen:
                problem = f"loops back to cluster {nxt}"
            elif len(seen) >= self._max_chain:
                problem = "is longer than any file can be"
            if problem:
                break
            start = c = nxt
        return _Chain(runs, problem)

    def _chain(self, first):
        if first == 0:
            return _Chain()
        ch = self._chains.get(first)
        if ch is None:
            ch = self._walk_chain(first)
            if ch.n:
                self._keep(first, ch)
        else:
            self._chains.move_to_end(first)
        return ch

    def _keep(self, first, chain):
        self._chains[first] = chain
        while len(self._chains) > 256:
            self._chains.popitem(last=False)

    def _segments(self, chain, off, n):
        """Yield (disk offset, length) pieces, one per contiguous run."""
        bpc = self.cluster_size
        r = bisect_right(chain.starts, off // bpc) - 1
        while n > 0:
            if r < 0 or r >= len(chain.runs) or off >= chain.n * bpc:
                raise Corrupt(f"cluster chain {chain.problem or 'ends too early'}")
            c, k = chain.runs[r]
            skip = off - chain.starts[r] * bpc
            take = min(n, k * bpc - skip)
            yield self._data + (c - 1) * bpc + skip, take
            off += take
            n -= take
            r += 1

    def _read(self, chain, off, n):
        parts = [self._io.pread(o, k) for o, k in self._segments(chain, off, n)]
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def _write(self, chain, off, data):
        with memoryview(data) as mv:
            p = 0
            for o, k in self._segments(chain, off, len(mv)):
                self._io.pwrite(o, mv[p:p + k])
                p += k

    def _fill(self, chain, off, end, byte=b"\0"):
        block = byte * min(max(0, end - off), 1 << 20)
        while off < end:
            k = min(end - off, len(block))
            self._write(chain, off, block[:k])
            off += k

    # ---- directories

    def _load_dir(self, first):
        d = self._dirs.get(first)
        if d is not None:
            self._dirs.move_to_end(first)
            return d
        chain = self._walk_chain(first)
        raw, i, ended = bytearray(), 0, False
        while i < chain.n and not ended:
            if len(raw) >= _DIR_LIMIT:
                raise Corrupt("directory is implausibly large")
            block = self._read(chain, i * self.cluster_size, self.cluster_size)
            marks = block[::64]
            ends = [p for p in (marks.find(0), marks.find(0xFF)) if p >= 0]
            if ends:
                block, ended = block[:min(ends) * 64], True
            raw += block
            i += 1
        if chain.problem and not ended:
            raise Corrupt(f"directory chain {chain.problem}")
        d = self._dirs[first] = _Dir(chain, raw)
        while len(self._dirs) > 1024:
            self._dirs.popitem(last=False)
        return d

    def _entry(self, d, name, slot, parent):
        f = _DIRENT.unpack_from(d.raw, slot * 64)
        is_dir = bool(f[1] & ATTR_DIR)
        return Entry(name, parent.rstrip("/") + "/" + name, is_dir, 0 if is_dir else f[4], f[1], f[3],
                     _unpack_time(f[5], f[6]), _unpack_time(f[7], f[8]), _unpack_time(f[9], f[10]))

    def _root_entry(self):
        return Entry("", "/", True, 0, ATTR_DIR, self._root)

    def _find(self, path):
        """-> (parent _Dir, slot, Entry); (None, None, root entry) for the root."""
        d, slot, ent = None, None, self._root_entry()
        for p in _split(path):
            if not ent.is_dir:
                raise NotFound(f"{ent.path} is not a folder")
            d = self._load_dir(ent.first_cluster)
            hit = d.names.get(p.lower())
            if hit is None:
                raise NotFound(f"{path} does not exist")
            slot = hit[1]
            ent = self._entry(d, hit[0], slot, ent.path)
        return d, slot, ent

    def _file(self, path):
        d, slot, ent = self._find(path)
        if ent.is_dir:
            raise FatxError(f"{ent.path} is a folder")
        return d, slot, ent

    def _parent(self, path):
        """-> (parent Entry, last name) without requiring the target to exist."""
        parts = _split(path)
        if not parts:
            raise Exists("the root folder already exists")
        ent = self._find("/".join(parts[:-1]))[2]
        if not ent.is_dir:
            raise NotFound(f"{ent.path} is not a folder")
        return ent, parts[-1]

    def _new_spot(self, path):
        parent, name = self._parent(path)
        check_name(name)
        d = self._load_dir(parent.first_cluster)
        if name.lower() in d.names:
            raise Exists(f"{path} already exists")
        return d, name

    def _put_slot(self, d, slot, raw):
        for o, _ in self._segments(d.chain, slot * 64, 64):
            self._io.pwrite(o, raw)
        d.raw[slot * 64:slot * 64 + 64] = raw

    def _add(self, d, name, raw):
        if d.chain.problem:
            raise Corrupt(f"directory chain {d.chain.problem}")
        if d.deleted:
            slot = d.deleted[-1]
            self._put_slot(d, slot, raw)
            d.deleted.pop()
        else:
            slot, bpc = d.end, self.cluster_size
            if slot == d.chain.n * bpc // 64:
                self._extend_dir(d)
            elif slot + 1 < d.chain.n * bpc // 64:
                # what follows the end marker may be garbage, so move the marker first
                for o, _ in self._segments(d.chain, (slot + 1) * 64, 64):
                    self._io.pwrite(o, b"\xff" * 64)
            self._put_slot(d, slot, raw)
            d.end += 1
        d.names[name.lower()] = (name, slot)

    def _extend_dir(self, d):
        last, old = d.chain.last, d.chain.n
        runs = self._alloc(1, last + 1)
        d.chain.extend(runs)
        try:
            self._fill(d.chain, old * self.cluster_size, (old + 1) * self.cluster_size, b"\xff")
            self._link(last, runs[0][0])
        except BaseException:
            d.chain.cut(old)
            self._undo_link(last, runs)
            raise

    def _names(self):
        """Clusters that several directory entries start at. An interrupted move leaves its file
        under both names, and dropping one of them must not free what the other still uses."""
        if self._shared is None:
            count, stack, seen = {}, [self._root], {self._root}
            while stack:
                try:
                    d = self._load_dir(stack.pop())
                except FatxError:
                    continue
                for name, slot in d.names.values():
                    e = self._entry(d, name, slot, "/")
                    first = e.first_cluster
                    if first:
                        count[first] = count.get(first, 0) + 1
                        if e.is_dir and first not in seen:
                            seen.add(first)
                            stack.append(first)
            self._shared = {c: n for c, n in count.items() if n > 1}
        return self._shared

    @staticmethod
    def _drop_name(shared, first):
        """Forget one name of a shared cluster chain; False if it was the only one."""
        n = shared.get(first, 1)
        if n == 1:
            return False
        shared[first] = n - 1
        return True

    def _drop_slot(self, d, slot, name):
        raw = bytearray(d.raw[slot * 64:slot * 64 + 64])
        raw[0] = 0xE5
        self._put_slot(d, slot, raw)
        d.names.pop(name.lower(), None)
        d.deleted.append(slot)

    @staticmethod
    def _dirent(name, attr, first, size, modified=None):
        t = _pack_time(modified or datetime.now())
        b = name.encode("ascii")
        return _DIRENT.pack(len(b), attr, b.ljust(42, b"\xff"), first, size, *t, *t, *t)

    def _update(self, d, slot, **new):
        f = list(_DIRENT.unpack_from(d.raw, slot * 64))
        for key, at in (("attr", 1), ("first", 3), ("size", 4)):
            if key in new:
                f[at] = new[key]
        for key, at in (("modified", 5), ("created", 7), ("accessed", 9)):
            if new.get(key) is not None:
                f[at:at + 2] = _pack_time(new[key])
        self._put_slot(d, slot, _DIRENT.pack(*f))

    def _writable(self):
        if self.read_only:
            raise ReadOnly("the image is incomplete, so it can only be read" if self.truncated
                           else "the disk is open read-only")

    # ---- reading

    @_locked
    def stat(self, path):
        return self._find(path)[2]

    def exists(self, path):
        try:
            self.stat(path)
            return True
        except (NotFound, BadName):
            return False

    @_locked
    def listdir(self, path="/"):
        ent = self._find(path)[2]
        if not ent.is_dir:
            raise FatxError(f"{ent.path} is not a folder")
        d = self._load_dir(ent.first_cluster)
        return [self._entry(d, name, slot, ent.path) for name, slot in d.names.values()]

    def walk(self, path="/"):
        """Top-down; yields (dirpath, [Entry of folders], [Entry of files])."""
        top = self.stat(path)
        stack, seen = [top], {top.first_cluster}
        while stack:
            cur = stack.pop()
            items = self.listdir(cur.path)
            dirs = [e for e in items if e.is_dir]
            yield cur.path, dirs, [e for e in items if not e.is_dir]
            for e in reversed(dirs):
                if e.first_cluster in seen:
                    raise Corrupt(f"{e.path} loops back to another folder")
                seen.add(e.first_cluster)
                stack.append(e)

    @_locked
    def read(self, path, offset=0, size=-1):
        ent = self._file(path)[2]
        if offset < 0:
            raise FatxError("negative offset")
        n = max(0, ent.size - offset)
        if size >= 0:
            n = min(n, size)
        return self._read(self._chain(ent.first_cluster), offset, n) if n else b""

    # ---- changing

    def _grow(self, d, slot, ent, offset, data):
        """Write data at offset, zero-filling any gap; extends the file as needed."""
        end = offset + len(data)
        if end > MAX_FILE:
            raise FatxError("files cannot be larger than 4 GB")
        chain, bpc = self._chain(ent.first_cluster), self.cluster_size
        if chain.problem or chain.n * bpc < ent.size:
            raise Corrupt(f"{ent.path}: cluster chain {chain.problem or 'ends too early'}")
        old, extra = chain.n, []
        last = chain.last if old else 0
        need = -(-end // bpc)
        if need > old:
            extra = self._alloc(need - old, last + 1 if last else None)
            chain.extend(extra)
        try:
            if offset > ent.size:
                self._fill(chain, ent.size, offset)
            self._write(chain, offset, data)
            if extra:
                if last:
                    self._link(last, extra[0][0])
                else:
                    self._flush_fat()
            self._update(d, slot, first=chain.first, size=max(ent.size, end), modified=datetime.now())
        except BaseException:
            if extra:
                chain.cut(old)
                if last:
                    self._undo_link(last, extra)
                else:
                    self._undo(extra)
            raise
        if extra and not last:
            self._keep(chain.first, chain)

    @_locked
    def write_at(self, path, offset, data):
        self._writable()
        d, slot, ent = self._file(path)
        if offset < 0:
            raise FatxError("negative offset")
        with memoryview(data) as raw, raw.cast("B") as mv:
            if len(mv):
                self._grow(d, slot, ent, offset, mv)
            return len(mv)

    @_locked
    def truncate(self, path, size):
        self._writable()
        d, slot, ent = self._file(path)
        if size < 0:
            raise FatxError("negative size")
        if size > ent.size:
            self._grow(d, slot, ent, size, b"")
        elif size < ent.size:
            chain, keep = self._chain(ent.first_cluster), -(-size // self.cluster_size)
            if chain.problem or chain.n < keep:
                raise Corrupt(f"{ent.path}: cluster chain {chain.problem or 'ends too early'}")
            shared = self._names().get(ent.first_cluster, 1) > 1
            self._update(d, slot, first=ent.first_cluster if keep else 0, size=size,
                         modified=datetime.now())
            if shared:
                if not keep:
                    self._drop_name(self._names(), ent.first_cluster)
                return  # another name still uses the whole chain
            dropped = chain.cut(keep)
            if dropped:
                if keep:
                    self._unlink(chain.last, dropped)
                else:
                    self._release(dropped)
                self._flush_fat()

    @_locked
    def create(self, path):
        self._writable()
        d, name = self._new_spot(path)
        self._add(d, name, self._dirent(name, ATTR_ARCHIVE, 0, 0))

    @_locked
    def mkdir(self, path):
        self._writable()
        d, name = self._new_spot(path)
        runs = self._alloc(1)
        try:
            self._fill(_Chain(runs), 0, self.cluster_size, b"\xff")
            self._flush_fat()
            self._add(d, name, self._dirent(name, ATTR_DIR, runs[0][0], 0))
        except BaseException:
            self._undo(runs)
            raise

    def _undo(self, runs):
        """Give back clusters nothing refers to, on disk too if they got that far."""
        self._release(runs)
        try:
            self._flush_fat()
        except FatxError:
            pass

    @_locked
    def remove(self, path, recursive=False):
        self._writable()
        ent = self._find(path)[2]
        parts = _split(path)
        if not parts:
            raise FatxError("the root folder cannot be removed")
        # Folders on the way here must survive even if a damaged entry points back at them.
        keep = {self._find("/".join(parts[:i]))[2].first_cluster for i in range(len(parts))}
        doomed, stack, seen, shared = [], [ent], set(keep), dict(self._names())
        while stack:
            e = stack.pop()
            if e.first_cluster == 0 or e.first_cluster in seen:
                continue
            if self._drop_name(shared, e.first_cluster):
                continue
            seen.add(e.first_cluster)
            doomed.append(e.first_cluster)
            if e.is_dir:
                try:
                    sub = self._load_dir(e.first_cluster)
                except FatxError:
                    if not recursive:
                        raise
                    continue
                if sub.names and not recursive:
                    raise NotEmpty(f"{e.path} is not empty")
                stack += [self._entry(sub, n, s, e.path) for n, s in sub.names.values()]
        d, slot, ent = self._find(path)
        self._drop_slot(d, slot, ent.name)
        self._shared = shared
        for first in doomed:
            self._release(self._walk_chain(first).runs)
        self._flush_fat()

    @_locked
    def rename(self, src, dst):
        self._writable()
        sd, slot, ent = self._find(src)
        if sd is None:
            raise FatxError("the root folder cannot be renamed")
        parts = _split(dst)
        parent, name = self._parent(dst)
        check_name(name)
        if ent.is_dir:
            for i in range(1, len(parts)):
                if self._find("/".join(parts[:i]))[2].first_cluster == ent.first_cluster:
                    raise FatxError("a folder cannot be moved into itself")
        dd = self._load_dir(parent.first_cluster)
        hit = dd.names.get(name.lower())
        if hit and not (dd is sd and hit[1] == slot):
            raise Exists(f"{dst} already exists")
        raw = bytearray(sd.raw[slot * 64:slot * 64 + 64])
        raw[0] = len(name)
        raw[2:44] = name.encode("ascii").ljust(42, b"\xff")
        if dd is sd:
            self._put_slot(sd, slot, raw)
            del sd.names[ent.name.lower()]
            sd.names[name.lower()] = (name, slot)
        else:
            self._names()
            self._add(dd, name, raw)
            try:
                self._drop_slot(sd, slot, ent.name)
            except BaseException:
                self._shared = None  # both names may exist now
                raise

    def _touch(self, path, **new):
        self._writable()
        d, slot, ent = self._find(path)
        if d is not None:
            if "attr" in new:
                new["attr"] = new["attr"] & 0xFF & ~ATTR_DIR | ent.attr & ATTR_DIR
            self._update(d, slot, **new)

    @_locked
    def set_attr(self, path, attr):
        self._touch(path, attr=attr)

    @_locked
    def set_times(self, path, modified=None, created=None, accessed=None):
        self._touch(path, modified=modified, created=created, accessed=accessed)

    # ---- copying out

    def extract(self, src, local_dst, progress=None, cancel=None):
        """Copy a file or tree to exactly local_dst (existing files are replaced, folders merged).

        Damaged items inside a tree are skipped, then reported in one Corrupt at the end.
        """
        try:
            self._extract(src, os.fspath(local_dst), progress, cancel)
        except OSError as e:
            raise FatxError(f"cannot write {e.filename or local_dst}: {e.strerror}") from e

    def _extract(self, src, local, progress, cancel):
        top = self.stat(src)
        jobs, problems, total = [], [], 0
        stack, seen = [(top, local)], {top.first_cluster}
        while stack:
            _tick(cancel)
            ent, target = stack.pop()
            jobs.append((ent, target))
            total += ent.size
            if not ent.is_dir:
                continue
            try:
                items = self.listdir(ent.path)
            except FatxError as e:
                if ent is top:
                    raise
                problems.append(f"{ent.path}: {e}")
                continue
            for e in reversed(items):
                if e.is_dir:
                    if e.first_cluster in seen:
                        problems.append(f"{e.path}: loops back to another folder")
                        continue
                    seen.add(e.first_cluster)
                stack.append((e, os.path.join(target, e.name)))
        done = 0
        for ent, target in jobs:
            _tick(cancel)
            if ent.is_dir:
                if os.path.islink(target) and ent is not top:
                    raise FatxError(f"{target} is a link; not writing through it")
                os.makedirs(target, exist_ok=True)
                continue
            if os.path.isdir(target):
                raise Exists(f"{target} is a folder")
            try:
                self._extract_file(ent, target, done, total, progress, cancel)
            except Cancelled:
                raise
            except FatxError as e:
                if ent is top:
                    raise
                problems.append(f"{ent.path}: {e}")
            done += ent.size
        if progress and not total:
            progress(0, 0, top.name)
        if problems:
            more = f" (and {len(problems) - 5} more)" if len(problems) > 5 else ""
            raise Corrupt(f"{len(problems)} damaged items were not copied: "
                          + "; ".join(problems[:5]) + more)

    def _extract_file(self, ent, target, done, total, progress, cancel):
        part = os.path.join(os.path.dirname(target) or ".", f".greenbox-{secrets.token_hex(6)}.part")
        fd = os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        try:
            with open(fd, "wb", buffering=0) as f:
                pos = 0
                while pos < ent.size:
                    _tick(cancel)
                    with self._lock:
                        now = self.stat(ent.path)
                        if (now.first_cluster, now.size) != (ent.first_cluster, ent.size):
                            raise FatxError("changed while being copied")
                        block = self._read(self._chain(ent.first_cluster), pos,
                                           min(_CHUNK, ent.size - pos))
                    with memoryview(block) as mv:
                        w = 0
                        while w < len(mv):
                            w += f.write(mv[w:])
                    pos += len(block)
                    if progress:
                        progress(done + pos, total, ent.name)
            if ent.modified:
                try:
                    t = ent.modified.timestamp()
                    os.utime(part, (t, t))
                except (OSError, OverflowError, ValueError):
                    pass
            os.replace(part, target)
        except BaseException:
            try:
                os.unlink(part)
            except OSError:
                pass
            raise

    # ---- copying in

    def inject(self, local_src, dst, progress=None, cancel=None, overwrite=False):
        """Copy a local file or tree to exactly dst, whose parent must exist.

        Folders merge into existing ones; an existing file raises Exists unless overwrite.
        Everything checkable is checked before the first write. If dst is a new folder and
        the copy fails or is cancelled, it is removed again. Links leading to a regular file inside
        the tree are copied as files; other links and special files are listed in .skipped.
        """
        self._writable()
        try:
            self._inject(os.path.realpath(local_src), dst, progress, cancel, overwrite)
        except OSError as e:
            raise FatxError(f"cannot read {e.filename or local_src}: {e.strerror}") from e

    def _inject(self, local, dst, progress, cancel, overwrite):
        self.skipped = []
        is_dir = _stat.S_ISDIR(os.stat(local).st_mode)
        dirs, files = plan_tree(local, self.skipped, cancel) if is_dir else ([], [(local, "", os.stat(local).st_size)])
        for path, _, size in files:
            if size > MAX_FILE:
                raise FatxError(f"{path} is larger than 4 GB, which FATX cannot store")
        base = "/" + "/".join(_split(dst))
        new = not self.exists(base)
        if new:
            parent, name = self._parent(base)
            check_name(name)
            per_dir, bpc = {}, self.cluster_size
            for rel in [*dirs, *(f[1] for f in files)]:
                up = rel.rpartition("/")[0]
                per_dir[up] = per_dir.get(up, 0) + 1
            need = sum(-(-f[2] // bpc) for f in files)
            if is_dir:
                need += sum(max(1, -(-per_dir.get(r, 0) * 64 // bpc)) for r in ["", *dirs])
            if need > self._free:
                raise NoSpace(f"not enough space: {need * bpc:,} bytes needed, {self.free_bytes:,} free")
        else:
            for rel, want_dir in [("", is_dir), *((r, True) for r in dirs), *((f[1], False) for f in files)]:
                try:
                    have = self.stat(base + rel)
                except NotFound:
                    continue
                if have.is_dir != want_dir:
                    raise Exists(f"{have.path} already exists as a {'folder' if have.is_dir else 'file'}")
                if not want_dir and not overwrite:
                    raise Exists(f"{have.path} already exists")
        total, done, made = sum(f[2] for f in files), 0, False
        try:
            if is_dir:
                if new:
                    self.mkdir(base)
                    made = True
                for rel in dirs:
                    if new or not self.exists(base + rel):
                        self.mkdir(base + rel)
            for path, rel, size in files:
                self._inject_file(path, base + rel, size, done, total, progress, cancel, overwrite)
                done += size
        except BaseException:
            if made:
                try:
                    self.remove(base, recursive=True)
                except FatxError:
                    pass
            raise
        if progress and not total:
            progress(0, 0, os.path.basename(local))
        self.flush()

    def _inject_file(self, local, dst, size, done, total, progress, cancel, overwrite):
        _tick(cancel)
        fd = os.open(local, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with open(fd, "rb", buffering=0) as f:
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode) or st.st_size != size:
                raise FatxError(f"{local} changed while being copied")
            try:
                when = datetime.fromtimestamp(st.st_mtime)
            except (OSError, OverflowError, ValueError):
                when = datetime.now()
            self._store(f, local, dst, size, when, done, total, progress, cancel, overwrite)

    def put_stream(self, f, dst, size, modified=None, overwrite=False, cancel=None, progress=None):
        """Store exactly size bytes of the binary stream f as the file dst, whose parent exists."""
        self._writable()
        if not 0 <= size <= MAX_FILE:
            raise FatxError("files cannot be larger than 4 GB")
        self._store(f, dst, dst, size, modified or datetime.now(), 0, size, progress, cancel, overwrite)

    def _store(self, f, source, dst, size, when, done, total, progress, cancel, overwrite):
        name = os.path.basename(dst)
        with self._lock:
            runs = self._alloc(-(-size // self.cluster_size)) if size else []
        chain = _Chain(runs)
        try:
            buf, pos = memoryview(bytearray(min(_CHUNK, size))), 0
            while pos < size:
                _tick(cancel)
                n = f.readinto(buf[:min(len(buf), size - pos)])
                if not n:
                    raise FatxError(f"{source} changed while being copied")
                self._write(chain, pos, buf[:n])
                pos += n
                if progress:
                    progress(done + pos, total, name)
            with self._lock:
                self._flush_fat()
                try:
                    d, slot, old = self._find(dst)
                except NotFound:
                    d, name = self._new_spot(dst)
                    self._add(d, name, self._dirent(name, ATTR_ARCHIVE, chain.first, size, when))
                    return
                if old.is_dir or not overwrite:
                    raise Exists(f"{dst} already exists")
                self._names()
                self._io.flush()  # the new copy must be safe before the old one goes
                self._update(d, slot, first=chain.first, size=size, modified=when)
        except BaseException:
            with self._lock:
                self._undo(runs)
            raise
        with self._lock:
            if old.first_cluster and not self._drop_name(self._names(), old.first_cluster):
                self._release(self._walk_chain(old.first_cluster).runs)
                self._flush_fat()

    # ---- checking

    @_locked
    def check(self):
        """Describe every inconsistency found; changes nothing."""
        out, bpc = [], self.cluster_size
        used, dangling = bytearray(self.total_clusters + 1), set()
        if self.truncated:
            out.append("The image is incomplete: it ends before the partition does")
        if self._fat[0] & 0xFFF8 != 0xFFF8:
            out.append("The allocation table does not start with a FATX marker")
        stack, seen = [self._root_entry()], {self._root}
        while stack:
            ent = stack.pop()
            if not ent.is_dir and ent.first_cluster == 0:
                if ent.size:
                    out.append(f"{ent.path}: {ent.size} bytes long but has no data")
                continue
            chain = self._walk_chain(ent.first_cluster)
            if chain.problem:
                out.append(f"{ent.path}: cluster chain {chain.problem}")
                if chain.n and self._fat[chain.last] in (0, self._bad_mark):
                    dangling.add(chain.last)  # in use, yet not counted as such in the table
            crossed = False
            for c, k in chain.runs:
                crossed = crossed or used.find(1, c, c + k) >= 0
                used[c:c + k] = b"\1" * k
            if crossed:
                out.append(f"{ent.path}: shares clusters with another file or folder (cross-linked)")
            if not ent.is_dir:
                want = -(-ent.size // bpc)
                if not chain.problem and chain.n != want and not (ent.size == 0 and chain.n == 1):
                    out.append(f"{ent.path}: size mismatch, {ent.size} bytes need {want} clusters "
                               f"but {chain.n} are allocated")
                continue
            try:
                d = self._load_dir(ent.first_cluster)
            except FatxError as e:
                if not chain.problem:
                    out.append(f"{ent.path}: {e}")
                continue
            if d.bad:
                out.append(f"{ent.path}: {d.bad} unreadable directory entries")
            for name, slot in d.names.values():
                e = self._entry(d, name, slot, ent.path)
                raw = bytes(d.raw[slot * 64 + 2:slot * 64 + 2 + d.raw[slot * 64]])
                if raw != name.encode("latin-1"):
                    out.append(f"{e.path}: stored under an unsafe or duplicate name {raw!r}")
                if e.is_dir:
                    if e.first_cluster in seen:
                        out.append(f"{e.path}: loops back to or duplicates another folder")
                        continue
                    seen.add(e.first_cluster)
                stack.append(e)
        bad = self._fat[1:self.total_clusters + 1].count(self._bad_mark)
        orphans = self.total_clusters - self._count_free() - bad - used.count(1) + len(dangling)
        if orphans > 0:
            out.append(f"{orphans} orphaned clusters ({orphans * bpc:,} bytes) are marked as used "
                       "but belong to no file")
        return out

    @_locked
    def flush(self):
        if not self.read_only:
            self._flush_fat()
            self._io.flush()

    @staticmethod
    def format(io, offset, size, cluster_size=None, sector=512):
        """Erase the partition and write an empty filesystem. For sector, see sector_size."""
        bpc = cluster_size or default_cluster_size(size)
        if bpc & (bpc - 1) or not sector <= bpc <= 512 * 1024:
            raise FatxError(f"invalid cluster size {bpc}")
        width, fat_bytes, total = _geometry(size, bpc)
        if total < 1:
            raise FatxError("the partition is too small")
        if offset < 0 or offset + size > io.size:
            raise FatxError("the partition extends past the end of the disk")
        io.pwrite(offset, bytes(_PAGE))  # not a FATX volume again until everything else is in place
        io.zero(offset + _PAGE, fat_bytes)
        io.pwrite(offset + _PAGE, (b"\xf8" + b"\xff" * 7)[:2 * width])  # media marker, root folder
        io.pwrite(offset + _PAGE + fat_bytes, b"\xff" * bpc)
        io.flush()
        head = struct.pack("<4sIIIH", b"FATX", secrets.randbits(32), bpc // sector, 1, 0)
        io.pwrite(offset, head.ljust(_PAGE, b"\xff"))
        io.flush()
