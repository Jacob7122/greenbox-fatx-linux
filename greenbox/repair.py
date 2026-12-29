"""Repairing a FATX volume, with a way back.

The whole repair first runs on an overlay in memory and is checked there. Only then is the undo
file written, and after that the disk. Undoing puts back every changed sector.
"""
import hashlib
import os
import struct
from dataclasses import dataclass

from .backup import NewFile
from .blockio import BlockIO, FatxError, ReadOnly
from .fatx import (_CHUNK, _DIRENT, _FORBIDDEN, ATTR_DIR, MAX_NAME, Cancelled, Corrupt, NoSpace,
                   Volume, _tick)

_SECTOR = 512
_MAGIC = b"GBXUNDO1"
_HEAD = struct.Struct("<8sQQQII")     # magic, partition offset and size, disk size, volume id, records
_RECORD = struct.Struct("<QI16s")     # disk offset, length, hash of what the repair wrote there


@dataclass(frozen=True)
class Fix:
    """kind: "marker" (allocation table header), "entry" (a directory entry is dropped), "name"
    (renamed), "chain" (a broken chain is cut to its readable part), "size" (length and chain are
    made to agree), "crosslink" (shared clusters are separated) or "orphans" (path "")."""
    kind: str
    path: str
    description: str


class _Overlay:
    """io with changes kept in memory, by sector."""
    writable = True

    def __init__(self, io):
        self.io, self.size, self.sectors = io, io.size, {}

    def pread(self, off, n):
        data = self.io.pread(off, n)
        first, last = off // _SECTOR, (off + n - 1) // _SECTOR
        if last - first < len(self.sectors):
            hits = [s for s in range(first, last + 1) if s in self.sectors]
        else:
            hits = [s for s in self.sectors if first <= s <= last]
        if hits:
            data = bytearray(data)
            for s in hits:
                a, b = max(off, s * _SECTOR), min(off + n, (s + 1) * _SECTOR)
                data[a - off:b - off] = self.sectors[s][a - s * _SECTOR:b - s * _SECTOR]
        return bytes(data)

    def pwrite(self, off, data):
        data = bytes(data)
        end = off + len(data)
        a, b = off // _SECTOR * _SECTOR, -(-end // _SECTOR) * _SECTOR
        old = self.pread(a, b - a)
        new = old[:off - a] + data + old[end - a:]
        for i in range(0, b - a, _SECTOR):
            if new[i:i + _SECTOR] != old[i:i + _SECTOR]:
                self.sectors[(a + i) // _SECTOR] = new[i:i + _SECTOR]

    def flush(self):
        pass

    def runs(self):
        """Changed ranges as (offset, new data)."""
        out = []
        for s in sorted(s for s, new in self.sectors.items()
                        if self.io.pread(s * _SECTOR, _SECTOR) != new):
            if out and out[-1][0] + len(out[-1][1]) == s * _SECTOR and len(out[-1][1]) < _CHUNK:
                out[-1][1].extend(self.sectors[s])
            else:
                out.append((s * _SECTOR, bytearray(self.sectors[s])))
        return out


class _Repair:
    """One pass over the volume. `chosen` None accepts every fix, else those (kind, path) keys."""

    def __init__(self, volume, chosen=None, progress=None, cancel=None):
        self.io = _Overlay(volume._io)
        self.v = Volume(self.io, volume.offset, volume.size)
        self.chosen, self.progress, self.cancel = chosen, progress, cancel
        self.fixes, self.left = [], False
        self.claimed = bytearray(self.v.total_clusters + 1)
        self.files = []     # (path, directory, slot, first cluster, size)
        self.shared = []    # (path, directory, slot, clusters kept, runs to copy)
        self.ends = []      # last clusters of files; set late, because others may still be walked
        self.copies = []    # (from cluster, to cluster, count)
        self.done = 0

    def _ok(self, kind, path, text):
        if self.chosen is not None and (kind, path) not in self.chosen:
            self.left = True
            return False
        self.fixes.append(Fix(kind, path, text))
        return True

    def _step(self, name):
        _tick(self.cancel)
        self.done += 1
        if self.progress:
            self.progress(self.done, self.done + len(self.stack), name)

    def _walk(self, first):
        """-> the readable part of a chain. A cluster marked bad does not belong to it."""
        chain = self.v._walk_chain(first)
        if chain.n and self.v._fat[chain.last] == self.v._bad_mark:
            chain.cut(chain.n - 1)
        return chain

    def _claim(self, chain):
        for c, k in chain.runs:
            self.claimed[c:c + k] = b"\1" * k

    def _crossing(self, chain, limit):
        """Index of the first of `limit` clusters that something else owns, or None."""
        for start, (c, k) in zip(chain.starts, chain.runs):
            if start >= limit:
                break
            hit = self.claimed.find(1, c, c + min(k, limit - start))
            if hit >= 0:
                return start + hit - c
        return None

    def run(self):
        v = self.v
        if v._fat[0] & 0xFFF8 != 0xFFF8 and self._ok(
                "marker", "", "the allocation table does not start with a FATX marker; it is put back"):
            v._set(0, v._end_mark - 7)
        self._folder("/", v._root, None, None)
        while self.stack:
            self._entries(*self.stack.pop())
        for item in self.files:
            self._file(*item)
        for c in self.ends:
            v._set(c, v._end_mark)
        self._orphans()

    # ---- folders; they are settled before files, so a file never takes a folder's clusters

    stack = ()

    def _plausible(self, first):
        """Could this cluster belong to a folder?"""
        v, good, bad = self.v, 0, 0
        block = self.io.pread(v._data + (first - 1) * v.cluster_size, v.cluster_size)
        for o in range(0, len(block), 64):
            n = block[o]
            if n in (0, 0xFF):
                break
            if n == 0xE5:
                continue
            start = int.from_bytes(block[o + 44:o + 48], "little")
            if n <= MAX_NAME and not block[o + 1] & ~0x37 and start <= v.total_clusters:
                good += 1
            else:
                bad += 1
        return bad <= good

    def _folder(self, path, first, parent, slot):
        """Settle the chain of a folder and queue it, or drop its entry."""
        v, root = self.v, parent is None
        if root:
            self.stack = []
        chain, reason = None, None
        if not 1 <= first <= v.total_clusters:
            reason = "points to no valid cluster"
        elif self.claimed[first]:
            reason = "loops back to or duplicates another folder"
        else:
            chain = self._walk(first)
            if not chain.n:
                reason = "lies in a cluster marked bad"
            elif not self._plausible(first):
                reason = "does not contain a folder any more"
        if reason:
            if root:
                raise Corrupt(f"the root folder {reason}; this cannot be repaired")
            if self._ok("entry", path, f"the folder {reason}; its entry is removed"):
                v._drop_slot(parent, slot, parent.shown[slot])
            elif chain:
                self._claim(chain)
            return
        problem, cross = chain.problem, self._crossing(chain, chain.n)
        if cross is not None:
            kind, text = "crosslink", "the folder runs into another folder; it is cut there"
        elif problem:
            kind, text = "chain", f"the folder's cluster chain {problem}; it is cut to its readable part"
        else:
            kind = None
        if kind:
            if self._ok(kind, path, text):
                if cross is not None:
                    chain.cut(cross)
                v._set(chain.last, v._end_mark)
            elif problem:
                self._claim(chain)
                return
        self._claim(chain)
        self.stack.append((path, first))

    def _entries(self, path, first):
        v = self.v
        self._step(path)
        v._chains.clear()
        try:
            d = _Folder(v._load_dir(first))
        except FatxError as e:
            raise Corrupt(f"{path}: {e}") from e
        bad = [i for i in range(len(d.raw) // 64) if MAX_NAME < d.raw[i * 64] != 0xE5]
        if bad and self._ok("entry", path, f"{len(bad)} unreadable directory entries are removed"):
            for slot in bad:
                v._put_slot(d, slot, b"\xe5" + d.raw[slot * 64 + 1:slot * 64 + 64])
        for name, slot in list(d.names.values()):
            f = _DIRENT.unpack_from(d.raw, slot * 64)
            here = path.rstrip("/") + "/" + name
            if f[2][:f[0]] != name.encode("latin-1"):
                self._name(d, slot, here, f[2][:f[0]])
            if f[1] & ATTR_DIR:
                self._folder(here, f[3], d, slot)
            else:
                self.files.append((here, d, slot, f[3], f[4]))

    def _name(self, d, slot, path, raw):
        base = "".join(c if " " <= c < "\x7f" and c not in _FORBIDDEN else "_"
                       for c in raw.decode("latin-1"))
        base = "_" * len(base) if base in (".", "..") else base
        new, n, old = base, 0, d.shown[slot]
        taken = {x.lower() for s, x in d.shown.items() if s != slot}
        while new.lower() in taken:
            n += 1
            new = f"{base[:MAX_NAME - 1 - len(str(n))]}~{n}"
        if self._ok("name", path, f"the name is unsafe or used twice; it becomes {new}"):
            entry = bytearray(d.raw[slot * 64:slot * 64 + 64])
            entry[0] = len(new)
            entry[2:44] = new.encode("ascii").ljust(42, b"\xff")
            self.v._put_slot(d, slot, entry)
            d.names.pop(old.lower(), None)
            d.names[new.lower()] = (new, slot)
            d.shown[slot] = new

    # ---- files

    def _file(self, path, d, slot, first, size):
        self._step(path)
        v, bpc = self.v, self.v.cluster_size
        want = -(-size // bpc)
        if not first:
            if size and self._ok("size", path, f"{size:,} bytes long but has no data; it becomes empty"):
                v._update(d, slot, size=0)
            return
        chain = self._walk(first)
        if not size:
            if chain.problem or chain.n != 1 or self.claimed[first]:
                if self._ok("chain", path, "an empty file with a broken or needless cluster chain; "
                                           "the chain is dropped"):
                    v._update(d, slot, first=0)
                    return
            self._claim(chain)
            return
        keep, asked = min(chain.n, want), []
        if chain.n < want:
            why = f"cluster chain {chain.problem}" if chain.problem else "cluster chain ends too early"
            asked.append(("chain" if chain.problem else "size",
                          f"{why}; the file is cut from {size:,} to {keep * bpc:,} bytes"))
        elif chain.problem:
            asked.append(("chain", f"cluster chain {chain.problem} after the end of the file; "
                                   "nothing of the file is lost"))
        elif chain.n > want:
            asked.append(("size", f"has {chain.n - want} clusters more than it needs; they are freed"))
        cross = self._crossing(chain, keep)
        if cross is not None:
            asked.append(("crosslink", "shares clusters with another file or folder; it gets its own "
                                       f"copy of {keep - cross} clusters"))
        if not asked:
            self._claim(chain)
            return
        if self.chosen is not None and any((k, path) not in self.chosen for k, _ in asked):
            self.left = True    # these depend on each other
            self._claim(chain)
            return
        for kind, text in asked:
            self._ok(kind, path, text)
        chain.cut(keep)
        size = min(size, keep * bpc)
        if cross is None:
            if keep:
                self.ends.append(chain.last)
            self._claim(chain)
            v._update(d, slot, first=chain.first, size=size)
            return
        tail = chain.cut(cross)
        self._claim(chain)
        v._update(d, slot, size=size)
        self.shared.append((path, d, slot, chain, tail))

    # ---- free space

    def _orphans(self):
        v, fat, found, step = self.v, self.v._fat, [], 4096
        for a in range(1, v.total_clusters + 1, step):
            b = min(a + step, v.total_clusters + 1)
            if fat[a:b].count(0) != b - a:
                found += [c for c in range(a, b)
                          if fat[c] and fat[c] != v._bad_mark and not self.claimed[c]]
        if not found:
            return
        text = (f"{len(found):,} clusters ({len(found) * v.cluster_size:,} bytes) are marked as used "
                "but belong to no file; they are freed")
        if self.left:
            # what looks orphaned may belong to something that was left broken
            if self.chosen is not None and ("orphans", "") in self.chosen:
                raise FatxError("orphaned clusters can only be freed together with all other fixes")
            return
        if self._ok("orphans", "", text):
            for c in found:
                v._set(c, 0)

    def separate(self):
        """Give each file that shares clusters a copy of its own."""
        v, fat, pos = self.v, self.v._fat, 1
        stop = v.total_clusters + 1
        for *_, tail in self.shared:    # still to be read, even where no file keeps them
            for c, k in tail:
                self.claimed[c:c + k] = b"\1" * k
        for path, d, slot, chain, tail in self.shared:
            last, first = chain.last if chain.n else 0, 0
            for src, count in tail:
                for c in range(src, src + count):
                    try:
                        pos = fat.index(0, pos, stop)
                        while self.claimed[pos]:
                            pos = fat.index(0, pos + 1, stop)
                    except ValueError:
                        raise NoSpace(f"there is not enough free space to separate {path}; "
                                      "nothing was changed") from None
                    self.claimed[pos] = 1
                    if last:
                        v._set(last, pos)
                    v._set(pos, v._end_mark)
                    first, last = first or pos, pos
                    if self.copies and self.copies[-1][0] + self.copies[-1][2] == c \
                            and self.copies[-1][1] + self.copies[-1][2] == pos:
                        self.copies[-1][2] += 1
                    else:
                        self.copies.append([c, pos, 1])
            if not chain.n:
                v._update(d, slot, first=first)
        v._flush_fat()


class _Folder:
    """A loaded directory that also knows the shown name of each slot."""

    def __init__(self, d):
        self.chain, self.raw, self.end = d.chain, d.raw, d.end
        self.names, self.deleted = dict(d.names), d.deleted
        self.shown = {slot: name for name, slot in d.names.values()}


def _usable(volume):
    if volume.truncated:
        raise ReadOnly("the image is incomplete, so it cannot be repaired")


def plan(volume, progress=None, cancel=None):
    """What a repair would do -> [Fix]; changes nothing, and [] means nothing needs repair."""
    _usable(volume)
    with volume._lock:
        job = _Repair(volume, None, progress, cancel)
        job.run()
    return job.fixes


def apply(volume, fixes, undo_path, progress=None, cancel=None):
    """Carry out fixes from plan() -> the Fixes done.

    Everything a change overwrites goes to the new file undo_path first. A failure or cancel
    after that puts the old contents back. Fixes of one file that depend on each other are done
    together or not at all, and orphans are only freed if everything else is fixed too.
    """
    _usable(volume)
    if volume.read_only:
        raise ReadOnly("the disk is open read-only")
    fixes = list(fixes)
    with volume._lock:
        now = _Repair(volume, None, None, cancel)
        now.run()
        if not set(fixes) <= set(now.fixes):
            raise FatxError("the volume has changed since the repair was planned; plan it again")
        if not fixes:
            return []
        chosen = {(f.kind, f.path) for f in fixes}
        job = _Repair(volume, chosen, None, cancel)
        job.run()
        job.separate()
        if not job.fixes:
            raise FatxError("the chosen fixes depend on others that were not chosen")
        before = volume.check()
        after = Volume(job.io, volume.offset, volume.size).check()
        if after and (not job.left or len(after) > len(before)):
            raise Corrupt("this damage cannot be repaired; nothing was changed: " + "; ".join(after[:3]))
        _write(volume, job, undo_path, progress, cancel)
    return job.fixes


def _write(volume, job, undo_path, progress, cancel):
    io, bpc, over = volume._io, volume.cluster_size, job.io

    def pieces():
        """(offset, function giving the new data, length), in the order they are written."""
        most = max(1, _CHUNK // bpc)
        for src, dst, count in job.copies:
            for i in range(0, count, most):
                n = min(most, count - i) * bpc
                at = volume._data + (src + i - 1) * bpc
                yield volume._data + (dst + i - 1) * bpc, (lambda at=at, n=n: over.pread(at, n)), n
        for off, data in changed:   # the allocation table lies before all directories
            yield off, (lambda data=data: bytes(data)), len(data)

    changed = over.runs()
    todo = list(pieces())
    total, done = 2 * sum(n for _, _, n in todo), 0
    digest = hashlib.sha256()
    with NewFile(undo_path) as out:
        def put(data):
            digest.update(data)
            out.write(data)
        put(_HEAD.pack(_MAGIC, volume.offset, volume.size, io.size, volume.volume_id, len(todo)))
        for off, new, n in todo:
            _tick(cancel)
            put(_RECORD.pack(off, n, hashlib.blake2b(new(), digest_size=16).digest()))
            put(io.pread(off, n))
            done += n
            if progress:
                progress(done, total, "saving undo data")
        out.write(digest.digest())
        _tick(cancel)
        out.commit()
    try:
        flushed = False
        for off, new, n in todo:
            _tick(cancel)
            if off < volume._data and not flushed:
                io.flush()  # copied data before anything refers to it
                flushed = True
            io.pwrite(off, new())
            done += n
            if progress:
                progress(done, total, "repairing")
        io.flush()
    except BaseException as e:
        try:
            undo(io, undo_path, force=True)
        except FatxError as e2:
            raise FatxError(f"the repair failed ({e}) and so did going back ({e2}); "
                            f"undo it later with {undo_path}") from e
        try:
            os.unlink(undo_path)
        except OSError:
            pass
        if isinstance(e, Cancelled):
            raise Cancelled("cancelled; everything was put back") from None
        if isinstance(e, FatxError):
            raise FatxError(f"the repair failed and everything was put back: {e}") from e
        raise
    finally:
        volume.reload()


def undo(io, undo_path, *, force=False, progress=None, cancel=None):
    """Put back what a repair changed, byte for byte. The undo file is kept.

    Refuses a damaged undo file, another disk, and, unless force is given, a disk where the
    repaired places have changed since. Volume and Disk objects of io are stale afterwards.
    """
    if not io.writable:
        raise ReadOnly("the disk is open read-only")
    with BlockIO(undo_path) as f:
        bad = Corrupt(f"{undo_path} is not a complete Greenbox undo file")
        if f.size < _HEAD.size + 32 or f.pread(0, 8) != _MAGIC:
            raise bad
        digest, pos, end = hashlib.sha256(), 0, f.size - 32
        while pos < end:
            _tick(cancel)
            block = f.pread(pos, min(_CHUNK, end - pos))
            digest.update(block)
            pos += len(block)
        if digest.digest() != f.pread(end, 32):
            raise bad
        _, offset, size, disk, volume_id, count = _HEAD.unpack(f.pread(0, _HEAD.size))
        if disk != io.size or offset + size > io.size or \
                io.pread(offset, 8) != struct.pack("<4sI", b"FATX", volume_id):
            raise FatxError(f"{undo_path} belongs to another disk, or the partition was formatted since")
        records, pos = [], _HEAD.size
        for _ in range(count):
            if pos + _RECORD.size > end:
                raise bad
            off, n, new = _RECORD.unpack(f.pread(pos, _RECORD.size))
            pos += _RECORD.size
            if pos + n > end or off < offset or off + n > offset + size:
                raise bad
            records.append((off, n, new, pos))
            pos += n
        total, done = sum(r[1] for r in records), 0
        if not force:
            for off, n, new, at in records:
                _tick(cancel)
                have = io.pread(off, n)
                if hashlib.blake2b(have, digest_size=16).digest() != new and have != f.pread(at, n):
                    raise FatxError("the partition was changed after the repair; undoing it now "
                                    "could damage newer files. Force it only if the "
                                    "repair itself was cut off, for example by a power failure")
        for off, n, _, at in reversed(records):
            io.pwrite(off, f.pread(at, n))
            done += n
            if progress:
                progress(done, total, "undoing")
        io.flush()
