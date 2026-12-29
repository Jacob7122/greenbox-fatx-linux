"""The partition table in sector 0. Nothing here touches the contents of a partition."""
from dataclasses import dataclass, field

from .backup import NewFile
from .blockio import BlockIO, FatxError, ReadOnly
from .disk import (_TABLE_ENTRY, F_START, FIXED, IN_USE, LABELS, MIN_PARTITION, SECTOR,
                   TABLE_LABELS, TABLE_MAGIC, TABLE_ORDER, Disk, formatted_layout)
from .fatx import MAX_NAME, Corrupt, NoSpace, Volume

_MAX_SECTORS = 0xFFFFFFFF


@dataclass
class TableEntry:
    letter: str
    label: str
    offset: int
    size: int
    in_use: bool


@dataclass
class Table:
    entries: list
    warnings: list = field(default_factory=list)


def _parse(sector, disk_size=None):
    if not sector.startswith(TABLE_MAGIC):
        return None
    table = Table([])
    for i, letter in enumerate(TABLE_ORDER):
        name, flags, start, count, _ = _TABLE_ENTRY.unpack_from(sector, 48 + i * 32)
        label = "".join(c if " " <= c <= "~" else " " for c in name.decode("latin-1")).strip()
        table.entries.append(TableEntry(letter, label or LABELS.get(letter, letter), start * SECTOR,
                                        count * SECTOR, bool(flags & IN_USE)))
    used = [e for e in table.entries if e.in_use]
    for i, e in enumerate(used):
        if not e.size:
            table.warnings.append(f"{e.letter}: has no size")
        if e.offset < FIXED["X"][0]:
            table.warnings.append(f"{e.letter}: starts inside the reserved area")
        if disk_size is not None and e.offset + e.size > disk_size:
            table.warnings.append(f"{e.letter}: runs past the end of the disk")
        if e.letter in FIXED and (e.offset, e.size) != FIXED[e.letter]:
            table.warnings.append(f"{e.letter}: is not at its standard place")
        for o in used[:i]:
            if e.offset < o.offset + o.size and o.offset < e.offset + e.size:
                table.warnings.append(f"{e.letter}: overlaps {o.letter}")
    return table


def read(io):
    """-> Table with all 14 entries, or None if sector 0 holds no table."""
    if io.size < SECTOR:
        return None
    return _parse(io.pread(0, SECTOR), io.size)


def save(io, path):
    """Copy sector 0, table or not, to the new file path -> the 512 bytes."""
    if io.size < SECTOR:
        raise FatxError("the disk is too small to have a partition table")
    sector = io.pread(0, SECTOR)
    with NewFile(path) as out:
        out.write(sector)
        out.commit()
    return sector


def _sound(io, offset, size):
    """Is the root folder where a partition of this size has it? (Its place follows the size.)"""
    try:
        v = Volume(io, offset, size)
        ahead, slot = v._data - 64, io.pread(v._data, 64)
        return (v._fat[1] != 0 and io.pread(ahead, 64) != b"\xff" * 64
                and (1 <= slot[0] <= MAX_NAME or slot[0] == 0xE5 or slot == b"\xff" * 64))
    except FatxError:
        return False


def _replace(io, sector, backup_path, force):
    """Save the old sector, then write the new one -> the old sector."""
    if not io.writable:
        raise ReadOnly("the disk is open read-only")
    if io.pread(0, 4) == b"FATX":
        raise FatxError("this is a single partition, not a whole disk; it has no partition table")
    if not force:
        before, after = formatted_layout(io), formatted_layout(io, sector0=sector)
        lost = sorted(k for k in before if after.get(k) != before[k]
                      # a wrong size now, put right by the new table, is no loss
                      and not (k in after and not _sound(io, *before[k]) and _sound(io, *after[k])))
        if lost:
            raise FatxError(f"partition {', '.join(lost)} would become unreadable, because its place "
                            "or size would change; nothing was written")
    old = save(io, backup_path)
    io.pwrite(0, sector)
    io.flush()
    return old


def restore(path, io, *, backup_path, force=False):
    """Write a saved sector back; the present one goes to the new file backup_path first.

    An all-zero sector (a disk without a table) is accepted, anything else only with force.
    force also permits making formatted partitions unreadable. -> the old sector
    """
    with BlockIO(path) as f:
        if f.size != SECTOR:
            raise Corrupt(f"{path} is not a saved partition table (it must have {SECTOR} bytes)")
        sector = f.pread(0, SECTOR)
    table = _parse(sector, io.size)
    if not force:
        if table is None and any(sector):
            raise Corrupt(f"{path} does not contain an Xbox partition table")
        if table and table.warnings:
            raise Corrupt(f"the table in {path} does not fit this disk: " + "; ".join(table.warnings))
    return _replace(io, sector, backup_path, force)


def write_standard(io, f_size=None, g_size=None, *, backup_path, force=False):
    """Write a table with the standard partitions, F and G; the old sector goes to backup_path.

    None keeps F or G as the disk has it now (F: else all the room there is; G: else none);
    0 leaves it out. Partitions are not formatted. Unless force is given, refuses a layout that
    would make a formatted partition unreadable. -> the old sector
    """
    if (f_size or 0) < 0 or (g_size or 0) < 0:
        raise FatxError("partition sizes cannot be negative")
    disk = Disk(io)
    if not disk.looks_like_xbox:
        raise FatxError("this is not an Xbox disk; format it instead")
    room = io.size - F_START
    if room < 0:
        raise NoSpace(f"an Xbox disk needs at least {F_START:,} bytes")
    now = {p.letter: (p.offset, p.size) for p in disk.partitions
           if p.letter in "FG" and (p.formatted or p.from_table)}
    if f_size is not None:
        f = (F_START, f_size)
    elif "F" in now:
        f = now["F"]
    else:
        end = now["G"][0] if g_size is None and "G" in now else io.size - (g_size or 0)
        f = (F_START, max(0, end - F_START))
        if f[1] < MIN_PARTITION:
            f = (F_START, 0)
    f = (f[0], min(f[1] // SECTOR, _MAX_SECTORS) * SECTOR)
    if g_size is None and "G" in now and now["G"][0] >= f[0] + f[1]:
        g = now["G"]
    else:
        g = (f[0] + f[1], (g_size or 0) // SECTOR * SECTOR)
    for letter, asked, got in (("F", f_size, f), ("G", g_size, g)):
        if asked and got[1] < MIN_PARTITION:
            raise FatxError(f"partition {letter} is too small")
        if got[1] and got[0] + got[1] > io.size:
            raise NoSpace(f"partition {letter} does not fit on the disk")
        if got[1] and (got[0] // SECTOR > _MAX_SECTORS or got[1] // SECTOR > _MAX_SECTORS):
            raise FatxError("the partition table cannot describe partitions beyond 2 TB")
    sector = bytearray(SECTOR)
    sector[:16] = TABLE_MAGIC
    for i, (o, s) in enumerate([FIXED[c] for c in "ECXYZ"] + [f, g]):
        _TABLE_ENTRY.pack_into(sector, 48 + i * 32, TABLE_LABELS[i].encode().ljust(16),
                               IN_USE if s else 0, o // SECTOR if s else 0, s // SECTOR, 0)
    return _replace(io, bytes(sector), backup_path, force)


def remove(io, *, backup_path, force=False):
    """Zero sector 0 after saving it to backup_path. The console then derives F from the disk
    size, so this is refused, unless force is given, if F or G would not survive. -> old sector"""
    if read(io) is None:
        raise FatxError("the disk has no partition table")
    return _replace(io, bytes(SECTOR), backup_path, force)
