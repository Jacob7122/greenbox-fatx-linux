"""Format presets, wiping, preloading files, and memory units."""
import os
import stat
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime

from .blockio import BlockIO, FatxError, ReadOnly
from .disk import (F_START, FIXED, FIXED_CLUSTER, LABELS, LBA28_END, MIN_PARTITION, MIN_UNIT, SECTOR,
                   UNIT_SECTOR)
from .fatx import (_CHUNK, MAX_FILE, BadName, Cancelled, Corrupt, Exists, NoSpace, NotFound,
                   Volume, _geometry, _tick, check_name, default_cluster_size, plan_tree)

PRESETS = {
    "stock": "Original partitions only (no F or G)",
    "f-only-no-table": "F up to the 137 GB limit, without a partition table",
    "table-split": "Partition table, the extra space split evenly between F and G",
    "table-f-max": "Partition table, all the extra space in F",
    "table-custom": "Partition table with sizes you choose for F and G",
}
_MAX_BYTES = 0xFFFFFFFF * SECTOR
_MAX_ENTRIES = 500_000
_MU_CLUSTERS = (4 << 10, 8 << 10, 16 << 10)


@dataclass
class PlannedPartition:
    letter: str
    label: str
    offset: int
    size: int
    cluster_size: int


@dataclass
class Plan:
    preset: str
    disk_size: int
    write_table: bool
    partitions: list
    warnings: list = field(default_factory=list)

    def partition(self, letter):
        letter = letter.strip().rstrip(":").upper()
        for p in self.partitions:
            if p.letter == letter:
                return p
        raise NotFound(f"the new layout has no partition {letter}")


def _check_cluster(letter, size, bpc):
    if letter in FIXED and bpc != FIXED_CLUSTER:
        raise FatxError(f"partition {letter} must use 16 KB clusters")
    if bpc & (bpc - 1) or not 512 <= bpc <= 512 << 10:
        raise FatxError(f"invalid cluster size {bpc}")
    if _geometry(size, bpc)[2] < 1:
        raise FatxError(f"partition {letter} is too small")


def plan(size, preset, f_size=None, g_size=None, cluster_sizes=None):
    """What formatting a disk of size bytes would create; touches nothing -> Plan.

    f_size and g_size are for "table-custom" (None: F gets the rest, no G; 0: leave out).
    cluster_sizes: {"F": bytes, "G": bytes}, else chosen by partition size.
    """
    if preset not in PRESETS:
        raise FatxError(f"unknown preset {preset!r}; choose from {', '.join(PRESETS)}")
    if preset != "table-custom" and (f_size is not None or g_size is not None):
        raise FatxError("sizes for F and G need the preset table-custom")
    if (f_size or 0) < 0 or (g_size or 0) < 0:
        raise FatxError("partition sizes cannot be negative")
    room = size - F_START
    if room < 0:
        raise NoSpace(f"an Xbox disk needs at least {F_START:,} bytes")
    table, warnings, g = preset.startswith("table"), [], 0
    if preset == "stock":
        f = 0
        if room >= MIN_PARTITION:
            warnings.append(f"{room:,} bytes after the original partitions stay unused")
    elif preset == "f-only-no-table":
        f = max(0, min(room, LBA28_END - F_START))
        if size > LBA28_END:
            warnings.append(f"{size - LBA28_END:,} bytes beyond the 137 GB limit stay unused")
    elif preset == "table-split":
        f = g = min(room // 2, _MAX_BYTES) // 4096 * 4096
    else:
        g = (g_size or 0) // 4096 * 4096
        f = max(0, min(room - g, _MAX_BYTES)) if f_size is None else f_size
        f = f // 4096 * 4096
    if preset in ("table-f-max", "table-custom") and f_size is None and f < MIN_PARTITION:
        f = 0
    for letter, asked, got in (("F", f_size or preset in ("f-only-no-table", "table-split"), f),
                               ("G", g_size or preset == "table-split", g)):
        if asked and got < MIN_PARTITION:
            raise FatxError(f"there is not enough room for partition {letter}")
    if max(f, g) > _MAX_BYTES:
        raise FatxError("the partition table cannot describe partitions beyond 2 TB")
    if f + g > room:
        raise NoSpace(f"F and G need {f + g:,} bytes but only {room:,} are left")
    if table and g and F_START + f > _MAX_BYTES:
        raise FatxError("the partition table cannot describe partitions beyond 2 TB")
    if table and room - f - g >= MIN_PARTITION:
        warnings.append(f"{room - f - g:,} bytes at the end of the disk stay unused")

    chosen = {k.strip().rstrip(":").upper(): v for k, v in (cluster_sizes or {}).items() if v}
    parts = [PlannedPartition(c, LABELS[c], *FIXED[c], FIXED_CLUSTER) for c in "CEXYZ"]
    for letter, offset, length in (("F", F_START, f), ("G", F_START + f, g)):
        if length:
            parts.append(PlannedPartition(letter, LABELS[letter], offset, length,
                                          default_cluster_size(length)))
    result = Plan(preset, size, table, parts, warnings)
    for letter, bpc in chosen.items():
        result.partition(letter).cluster_size = bpc
    for p in parts:
        _check_cluster(p.letter, p.size, p.cluster_size)
        if p.cluster_size > 64 << 10:
            warnings.append(f"{p.letter} uses {p.cluster_size >> 10} KB clusters, which needs a "
                            "BIOS that supports them")
        elif p.cluster_size < default_cluster_size(p.size):
            warnings.append(f"{p.letter} uses smaller clusters than usual for its size; the console "
                            "may corrupt or refuse it")
    if table:
        warnings.append("the console needs a BIOS that reads partition tables")
    if F_START + f + g > LBA28_END:
        warnings.append("space beyond 137 GB needs a BIOS with LBA48 support")
    return result


# ---- preloading

class _Source:
    """A checked folder or zip whose contents will become the root of a partition."""

    def __init__(self, path, cancel=None):
        self.path, self.skipped, self.zip = os.path.realpath(path), [], None
        try:
            if os.path.isdir(self.path):
                self.dirs, files = plan_tree(self.path, self.skipped, cancel)
                self.files = [(rel, size, local, None) for local, rel, size in files]
            elif os.path.isfile(self.path):
                try:
                    self.zip = zipfile.ZipFile(self.path)
                    self._list_zip()
                except BaseException:
                    self.close()
                    raise
            else:
                raise NotFound(f"{path} is neither a folder nor a zip file")
        except (zipfile.BadZipFile, NotImplementedError, ValueError) as e:
            raise Corrupt(f"{path} is not a usable zip file: {e}") from e
        except OSError as e:
            raise FatxError(f"cannot read {e.filename or path}: {e.strerror or e}") from e
        for rel, size, _, _ in self.files:
            if size > MAX_FILE:
                self.close()
                raise FatxError(f"{rel} is larger than 4 GB, which FATX cannot store")

    def _list_zip(self):
        infos = self.zip.infolist()
        if len(infos) > _MAX_ENTRIES:
            raise Corrupt(f"{self.path} has too many entries")
        kinds, files = {}, []   # lower-case path -> (path, is_dir)

        def claim(rel, is_dir):
            old = kinds.setdefault(rel.lower(), (rel, is_dir))
            if old != (rel, is_dir):
                raise BadName(f"{rel!r} in the zip clashes with {old[0]!r}")

        packed = 0
        for info in infos:
            raw = info.orig_filename
            kind = stat.S_IFMT(info.external_attr >> 16) if info.create_system == 3 else 0
            is_dir = raw.endswith("/")
            parts = (raw[:-1] if is_dir else raw).split("/")
            if "\\" in raw or "\0" in raw or any(p in ("", ".", "..") for p in parts):
                raise BadName(f"{raw!r} in the zip is not a safe relative path")
            for p in parts:
                check_name(p)
            if kind not in (0, stat.S_IFREG, stat.S_IFDIR) or (kind == stat.S_IFDIR) > is_dir:
                raise BadName(f"{raw!r} in the zip is a link or special file")
            if info.flag_bits & 1:
                raise Corrupt(f"{raw!r} in the zip is encrypted")
            for i in range(1, len(parts)):
                claim("/" + "/".join(parts[:i]), True)
            rel = "/" + "/".join(parts)
            if is_dir:
                if info.file_size:
                    raise Corrupt(f"{raw!r} in the zip is a folder with data")
                claim(rel, True)
                continue
            if rel.lower() in kinds:
                raise BadName(f"{raw!r} is in the zip twice")
            claim(rel, False)
            packed += info.compress_size
            files.append((rel, info.file_size, None, info))
        size = os.fstat(self.zip.fp.fileno()).st_size
        full = sum(f[1] for f in files)
        if packed > size or (full > 256 << 20 and full > 500 * size):
            raise Corrupt(f"{self.path} looks like a zip bomb; not using it")
        # Parents first, so that they can be made in this order.
        self.dirs = sorted((rel for rel, is_dir in kinds.values() if is_dir),
                           key=lambda r: r.count("/"))
        self.files = files

    def check_fit(self, p):
        """Raise NoSpace unless an empty partition like p can hold everything."""
        bpc, per_dir = p.cluster_size, {}
        for rel in [*self.dirs, *(f[0] for f in self.files)]:
            up = rel.rpartition("/")[0]
            per_dir[up] = per_dir.get(up, 0) + 1
        need = sum(-(-f[1] // bpc) for f in self.files)
        need += sum(max(1, -(-per_dir.get(r, 0) * 64 // bpc)) for r in ["", *self.dirs])
        have = _geometry(p.size, bpc)[2]
        if need > have:
            raise NoSpace(f"{self.path} needs {need * bpc:,} bytes but partition {p.letter} "
                          f"only holds {have * bpc:,}")

    @property
    def total(self):
        return sum(f[1] for f in self.files)

    def test(self, job):
        """Unpack a zip once without keeping anything, to catch damage before the format."""
        if not self.zip:
            return
        for rel, size, _, info in self.files:
            with self._open(rel, info) as f:
                left = size
                while left:
                    job.tick()
                    n = len(f.read(min(_CHUNK, left)))
                    if not n:
                        raise Corrupt(f"{rel} in the zip is shorter than it claims")
                    left -= n
                    job.add(n, rel)
                f.finish()

    def _open(self, rel, info):
        return _ZipReader(self.zip, rel, info)

    def load(self, vol, job):
        for rel in self.dirs:
            job.tick()
            vol.mkdir(rel)
        for rel, size, local, info in self.files:
            before = job.done

            def show(done, _total, _name, rel=rel, before=before):
                job.at(before + done, rel)
            job.tick()
            if self.zip:
                try:
                    when = datetime(*info.date_time)
                except ValueError:
                    when = None
                with self._open(rel, info) as f:
                    vol.put_stream(f, rel, size, when, cancel=job.cancel, progress=show)
                    f.finish()
            else:
                try:
                    vol._inject_file(local, rel, size, 0, size, show, job.cancel, False)
                except OSError as e:
                    raise FatxError(f"cannot read {local}: {e.strerror}") from e
            job.at(before + size, rel)
        vol.flush()

    def close(self):
        if self.zip:
            self.zip.close()


class _ZipReader:
    """One zip member with every decoding error turned into Corrupt."""

    def __init__(self, archive, rel, info):
        self.rel = rel
        self.f = self._try(archive.open, info)

    def _try(self, call, *args):
        try:
            return call(*args)
        except FatxError:
            raise
        except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError,
                ValueError, OSError) as e:
            raise Corrupt(f"{self.rel} in the zip is damaged: {e}") from e
        except Exception as e:  # lzma and zstd have their own error classes
            raise Corrupt(f"{self.rel} in the zip is damaged: {e}") from e

    def read(self, n):
        return self._try(self.f.read, n)

    def readinto(self, buf):
        return self._try(self.f.readinto, buf)

    def finish(self):
        """Reading past the end makes zipfile check the CRC."""
        if self.read(1):
            raise Corrupt(f"{self.rel} in the zip is longer than it claims")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.f.close()


class _Job:
    def __init__(self, total, progress, cancel):
        self.total, self.progress, self.cancel, self.done = total, progress, cancel, 0

    def tick(self):
        _tick(self.cancel)

    def at(self, done, name):
        self.done = done
        if self.progress:
            self.progress(done, self.total, name)

    def add(self, n, name):
        self.at(self.done + n, name)


def _wipe(io, offset, size, job):
    end = offset + size
    while offset < end:
        job.tick()
        n = min(_CHUNK, end - offset)
        io.zero(offset, n)
        offset += n
        job.add(n, "wiping")


def _run(io, sources, wipe_range, targets, do_format, get_volume, progress, cancel,
         clear_foreign=False):
    """Check the sources, then wipe, format and load them -> links left out."""
    size = wipe_range[1] if wipe_range else 0
    total = size + sum(s.total * (2 if s.zip else 1) for s in sources.values())
    job, started = _Job(total, progress, cancel), False
    try:
        for letter, s in sources.items():
            s.check_fit(targets[letter])
            s.test(job)
        job.tick()
        started = True
        if clear_foreign:
            io.zero(0, 0x80000)
            io.zero(io.size - 0x20000, 0x20000)
        if wipe_range:
            io.pwrite(wipe_range[0], bytes(4096))
            _wipe(io, *wipe_range, job)
        do_format()
        for letter, s in sources.items():
            s.load(get_volume(letter), job)
    except Cancelled:
        if started:
            raise Cancelled("cancelled; the old contents are already erased, so format again "
                            "before using it") from None
        raise
    except FatxError as e:
        e.erased = started  # lets the caller say whether the old contents are gone
        raise
    return [x for s in sources.values() for x in s.skipped]


def _open_sources(preload, cancel):
    sources = {}
    try:
        for letter, path in (preload or {}).items():
            key = letter.strip().rstrip(":").upper()
            if key in sources:
                raise FatxError(f"partition {key} is named twice")
            sources[key] = _Source(path, cancel)
        return sources
    except BaseException:
        for s in sources.values():
            s.close()
        raise


def apply(disk, plan, wipe=False, preload=None, progress=None, cancel=None, *,
          clear_foreign=False):
    """Erase the whole disk and lay it out as planned -> [links and special files left out].

    preload: {letter: folder or zip} whose contents go into the root of that partition. All of
    them are checked completely before anything is erased. wipe zeroes the whole disk first.
    clear_foreign removes what would keep marking it as a PC disk: signatures of btrfs and others
    near the start, of GPT and RAID at the end.
    """
    if not disk.io.writable:
        raise ReadOnly("the disk is open read-only")
    if plan.disk_size != disk.io.size:
        raise FatxError("this plan was made for a disk of another size")
    sources = _open_sources(preload, cancel)
    try:
        targets = {k: plan.partition(k) for k in sources}
        sizes = {p.letter: p.size for p in plan.partitions}

        def do_format():
            f, g = sizes.get("F", 0), sizes.get("G", 0)
            if plan.write_table:
                disk.format_disk(f, g)
            else:
                disk.format_disk(None if f else 0, None, write_table=False)
            for p in plan.partitions:
                if disk.volume(p.letter).cluster_size != p.cluster_size:
                    disk.format_partition(p.letter, p.cluster_size)
            made = {p.letter: (p.offset, p.size) for p in disk.partitions if p.formatted}
            if made != {p.letter: (p.offset, p.size) for p in plan.partitions}:
                raise FatxError("the disk was not laid out as planned; format it again")
        return _run(disk.io, sources, (0, disk.io.size) if wipe else None, targets, do_format,
                    disk.volume, progress, cancel, clear_foreign)
    finally:
        for s in sources.values():
            s.close()


def format_partition(disk, letter, cluster_size=None, wipe=False, preload=None, progress=None,
                     cancel=None):
    """Like apply() for one existing partition; preload is one folder or zip."""
    if not disk.io.writable:
        raise ReadOnly("the disk is open read-only")
    p = disk.partition(letter)
    size = disk._declared[p.letter]
    if p.offset + size > disk.io.size:
        raise FatxError(f"the disk is too small to hold all of partition {p.letter}")
    bpc = cluster_size or (FIXED_CLUSTER if p.letter in FIXED else default_cluster_size(size))
    _check_cluster(p.letter, size, bpc)
    if bpc < disk.sector:
        raise FatxError("memory units need clusters of at least 4 KB")
    target = PlannedPartition(p.letter, p.label, p.offset, size, bpc)
    sources = _open_sources({p.letter: preload} if preload else None, cancel)
    try:
        return _run(disk.io, sources, (p.offset, size) if wipe else None, {p.letter: target},
                    lambda: disk.format_partition(p.letter, bpc), disk.volume, progress, cancel)
    finally:
        for s in sources.values():
            s.close()


# ---- memory units

def format_memory_unit(io, cluster_size=None, *, clear_foreign=False):
    """Make the whole of io, an image or a USB stick, one FATX partition, erasing it.

    The default of 16 KB clusters is what consoles write (github.com/mborgerson/fatx/issues/57).
    UNVERIFIED: whether a console accepts 4 and 8 KB. clear_foreign also removes PC signatures.
    """
    if not io.writable:
        raise ReadOnly("the disk is open read-only")
    bpc = cluster_size or 16 << 10
    if bpc not in _MU_CLUSTERS:
        raise FatxError("memory units use clusters of 4, 8 or 16 KB")
    if io.size >= F_START:
        raise FatxError("this is too large for a memory unit; the limit is 8 GB")
    if io.size < MIN_UNIT:
        raise FatxError("a memory unit needs at least 256 KB")
    if clear_foreign:  # as cmd_format does: btrfs and others near the start, GPT and RAID at the end
        io.zero(0, min(io.size, 0x80000))
        io.zero(io.size - 0x20000, 0x20000)
    Volume.format(io, 0, io.size, bpc, UNIT_SECTOR)


def create_memory_unit(path, size, cluster_size=None):
    """Create a sparse image of a memory unit; refuses an existing path. See format_memory_unit."""
    try:
        with open(path, "xb") as f:
            f.truncate(size)
    except FileExistsError:
        raise Exists(f"{path} already exists") from None
    except (OSError, ValueError, OverflowError) as e:
        if isinstance(e, OSError) and not os.path.lexists(path):
            raise FatxError(f"cannot create {path}: {e.strerror}") from e
        os.unlink(path)
        raise FatxError(f"cannot create {path}: {getattr(e, 'strerror', None) or e}") from e
    try:
        with BlockIO(path, writable=True) as io:
            format_memory_unit(io, cluster_size)
    except BaseException:
        os.unlink(path)
        raise
    return path
