"""Finding deleted files and copying them to the PC. The Xbox volume is never written.

Deleting on FATX keeps the directory entry (except the length of its name) and clears the
cluster chain, so only the first cluster and the size of a file are still known. Everything here
assumes the file was stored in one piece; nothing on the disk can prove that it was.
"""
import os
from dataclasses import dataclass, field
from datetime import datetime

from .backup import NewFile
from .blockio import FatxError
from .fatx import (_CHUNK, _DIRENT, ATTR_DIR, MAX_NAME, BadName, Corrupt, Exists, _tick,
                   _unpack_time, check_name)

_KNOWN_ATTRS = 0x37
_MAX_FOUND = 1_000_000


@dataclass
class Deleted:
    """chance: "good" if every cluster the file would cover is free and claimed by no other deleted
    item, "partial" if some are not, "poor" if its first cluster is in use again. "good" is still
    a guess: a file that was in several pieces cannot be told apart. children is filled for
    folders whose contents were still readable; scan() also lists them on their own."""
    name: str
    path_hint: str
    size: int
    first_cluster: int
    is_dir: bool
    modified: datetime | None
    chance: str
    children: list = field(default_factory=list, repr=False)


def _clusters(volume, size):
    return -(-size // volume.cluster_size)


def _parse(volume, raw):
    """-> (deleted, first, size, name, is_dir, modified) of a directory slot, or None for junk."""
    f = _DIRENT.unpack(raw)
    n, attr, name, first, size = f[:5]
    is_dir = bool(attr & ATTR_DIR)
    if n == 0xE5:
        name = name.split(b"\xff", 1)[0].split(b"\0", 1)[0]
    elif 1 <= n <= MAX_NAME:
        name = name[:n]
    else:
        return None
    try:
        name = check_name(name.decode("ascii"))
    except (UnicodeDecodeError, BadName):
        return None
    if attr & ~_KNOWN_ATTRS or first > volume.total_clusters or size > volume.total_bytes:
        return None
    if (is_dir and (size or not first)) or (size and not first):
        return None
    return n == 0xE5, first, size, name, is_dir, _unpack_time(f[5], f[6])


def _dead_folder(volume, first):
    """Slots of a deleted folder that starts at the free cluster first, or None if it is gone."""
    slots, c, bpc = [], first, volume.cluster_size
    if volume._fat[first] != 0:
        return None
    while c <= volume.total_clusters and volume._fat[c] == 0:
        block = volume._io.pread(volume._data + (c - 1) * bpc, bpc)
        here, ended = [], False
        for o in range(0, bpc, 64):
            if block[o] in (0, 0xFF):
                ended = True
                break
            item = _parse(volume, block[o:o + 64])
            if item is None:
                return slots if c > first else None  # not (or no longer) a folder
            here.append(item)
        if not here and c == first and block[:64].strip(b"\xff"):
            return None  # zeros or data; a real empty folder starts with FF
        slots += here
        if ended or len(slots) > _MAX_FOUND:
            return slots
        c += 1
    return slots


def scan(volume, progress=None, cancel=None):
    """-> [Deleted], folders before their contents."""
    with volume._lock:
        total = volume.total_clusters
        live, dead = {}, []     # first cluster -> what is there; (parent path, parent, parsed slot)
        stack, seen, done = [volume._root_entry()], {volume._root}, 0
        while stack:
            _tick(cancel)
            here = stack.pop()
            done += 1
            if progress:
                progress(done, done + len(stack), here.path)
            try:
                d = volume._load_dir(here.first_cluster)
            except FatxError:
                continue  # damaged; repair reports those
            for name, slot in d.names.values():
                e = volume._entry(d, name, slot, here.path)
                if e.first_cluster:
                    live[e.first_cluster] = (e.name.lower(), e.is_dir, e.size)
                if e.is_dir and e.first_cluster not in seen:
                    seen.add(e.first_cluster)
                    stack.append(e)
            for slot in sorted(d.deleted):
                item = _parse(volume, bytes(d.raw[slot * 64:slot * 64 + 64]))
                if item:
                    dead.append((here.path.rstrip("/"), None, item))

        found, known, followed = [], set(), set()
        dead.reverse()
        while dead and len(found) < _MAX_FOUND:
            _tick(cancel)
            base, parent, (_, first, size, name, is_dir, when) = dead.pop()
            path = f"{base}/{name}"
            if first and live.get(first) == (name.lower(), is_dir, size):
                continue  # moved, not deleted
            if (path.lower(), first, size) in known:
                continue
            known.add((path.lower(), first, size))
            item = Deleted(name, path, size, first, is_dir, when, "good")
            found.append(item)
            if parent:
                parent.children.append(item)
            if not is_dir:
                continue
            slots = None
            if first not in followed:
                followed.add(first)
                try:
                    slots = _dead_folder(volume, first)
                except FatxError:
                    pass
            if slots is None:
                item.chance = "poor"
            else:
                dead += [(path, item, s) for s in reversed(slots)]

        # Two deleted items cannot both own a cluster, so neither claim is trusted.
        starts, spans = {}, []
        for item in found:
            n = 1 if item.is_dir else _clusters(volume, item.size)
            if n and not (item.is_dir and item.chance == "poor"):
                spans.append((item.first_cluster, n, item))
                starts.setdefault(item.first_cluster, []).append(item)
        fat = volume._fat
        spans.sort(key=lambda s: s[:2])
        reach, owner = 0, None
        for first, n, item in spans:
            _tick(cancel)
            if first < reach:
                for x in (item, owner):
                    if not x.is_dir:
                        x.chance = "partial"
            if first + n > reach:
                reach, owner = first + n, item
        for first, n, item in spans:
            if item.is_dir:
                continue
            if fat[first] != 0:
                item.chance = "poor"
            elif first + n > total + 1 or fat[first:first + n].count(0) != n:
                item.chance = "partial"
        return found


def recover(volume, deleted, local_dst, progress=None, cancel=None):
    """Copy a Deleted item (a folder with everything found in it) to the new path local_dst.

    Clusters that belong to other files now are left as zeros. Items of which nothing is left are
    not created. -> list of warnings, one per item that is not whole or may not be
    """
    dst = os.fspath(local_dst)
    if os.path.lexists(dst):
        raise Exists(f"{dst} already exists")
    jobs, stack = [], [(deleted, dst)]
    while stack:
        item, target = stack.pop()
        jobs.append((item, target))
        names = set()
        for child in item.children:
            name = check_name(child.name)
            while name.lower() in names:
                name += "~"
            names.add(name.lower())
            stack.append((child, os.path.join(target, name)))
    total, done, notes = sum(i.size for i, _ in jobs), 0, []
    try:
        for item, target in jobs:
            _tick(cancel)
            if item.is_dir:
                if item.chance == "poor":
                    notes.append(f"{item.path_hint}: the contents of this folder are gone")
                os.mkdir(target)
                continue
            _recover_file(volume, item, target, notes, done, total, progress, cancel)
            done += item.size
    except OSError as e:
        raise FatxError(f"cannot write {e.filename or dst}: {e.strerror}") from e
    if not deleted.is_dir and not os.path.lexists(dst):
        raise Corrupt(notes[-1])
    return notes


def _recover_file(volume, item, target, notes, done, total, progress, cancel):
    n, bpc = _clusters(volume, item.size), volume.cluster_size
    first, end = item.first_cluster, item.first_cluster + n
    with NewFile(target) as out:
        os.ftruncate(out.f.fileno(), item.size)
        lost, c = 0, first
        while c < end:
            _tick(cancel)
            k = min(max(1, _CHUNK // bpc), end - c)
            with volume._lock:  # checked and read together, in case the volume is in use
                free = [x <= volume.total_clusters and volume._fat[x] == 0 for x in range(c, c + k)]
                at = 0
                while at < k:
                    run = at + 1
                    while run < k and free[run] == free[at]:
                        run += 1
                    if free[at]:
                        pos = (c + at - first) * bpc
                        size = min((run - at) * bpc, item.size - pos)
                        data = volume._io.pread(volume._data + (c + at - 1) * bpc, size)
                        out.f.seek(pos)
                        out.write(data)
                    else:
                        lost += run - at
                    at = run
            c += k
            if progress:
                progress(done + min(item.size, (c - first) * bpc), total, item.name)
        if n and lost == n:
            notes.append(f"{item.path_hint}: nothing is left of it; other files use its space")
            return
        out.commit()
    if lost:
        notes.append(f"{item.path_hint}: {lost} of {n} clusters are used by other files now and "
                     "were filled with zeros")
    elif item.chance != "good":
        notes.append(f"{item.path_hint}: may be mixed with the data of another deleted file")
    if item.modified:
        try:
            t = item.modified.timestamp()
            os.utime(target, (t, t))
        except (OSError, OverflowError, ValueError):
            pass
