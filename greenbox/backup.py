"""Raw backups of a whole disk or of one partition."""
import errno
import hashlib
import os
import shutil
import stat

from .blockio import BlockIO, FatxError, ReadOnly
from .disk import LBA28_END, Disk, formatted_layout
from .fatx import Cancelled, Corrupt, Exists, NoSpace, Volume, _tick

_CHUNK = 4 << 20
_HOLE = 64 << 10
_ZEROS = bytes(_CHUNK)


def _is_zero(data):
    return data == (_ZEROS if len(data) == _CHUNK else _ZEROS[:len(data)])


class NewFile:
    """A file that appears under its name only once it is complete.

    Written as path + ".part"; leaving the with block without commit() removes it. Never replaces
    an existing file.
    """

    def __init__(self, path):
        self.path = os.path.abspath(os.fspath(path))
        self.part = self.path + ".part"
        if os.path.lexists(self.path):
            raise Exists(f"{self.path} already exists")
        try:
            fd = os.open(self.part, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_CLOEXEC, 0o666)
        except FileExistsError:
            raise Exists(f"{self.part} already exists; it is left over from a job that was cut off "
                         "or belongs to one still running") from None
        except OSError as e:
            raise FatxError(f"cannot create {self.path}: {e.strerror}") from e
        self.f = open(fd, "w+b", buffering=0)

    def write(self, data):
        with memoryview(data) as raw, raw.cast("B") as mv:
            done = 0
            try:
                while done < len(mv):
                    done += self.f.write(mv[done:])
            except OSError as e:
                raise self._error(e) from e

    def _error(self, e):
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            return NoSpace(f"there is no space left for {self.path}")
        if e.errno == errno.EFBIG:
            return FatxError(f"{self.path} is too large for the filesystem it is on")
        return FatxError(f"cannot write {self.path}: {e.strerror}")

    def sync(self):
        try:
            os.fsync(self.f.fileno())
        except OSError as e:
            raise self._error(e) from e

    def commit(self):
        self.sync()
        try:
            try:
                os.link(self.part, self.path)  # fails if the name was taken meanwhile
            except FileExistsError:
                raise Exists(f"{self.path} already exists") from None
            except OSError:  # a filesystem without hard links
                if os.path.lexists(self.path):
                    raise Exists(f"{self.path} already exists") from None
                os.rename(self.part, self.path)
            else:
                os.unlink(self.part)
            folder = os.open(os.path.dirname(self.path), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except OSError as e:
            if not os.path.lexists(self.path):
                raise self._error(e) from e
        self.f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if not self.f.closed:
            self.f.close()
            try:
                os.unlink(self.part)
            except OSError:
                pass


def _range(io, offset, size):
    if size is None:
        size = io.size - offset
    if offset < 0 or size <= 0 or offset + size > io.size:
        raise FatxError("that range is not on the disk")
    return size


def _drop_cache(fd):
    """So that verifying reads the disk and not the page cache."""
    try:
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
    except OSError:
        pass


def backup(io, dst_path, offset=0, size=None, sparse=True, verify=True, *,
           check_space=True, progress=None, cancel=None):
    """Copy size bytes at offset (default: everything) to the new file dst_path -> sha256 hex.

    The file gets its name only when it is complete and, with verify, has been read back.
    check_space asks for room for the full size, although a sparse copy may need far less.
    With verify, progress counts every byte twice.
    """
    size = _range(io, offset, size)
    total = size * 2 if verify else size
    name = os.path.basename(os.fspath(dst_path))
    with NewFile(dst_path) as out:
        try:
            free = shutil.disk_usage(os.path.dirname(out.path)).free
        except OSError as e:
            raise FatxError(f"cannot check the free space for {out.path}: {e.strerror}") from e
        if check_space and free < size:
            raise NoSpace(f"the backup may need {size:,} bytes but only {free:,} are free")
        digest, fd = hashlib.sha256(), out.f.fileno()
        try:
            os.ftruncate(fd, size)
        except OSError as e:
            raise out._error(e) from e
        pos = 0
        while pos < size:
            _tick(cancel)
            block = io.pread(offset + pos, min(_CHUNK, size - pos))
            digest.update(block)
            if not sparse:
                out.f.seek(pos)
                out.write(block)
            elif not _is_zero(block):
                with memoryview(block) as mv:
                    for a in range(0, len(mv), _HOLE):
                        piece = mv[a:a + _HOLE]
                        if piece != _ZEROS[:len(piece)]:
                            out.f.seek(pos + a)
                            out.write(piece)
            pos += len(block)
            if progress:
                progress(pos, total, name)
        want = digest.hexdigest()
        if verify:
            out.sync()
            _drop_cache(fd)
            if _hash_file(out.f, size, cancel, progress, size, total, name) != want:
                raise Corrupt("the backup does not match the disk; it was not kept")
        _tick(cancel)
        out.commit()
    return want


def _hash_file(f, size, cancel, progress, done, total, name):
    digest, pos = hashlib.sha256(), 0
    try:
        f.seek(0)
        while pos < size:
            _tick(cancel)
            block = f.read(min(_CHUNK, size - pos))
            if not block:
                raise FatxError(f"{name} is shorter than expected")
            digest.update(block)
            pos += len(block)
            if progress:
                progress(done + pos, total, name)
    except OSError as e:
        raise FatxError(f"cannot read {name}: {e.strerror}") from e
    return digest.hexdigest()


def _check_source(src, src_path, io, offset, size, whole, allow_smaller):
    """Refuse everything that cannot give a working result -> superblock offsets in the source."""
    lone = src.pread(0, 4) == b"FATX" if src.size >= 4096 else False
    if not whole or lone:
        if not lone:
            raise Corrupt(f"{src_path} is not a backup of a FATX partition")
        if src.size != size:
            raise FatxError(f"{src_path} holds {src.size:,} bytes but the partition has {size:,}; "
                            "a partition backup only fits a partition of the same size")
        Volume(src, 0, src.size)
        return [0]
    if src.size > size:
        raise NoSpace(f"{src_path} holds {src.size:,} bytes but the disk only has {size:,}")
    if src.size < size and not allow_smaller:
        raise FatxError(f"{src_path} holds {src.size:,} bytes, less than the {size:,} of the disk; "
                        "allow a smaller source if that is intended")
    disk = Disk(src)
    if not disk.looks_like_xbox:
        raise Corrupt(f"{src_path} is not a backup of an Xbox disk")
    supers = []
    for p in disk.partitions:
        if p.formatted:
            if src.size < size and p.offset + p.size > src.size:
                raise Corrupt(f"{src_path} is cut off: it ends inside partition {p.letter}")
            supers.append(p.offset)
    if src.size < size:
        before, after = formatted_layout(src), formatted_layout(src, size=size)
        lost = sorted(k for k in before if after.get(k) != before[k])
        if lost:
            raise FatxError(f"partition {', '.join(lost)} would be unreadable on this larger disk, "
                            "because without a partition table its size follows the disk size; "
                            f"write a partition table to {src_path} first")
    return supers


def restore(src_path, io, offset=0, size=None, verify=True, *, allow_smaller=False,
            sha256=None, progress=None, cancel=None):
    """Write a backup back -> sha256 hex of the backup.

    With offset and size: one partition, which must have exactly the size of the file. Without:
    the whole disk; the file may be smaller only with allow_smaller. The source is checked before
    the first write, against sha256 too if given. FATX signatures are cleared first and written
    last, so an interrupted restore shows unformatted partitions instead of damaged ones. Disk
    and Volume objects of io are stale afterwards; see Disk.reload().
    """
    if not io.writable:
        raise ReadOnly("the disk is open read-only")
    whole = offset == 0 and size in (None, io.size)
    size = _range(io, offset, size)
    name = os.path.basename(os.fspath(src_path))
    try:
        mode = os.stat(src_path).st_mode
    except OSError as e:
        raise FatxError(f"cannot open {src_path}: {e.strerror}") from e
    if not stat.S_ISREG(mode):
        raise FatxError(f"{src_path} is not a file")
    with BlockIO(src_path) as src, open(os.dup(src._fd), "rb", buffering=0) as raw:
        if not src.size:
            raise Corrupt(f"{src_path} is empty")
        supers = _check_source(src, src_path, io, offset, size, whole, allow_smaller)
        passes = 1 + bool(sha256) + bool(verify)
        n = src.size
        total, base = n * passes, 0
        if sha256:
            if _hash_file(raw, n, cancel, progress, 0, total, name) != sha256.strip().lower():
                raise Corrupt(f"{src_path} does not have the expected SHA-256; nothing was changed")
            base = n
        _tick(cancel)
        clear = {offset + o for o in supers}
        if whole:
            try:
                clear |= {o for o, _ in formatted_layout(io).values()}
            except FatxError:
                pass
            if n <= LBA28_END and LBA28_END + 4096 <= io.size:
                clear.add(LBA28_END)  # a leftover here would show up as partition G
        try:
            for o in sorted(clear):
                io.zero(o, 4096)
            io.flush()
            digest, pos, held = hashlib.sha256(), 0, {}
            while pos < n:
                _tick(cancel)
                block = src.pread(pos, min(_CHUNK, n - pos))
                digest.update(block)
                todo = block
                for o in supers:
                    a, b = max(o, pos), min(o + 4096, pos + len(block))
                    if a < b:
                        if todo is block:
                            todo = bytearray(block)
                        held[a] = block[a - pos:b - pos]
                        todo[a - pos:b - pos] = bytes(b - a)
                if _is_zero(todo):
                    io.zero(offset + pos, len(todo))
                else:
                    io.pwrite(offset + pos, todo)
                pos += len(block)
                if progress:
                    progress(base + pos, total, name)
            io.flush()
            for o, data in held.items():
                io.pwrite(offset + o, data)
            io.flush()
        except Cancelled:
            raise Cancelled("cancelled; the target is incomplete and must be restored again "
                            "or formatted") from None
        except FatxError as e:
            raise FatxError(f"the restore failed and the target is incomplete: {e}") from e
        want = digest.hexdigest()
        if sha256 and want != sha256.strip().lower():
            raise Corrupt(f"{src_path} changed while it was being restored")
        if verify:
            base += n
            if io._fd >= 0:
                _drop_cache(io._fd)
            back, pos = hashlib.sha256(), 0
            while pos < n:
                try:
                    _tick(cancel)
                except Cancelled:
                    raise Cancelled("everything was written, but checking it was cancelled") from None
                block = io.pread(offset + pos, min(_CHUNK, n - pos))
                back.update(block)
                pos += len(block)
                if progress:
                    progress(base + pos, total, name)
            if back.hexdigest() != want:
                raise Corrupt("the disk does not hold what was written to it; it may be failing")
    return want
