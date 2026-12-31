"""Partition layout of an original Xbox hard disk or disk image."""
import os
import struct
import threading
from dataclasses import dataclass

from .blockio import BlockIO, FatxError
from .fatx import Corrupt, Exists, NoSpace, NotFound, ReadOnly, Volume, sector_size

SECTOR = 512
FIXED = {
    "X": (0x80000, 0x2EE00000),
    "Y": (0x2EE80000, 0x2EE00000),
    "Z": (0x5DC80000, 0x2EE00000),
    "C": (0x8CA80000, 0x1F400000),
    "E": (0xABE80000, 0x1312D6000),
}
F_START = 0x1DD156000
LBA28_END = 0x0FFFFFFF * SECTOR
TABLE_MAGIC = b"****PARTINFO****"
IN_USE = 0x80000000
TABLE_ORDER = "ECXYZFGHIJKLMN"
TABLE_LABELS = ("XBOX DATA", "XBOX SHELL", "XBOX GAME SWAP 1", "XBOX GAME SWAP 2", "XBOX GAME SWAP 3",
                "XBOX F", "XBOX G")
LABELS = {"X": "Cache X", "Y": "Cache Y", "Z": "Cache Z", "C": "System", "E": "Data",
          "F": "Extended F", "G": "Extended G", "FATX": "FATX partition"}
FIXED_CLUSTER = 16 << 10
MIN_PARTITION = 1 << 20
MIN_UNIT = 256 << 10
UNIT_SECTOR = 4096
_TABLE_ENTRY = struct.Struct("<16sIIII")


@dataclass
class Partition:
    """size is what the layout declares. An unformatted partition is clamped to the disk; a formatted
    one keeps its declared size even in a cut-off image, since the FATX geometry depends on it."""
    letter: str
    offset: int
    size: int
    label: str
    formatted: bool
    from_table: bool


class Disk:
    """Takes ownership of io."""

    def __init__(self, io: BlockIO):
        self.io = io
        self._lock = threading.RLock()
        self._volumes = {}
        self._scan()

    def reload(self):
        """Look at the disk again after a restore, table change or undo. Volumes handed out
        earlier are stale; ask volume() for new ones."""
        with self._lock:
            self._volumes.clear()
            self._scan()

    def _has_fatx(self, offset):
        try:
            return self.io.pread(offset, 4096)[:4] == b"FATX"
        except FatxError:
            return False

    def _read_table(self):
        """-> {letter: (offset, size, label)} or None"""
        if self.io.size < SECTOR:
            return None
        sector = self.io.pread(0, SECTOR)
        if not sector.startswith(TABLE_MAGIC):
            return None
        found = {}
        for i, letter in enumerate(TABLE_ORDER):
            name, flags, start, count, _ = _TABLE_ENTRY.unpack_from(sector, 48 + i * 32)
            offset, size = start * SECTOR, count * SECTOR
            if not flags & IN_USE or not count or offset < FIXED["X"][0]:
                continue
            if any(offset < o + s and o < offset + size for o, s, _ in found.values()):
                continue  # overlapping entries would let one partition overwrite another
            label = "".join(c if " " <= c <= "~" else " " for c in name.decode("latin-1")).strip()
            found[letter] = (offset, size, label or LABELS.get(letter, letter))
        return found

    def _scan(self):
        size = self.io.size
        self._declared, self.has_table, self.sector = {}, False, SECTOR
        if self._has_fatx(0):
            self.partitions = [Partition("FATX", 0, size, LABELS["FATX"], True, False)]
            self._declared["FATX"] = size
            self.sector = sector_size(self.io, 0, size)
            return
        table = self._read_table()
        self.has_table = table is not None
        layout = dict(table or {})
        for letter, (o, s) in FIXED.items():
            if letter not in layout and not any(o < b + n and b < o + s for b, n, _ in layout.values()):
                layout[letter] = (o, s, LABELS[letter])
        if table is None:
            f_size = min(size, LBA28_END) - F_START
            if f_size >= MIN_PARTITION:
                layout["F"] = (F_START, f_size, LABELS["F"])
            if self._has_fatx(LBA28_END):
                layout["G"] = (LBA28_END, size - LBA28_END, LABELS["G"])
        self.partitions = []
        for letter in "CEXYZFGHIJKLMN":
            if letter not in layout or layout[letter][0] >= size:
                continue
            o, s, label = layout[letter]
            formatted = self._has_fatx(o)
            self._declared[letter] = s
            self.partitions.append(Partition(letter, o, s if formatted else min(s, size - o), label,
                                             formatted, bool(table) and letter in table))
        if MIN_UNIT <= size < F_START and not self.looks_like_xbox:
            # Too small for a hard disk, so a blank memory unit or USB stick.
            self.partitions = [Partition("FATX", 0, size, LABELS["FATX"], False, False)]
            self._declared, self.sector = {"FATX": size}, UNIT_SECTOR

    @property
    def looks_like_xbox(self):
        """False for blank images and for disks of other machines."""
        if self.has_table or any(p.formatted for p in self.partitions):
            return True
        return self.io.size >= 0x800 and self.io.pread(0x600, 4) == b"BRFR"

    def partition(self, letter):
        key = letter.strip().rstrip(":").upper()
        for p in self.partitions:
            if p.letter == key:
                return p
        raise NotFound(f"there is no partition {key}")

    def volume(self, letter):
        with self._lock:
            p = self.partition(letter)
            if p.letter not in self._volumes:
                if not p.formatted:
                    raise Corrupt(f"partition {p.letter} is not formatted")
                self._volumes[p.letter] = Volume(self.io, p.offset, p.size)
            return self._volumes[p.letter]

    def format_partition(self, letter, cluster_size=None):
        with self._lock:
            if not self.io.writable:
                raise ReadOnly("the disk is open read-only")
            p = self.partition(letter)
            size = self._declared[p.letter]
            if p.offset + size > self.io.size:
                raise FatxError(f"the disk is too small to hold all of partition {p.letter}")
            if p.letter in FIXED:
                if cluster_size not in (None, FIXED_CLUSTER):
                    raise FatxError(f"partition {p.letter} must use 16 KB clusters")
                cluster_size = FIXED_CLUSTER
            self._volumes.pop(p.letter, None)
            try:
                Volume.format(self.io, p.offset, size, cluster_size, self.sector)
            finally:
                p.formatted = self._has_fatx(p.offset)

    def format_disk(self, f_size=None, g_size=None, write_table=True):
        """Erase everything and lay out a new Xbox disk.

        f_size None gives F all the space G does not take; 0 leaves F out. G exists only if g_size
        is given. Without a table the console derives F from the disk size, so sizes other than
        0 need one.
        """
        with self._lock:
            if not self.io.writable:
                raise ReadOnly("the disk is open read-only")
            room = self.io.size - F_START
            if room < 0:
                raise NoSpace(f"an Xbox disk needs at least {F_START:,} bytes")
            if (f_size or 0) < 0 or (g_size or 0) < 0:
                raise FatxError("partition sizes cannot be negative")
            if not write_table and (f_size or g_size):
                raise FatxError("custom partition sizes need a partition table")
            g = (g_size or 0) // 4096 * 4096
            if f_size is None:
                f = (min(max(0, room - g), 0xFFFFFFFF * SECTOR) if write_table
                     else min(room, LBA28_END - F_START))
                f = f // 4096 * 4096 if write_table else f
                f = 0 if f < MIN_PARTITION else f
            else:
                f = f_size // 4096 * 4096
            for name, asked, got in (("F", f_size, f), ("G", g_size, g)):
                if asked and got < MIN_PARTITION:
                    raise FatxError(f"partition {name} is too small")
            if f + g > room:
                raise NoSpace(f"F and G need {f + g:,} bytes but only {room:,} are left")
            layout = [(*FIXED[c],) for c in "ECXYZ"] + [(F_START, f), (F_START + f, g)]
            if any(s and (o // SECTOR > 0xFFFFFFFF or s // SECTOR > 0xFFFFFFFF) for o, s in layout):
                raise FatxError("the partition table cannot describe partitions beyond 2 TB")

            self._volumes.clear()
            for o in {F_START, LBA28_END}:  # stale superblocks would show up as partitions
                if o + 4096 <= self.io.size:
                    self.io.zero(o, 4096)
            head = bytearray(3 * SECTOR)  # also clears any PC partition table
            if write_table:
                head[:16] = TABLE_MAGIC
                for i, (o, s) in enumerate(layout):
                    _TABLE_ENTRY.pack_into(head, 48 + i * 32, TABLE_LABELS[i].encode().ljust(16),
                                           IN_USE if s else 0, o // SECTOR if s else 0, s // SECTOR, 0)
            self.io.pwrite(0, head)
            self.io.pwrite(3 * SECTOR, b"BRFR".ljust(SECTOR, b"\0"))
            self._scan()
            for p in self.partitions:
                if p.letter in FIXED or f:
                    self.format_partition(p.letter)
            self._scan()

    def flush(self):
        with self._lock:
            for v in self._volumes.values():
                v.flush()
            self.io.flush()

    def close(self):
        with self._lock:
            try:
                self.flush()
            finally:
                self._volumes.clear()
                self.io.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def create_image(path, size, f_size=None, g_size=None, write_table=True):
    """Create a sparse, formatted disk image; refuses an existing path."""
    if size < F_START:
        raise NoSpace(f"an Xbox disk image needs at least {F_START:,} bytes")
    try:
        with open(path, "xb") as f:
            f.truncate(size)
    except FileExistsError:
        raise Exists(f"{path} already exists") from None
    except OSError as e:
        if os.path.lexists(path):
            os.unlink(path)
        raise FatxError(f"cannot create {path}: {e.strerror}") from e
    try:
        with Disk(BlockIO(path, writable=True)) as d:
            d.format_disk(f_size, g_size, write_table)
    except BaseException:
        os.unlink(path)
        raise
    return path


class _View:
    """io, seen as if its first sector or its size were different."""
    writable = False

    def __init__(self, io, sector0, size):
        self._io, self._head = io, sector0
        self.size = io.size if size is None else size

    def pread(self, off, n):
        if off < 0 or n < 0 or off + n > self.size:
            raise FatxError("access past the end of the disk")
        have = max(0, min(n, self._io.size - off))
        data = bytearray((self._io.pread(off, have) if have else b"").ljust(n, b"\0"))
        if self._head is not None and off < len(self._head):
            part = self._head[off:off + n]
            data[:len(part)] = part
        return bytes(data)


def formatted_layout(io, sector0=None, size=None):
    """{letter: (offset, size)} of the formatted partitions, optionally as it would be with
    another first sector or another disk size."""
    return {p.letter: (p.offset, p.size) for p in Disk(_View(io, sector0, size)).partitions
            if p.formatted}
