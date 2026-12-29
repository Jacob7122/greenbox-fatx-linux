"""Prepare a hard disk for a modified original Xbox from files the user supplies.

Greenbox contains no console or modding software and names no source for it. Files are judged by
name and .xbe header only, and nothing here claims that a console will start from the disk.
"""
import hashlib
import os
import stat
import struct
from dataclasses import dataclass, field

from . import formatting
from .backup import _drop_cache
from .disk import F_START, FIXED, FIXED_CLUSTER, LABELS, MIN_PARTITION
from .fatx import Cancelled, Exists, FatxError, NotFound, ReadOnly, _tick

MODES = {
    "modchip": "Modchip, reflashed (TSOP) or custom BIOS",
    "softmod": "Softmod: the original BIOS, started through modified files",
}
KIT_LETTERS = "CEFG"
FOLDERS = ("E:/TDATA", "E:/UDATA", "E:/Apps", "E:/Games", "F:/Games", "F:/Apps")
# Names that BIOSes commonly look for in the root of C. The lists and their order vary by BIOS.
BOOT_NAMES = ("evoxdash.xbe", "avalaunch.xbe", "nexgen.xbe", "xboxdash.xbe")

_CHUNK = 1 << 20
_HEAD = 64 << 10
_SHOWN = 20
_XBE_HEADER, _XBE_SECTION = 0x178, 0x38


@dataclass
class Check:
    level: str      # "ok", "warn" or "stop"
    text: str


@dataclass
class BuildPlan:
    """What build() will do. Nothing is written while making one."""
    layout: formatting.Plan
    sources: dict                                   # {letter: folder or zip}
    mode: str
    folders: list                                   # standard folders to add, "E:/UDATA"
    checks: list = field(default_factory=list)
    files: int = 0
    bytes: int = 0

    @property
    def partitions(self):
        return self.layout.partitions

    @property
    def can_build(self):
        return not any(c.level == "stop" for c in self.checks)


@dataclass
class Report:
    files: int                                      # copied files that match their source
    bytes: int
    problems: list = field(default_factory=list)    # empty: everything was verified
    checks: list = field(default_factory=list)      # inspect_disk() of the result
    skipped: list = field(default_factory=list)     # links and special files left out

    @property
    def ok(self):
        return not self.problems


def default_preset(size):
    """The layout that asks least of the BIOS."""
    return "f-only-no-table" if size - F_START >= MIN_PARTITION else "stock"


def read_kit(folder):
    """{"C": folder, ...} for the subfolders named C, E, F and G, in any case."""
    return _kit(folder)[0]


def kit_leftovers(folder):
    """Names in a kit folder that read_kit() does not use."""
    return _kit(folder)[1]


def _kit(folder):
    found, other = {}, []
    try:
        with os.scandir(folder) as it:
            items = sorted(it, key=lambda e: e.name)
        for e in items:
            letter = e.name.upper()
            if len(letter) != 1 or letter not in KIT_LETTERS or not e.is_dir(follow_symlinks=False):
                other.append(e.name)
            elif letter in found:
                raise Exists(f"{folder} has two folders for partition {letter}")
            else:
                found[letter] = e.path
    except OSError as e:
        raise FatxError(f"cannot read {folder}: {e.strerror}") from e
    if not found:
        raise NotFound(f"{folder} has no folder named C, E, F or G")
    return found, other


# ---- looking at files

def _xbe_problem(head, size):
    """Why this cannot be a whole .xbe file, or None. head: its first _HEAD bytes."""
    if head[:4] != b"XBEH":
        return "is not an Xbox program (no XBEH mark)"
    if len(head) < _XBE_HEADER:
        return "is cut short"
    base, headers, image, own, _, cert, count, table = struct.unpack_from("<8I", head, 0x104)
    if own < _XBE_HEADER or headers < own or image < headers:
        return "has impossible header sizes"
    if headers > size:
        return "is cut short"
    end = base + headers
    if not base <= cert < end or not count or not base <= table <= end - count * _XBE_SECTION:
        return "has a damaged header"
    for i in range(count):
        at = table - base + i * _XBE_SECTION
        if at + _XBE_SECTION > len(head):
            break
        start, length = struct.unpack_from("<II", head, at + 12)
        if start + length > size:
            return "is cut short"
    return None


class _Local:
    """The files of a checked folder or zip."""

    def __init__(self, source):
        self.source = source
        self.dirs = list(source.dirs)
        self.files = [(rel, size) for rel, size, _, _ in source.files]
        self._where = {f[0]: f for f in source.files}

    def head(self, rel):
        _, size, local, info = self._where[rel]
        with _open(self.source, rel, local, info) as f:
            return _read_full(f, min(size, _HEAD))


class _OnDisk:
    def __init__(self, vol, cancel=None):
        self.vol, self.dirs, self.files = vol, [], []
        for _, dirs, files in vol.walk("/"):
            _tick(cancel)
            self.dirs += [d.path for d in dirs]
            self.files += [(f.path, f.size) for f in files]

    def head(self, rel):
        return self.vol.read(rel, 0, _HEAD)


class _File:
    """A local file whose errors are FatxErrors."""

    def __init__(self, path):
        self.path = path
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            self.f = open(fd, "rb", buffering=0)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                self.f.close()
                raise FatxError(f"{path} is no longer a file")
        except OSError as e:
            raise FatxError(f"cannot read {path}: {e.strerror}") from e

    def read(self, n):
        try:
            return self.f.read(n)
        except OSError as e:
            raise FatxError(f"cannot read {self.path}: {e.strerror}") from e

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.f.close()


def _open(source, rel, local, info):
    return source._open(rel, info) if source.zip else _File(local)


def _read_full(f, n):
    parts = []
    while n:
        b = f.read(n)
        if not b:
            break
        parts.append(b)
        n -= len(b)
    return b"".join(parts)


def _in_root(names):
    return [n[1:] for n in names if n.count("/") == 1]


def _look(trees, mode, make_folders, cancel):
    """The checks shared by files on this computer and files on a disk."""
    out = []
    for letter, t in trees.items():
        out.append(Check("ok", f"{letter}: {len(t.files):,} files, "
                               f"{sum(f[1] for f in t.files):,} bytes"))
    damaged, bad = [], set()
    for letter, t in trees.items():
        for rel, size in t.files:
            if not rel.lower().endswith(".xbe"):
                continue
            _tick(cancel)
            try:
                why = _xbe_problem(t.head(rel), size)
            except Cancelled:
                raise
            except FatxError as e:
                why = f"cannot be read ({e})"
            if why:
                damaged.append(f"{letter}:{rel} {why}")
                bad.add((letter, rel.lower()))
    out += [Check("warn", text) for text in damaged[:_SHOWN]]
    if len(damaged) > _SHOWN:
        out.append(Check("warn", f"{len(damaged) - _SHOWN} more .xbe files look damaged"))

    c = trees.get("C")
    programs = [n for n in _in_root(f[0] for f in c.files) if n.lower().endswith(".xbe")] if c else []
    whole = [n for n in programs if ("C", "/" + n.lower()) not in bad]
    likely = sorted((n for n in whole if n.lower() in BOOT_NAMES),
                    key=lambda n: BOOT_NAMES.index(n.lower()))
    if likely:
        out.append(Check("ok", f"C has {', '.join(likely)}, which many BIOSes look for. Which file "
                               "yours starts, if any, depends on the BIOS and its settings"))
    elif whole:
        out.append(Check("warn", f"C has {', '.join(whole[:5])}, but none of the names that BIOSes "
                                 f"commonly look for ({', '.join(BOOT_NAMES)}). Check what yours starts"))
    else:
        out.append(Check("warn", "C has no usable .xbe file in its root, so the console will probably "
                                 "have nothing to start"))
    if c and not programs and not _in_root(f[0] for f in c.files):
        top = _in_root(c.dirs)
        if len(top) == 1:
            out.append(Check("warn", f"everything for C is inside the folder {top[0]}; if that is just "
                                     "a wrapper, choose the folder inside it"))
    if mode == "softmod":
        if "xboxdash.xbe" not in (n.lower() for n in whole):
            out.append(Check("warn", "C has no usable xboxdash.xbe, the file an original BIOS starts"))
        have = {n.lower() for n in _in_root(c.dirs)} if c else set()
        missing = [n for n in ("Audio", "fonts", "xodash") if n.lower() not in have]
        if missing:
            out.append(Check("warn", f"C has no folder {', '.join(missing)}; the original dashboard and "
                                     "many softmods use them"))
        out.append(Check("warn", "an original BIOS only accepts a drive locked with that console's own "
                                 "key, and needs a softmod file set that works on it. Lock the drive "
                                 "after checking its contents"))
    elif mode == "modchip":
        out.append(Check("ok", "most modified BIOSes accept an unlocked drive; check yours"))
    e = trees.get("E")
    have = {n.lower() for n in _in_root(e.dirs)} if e else set()
    missing = [n for n in ("TDATA", "UDATA") if n.lower() not in have]
    if missing and not make_folders:
        out.append(Check("warn", f"E has no folder {', '.join(missing)}, where games keep their data"))
    for letter in trees:
        if letter in "XYZ":
            out.append(Check("warn", f"{letter} is a cache that games may erase at any time"))
    return out


def _check_mode(mode):
    if mode is not None and mode not in MODES:
        raise FatxError(f"unknown mode {mode!r}; choose from {', '.join(MODES)}")


def _folders_for(letter, tree):
    """Standard folders to add to one partition -> (folders, those a file is in the way of)."""
    files = {n.lower() for n in _in_root(f[0] for f in tree.files)} if tree else set()
    dirs = {n.lower() for n in _in_root(tree.dirs)} if tree else set()
    add, clash = [], []
    for path in FOLDERS:
        name = path[3:]
        if path[0] == letter and name.lower() not in dirs:
            (clash if name.lower() in files else add).append(path)
    return add, clash


class _Opened:
    """All sources that can be opened, with a stop check for each that cannot."""

    def __init__(self, sources, cancel):
        self.sources, self.trees, self.stops = {}, {}, []
        try:
            for name, path in sources.items():
                letter = name.strip().rstrip(":").upper()
                if letter in self.sources:
                    raise FatxError(f"partition {letter} is named twice")
                if letter not in LABELS or letter == "FATX":
                    self.stops.append(Check("stop", f"there is no partition {letter} on an Xbox disk"))
                    continue
                try:
                    self.sources[letter] = s = formatting._Source(path, cancel)
                except Cancelled:
                    raise
                except FatxError as e:
                    self.stops.append(Check("stop", f"{letter}: {e}"))
                    continue
                self.trees[letter] = _Local(s)
        except BaseException:
            self.close()
            raise

    def skipped(self):
        found = [x for s in self.sources.values() for x in s.skipped]
        out = [Check("warn", f"left out (link or special file): {x}") for x in found[:_SHOWN]]
        if len(found) > _SHOWN:
            out.append(Check("warn", f"{len(found) - _SHOWN} more links or special files are left out"))
        return out

    def close(self):
        for s in self.sources.values():
            s.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _fit(opened, targets, make_folders):
    """Stop checks for what the partitions cannot hold -> (checks, folders to add)."""
    out, folders = [], []
    for letter in opened.sources:
        if letter not in targets:
            out.append(Check("stop", f"there are files for {letter}, but the new layout has no "
                                     f"partition {letter}"))
    for letter, target in targets.items():
        s, add, clash = opened.sources.get(letter), [], []
        if make_folders:
            add, clash = _folders_for(letter, opened.trees.get(letter))
        folders += add
        out += [Check("warn", f"{path} is a file in your files, so the folder is not made")
                for path in clash]
        if s:
            keep = s.dirs
            s.dirs = keep + [path[2:] for path in add]
            try:
                s.check_fit(target)
            except FatxError as e:
                out.append(Check("stop", str(e)))
            finally:
                s.dirs = keep
    return out, folders


def inspect(sources, mode=None, make_folders=True, cancel=None):
    """Look at {letter: folder or zip} without writing anything -> [Check].

    mode None leaves out what depends on it. The size of F and G is only checked by make_plan().
    """
    _check_mode(mode)
    with _Opened(sources, cancel) as o:
        targets = {}
        for k in o.sources:
            offset, size = FIXED.get(k, (F_START, formatting._MAX_BYTES))
            targets[k] = formatting.PlannedPartition(k, LABELS[k], offset, size, FIXED_CLUSTER)
        fits, _ = _fit(o, targets, make_folders)
        return o.stops + fits + o.skipped() + _look(o.trees, mode, make_folders, cancel)


def inspect_disk(disk, mode=None, cancel=None):
    """The same look at a disk that already has files. Reads only -> [Check]."""
    _check_mode(mode)
    out, trees = [], {}
    formatted = {p.letter for p in disk.partitions if p.formatted}
    if "C" not in formatted or "E" not in formatted:
        out.append(Check("stop", "this is not a complete Xbox disk: C or E is missing or not formatted"))
    for letter in "CEFG":
        if letter not in formatted:
            continue
        try:
            trees[letter] = _OnDisk(disk.volume(letter), cancel)
        except Cancelled:
            raise
        except FatxError as e:
            out.append(Check("stop", f"{letter} cannot be read: {e}"))
    return out + _look(trees, mode, False, cancel)


def make_plan(size, preset, sources, mode, make_folders=True, *, f_size=None, g_size=None,
              cluster_sizes=None, cancel=None):
    """Plan a build on a disk of size bytes; writes nothing -> BuildPlan.

    preset is one of formatting.PRESETS, or None for default_preset(size). An impossible layout
    raises FatxError. Trouble with the files becomes a "stop" check, and build() refuses those.
    """
    if mode not in MODES:
        raise FatxError(f"unknown mode {mode!r}; choose from {', '.join(MODES)}")
    layout = formatting.plan(size, preset or default_preset(size), f_size, g_size, cluster_sizes)
    with _Opened(sources, cancel) as o:
        fits, folders = _fit(o, {p.letter: p for p in layout.partitions}, make_folders)
        checks = (o.stops + fits + o.skipped() + [Check("warn", w) for w in layout.warnings]
                  + _look(o.trees, mode, make_folders, cancel))
        files = [f for t in o.trees.values() for f in t.files]
    paths = {k.strip().rstrip(":").upper(): os.path.abspath(v) for k, v in sources.items()}
    return BuildPlan(layout, paths, mode, folders, checks, len(files), sum(f[1] for f in files))


# ---- building

def _stamp(path):
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def _hash_disk(vol, rel, size, step):
    h, at = hashlib.sha256(), 0
    while at < size:
        data = vol.read(rel, at, min(_CHUNK, size - at))
        if not data:
            raise FatxError("it ends too early on the disk")
        h.update(data)
        at += len(data)
        step(0)
    return h.digest()


def _hash_source(source, rel, local, info, step):
    h, size = hashlib.sha256(), 0
    with _open(source, rel, local, info) as f:
        while data := f.read(_CHUNK):
            h.update(data)
            size += len(data)
            step(len(data))
    return size, h.digest()


def _verify(vol, letter, source, stamps, folders, job, report):
    """Compare every file on one partition with its source."""
    want = {}
    for rel, size, local, info in source.files if source else ():
        want[rel.lower()] = rel
        name, before = f"{letter}:{rel}", job.done

        def step(n, name=name):
            job.tick()
            job.add(n, name)
        step(0)
        now = _stamp(local or source.path)
        changed = now is None or now != stamps[local or source.path]
        try:
            have = vol.stat(rel)
            if have.is_dir or have.size != size:
                raise FatxError("it has another size on the disk")
            same = _hash_source(source, rel, local, info, step) == \
                (size, _hash_disk(vol, rel, size, step))
            changed = changed or _stamp(local or source.path) != now
            if changed:
                report.problems.append(f"{name}: the source changed during the build; the copy "
                                       f"{'matches it now' if same else 'does not match it'}")
            elif not same:
                report.problems.append(f"{name}: the copy differs from its source")
            else:
                report.files += 1
                report.bytes += size
        except Cancelled:
            raise
        except FatxError as e:
            report.problems.append(f"{name}: could not be verified: {e}"
                                   + ("; the source changed during the build" if changed else ""))
        job.at(before + size, name)
    dirs = {d.lower() for d in source.dirs} if source else set()
    dirs |= {path[2:].lower() for path in folders if path[0] == letter}
    have = _OnDisk(vol, job.cancel)
    found = {d.lower() for d in have.dirs}
    report.problems += [f"{letter}:{d}: this folder is missing on the disk"
                        for d in sorted(dirs - found)]
    for rel in [d for d in have.dirs if d.lower() not in dirs] + \
            [f for f, _ in have.files if f.lower() not in want]:
        report.problems.append(f"{letter}:{rel}: appeared in the source during the build and was "
                               "not verified")


def build(disk, plan, progress=None, cancel=None, *, wipe=False, clear_foreign=False):
    """ERASE the disk, lay it out, copy the files, add the folders and verify it all -> Report.

    The files are checked again before anything is erased. Whatever is found wrong afterwards is
    in Report.problems. If the build fails or is cancelled after the erasing began, the error says
    so. wipe and clear_foreign are as in formatting.apply(). Volumes obtained before are stale.
    """
    stops = [c.text for c in plan.checks if c.level == "stop"]
    if stops:
        raise FatxError(f"this cannot be built: {stops[0]}")
    if not disk.io.writable:
        raise ReadOnly("the disk is open read-only")
    if plan.layout.disk_size != disk.io.size:
        raise FatxError("this plan was made for a disk of another size")
    with _Opened(plan.sources, cancel) as o:
        targets = {p.letter: p for p in plan.partitions}
        fits, folders = _fit(o, targets, bool(plan.folders))
        # Only what the user was shown: folders that have since become unneeded or blocked drop out.
        folders = [f for f in folders if f in plan.folders]
        stops = [c.text for c in o.stops + fits if c.level == "stop"]
        if stops:
            raise FatxError(f"this cannot be built: {stops[0]}")
        stamps = {}
        for s in o.sources.values():
            for path in [s.path] if s.zip else [f[2] for f in s.files]:
                stamps[path] = _stamp(path)
        content = sum(s.total for s in o.sources.values())
        first = sum(s.total * (2 if s.zip else 1) for s in o.sources.values()) \
            + (disk.io.size if wipe else 0)
        job = formatting._Job(first + content, progress, cancel)
        report = Report(0, 0)
        try:
            report.skipped = formatting.apply(
                disk, plan.layout, wipe, plan.sources,
                lambda done, _total, name: job.at(min(done, first), name), cancel,
                clear_foreign=clear_foreign)
        except Cancelled:
            raise
        except FatxError as e:
            if getattr(e, "erased", False):
                raise FatxError(f"{e}; the old contents are already erased, so build again before "
                                "using the disk") from e
            raise
        try:
            for path in folders:
                try:
                    vol = disk.volume(path[0])
                    if not vol.exists(path[2:]):
                        vol.mkdir(path[2:])
                except FatxError as e:
                    report.problems.append(f"{path}: the folder could not be made: {e}")
            disk.flush()
            _drop_cache(disk.io._fd)
            disk.reload()   # verify what is on the disk, not what this program remembers
            job.at(first, "verifying")
            for p in plan.partitions:
                job.tick()
                vol = disk.volume(p.letter)
                try:
                    _verify(vol, p.letter, o.sources.get(p.letter), stamps, folders, job, report)
                    report.problems += [f"{p.letter}: {text}" for text in vol.check()]
                except Cancelled:
                    raise
                except FatxError as e:
                    report.problems.append(f"{p.letter}: could not be checked: {e}")
            report.checks = inspect_disk(disk, plan.mode, cancel)
        except Cancelled:
            raise Cancelled("cancelled; the files were written but not all of them were verified") \
                from None
    return report
