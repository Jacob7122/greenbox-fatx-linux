"""Bounded, locked random access to an image file or an already opened device."""
import fcntl
import os
import stat


class FatxError(Exception):
    """Base of every error the engine raises on purpose."""


class ReadOnly(FatxError):
    pass


_ZEROS = bytes(1 << 20)


class BlockIO:
    """path_or_fd: a path, or an open descriptor (which this object then owns and closes).

    Never grows the file: access outside [0, size) raises FatxError.
    """

    def __init__(self, path_or_fd, writable=False, size=None):
        self._fd = -1
        self.writable = bool(writable)
        owned = not isinstance(path_or_fd, int)
        try:
            if owned:
                self.path = os.fspath(path_or_fd)
                mode = os.stat(self.path).st_mode
                flags = os.O_RDWR if writable else os.O_RDONLY
                if writable and stat.S_ISBLK(mode):
                    flags |= os.O_EXCL  # the kernel refuses this while the disk is mounted
                if not (stat.S_ISREG(mode) or stat.S_ISBLK(mode)):
                    raise FatxError(f"{self.path} is not a disk or an image file")
                fd = os.open(self.path, flags)
            else:
                fd = path_or_fd
                self.path = f"fd:{fd}"
                if writable and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE != os.O_RDWR:
                    raise ReadOnly("the descriptor was not opened for writing")
        except OSError as e:
            raise FatxError(f"cannot open {self.path}: {e.strerror}") from e
        try:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if writable else fcntl.LOCK_SH) | fcntl.LOCK_NB)
            except BlockingIOError:
                raise FatxError(f"{self.path} is in use by another program") from None
            st = os.fstat(fd)
            real = st.st_size if stat.S_ISREG(st.st_mode) else os.lseek(fd, 0, os.SEEK_END)
            if size is None:
                size = real
            elif real:
                size = min(size, real)
        except BaseException as e:
            if owned:
                os.close(fd)
            if isinstance(e, OSError):
                raise FatxError(f"cannot open {self.path}: {e.strerror}") from e
            raise
        self.size = size
        self._fd = fd

    def _bounds(self, off, n):
        if self._fd < 0:
            raise FatxError("the disk is closed")
        if off < 0 or n < 0 or off + n > self.size:
            raise FatxError(f"access past the end of the disk (offset {off:#x}, {n} bytes)")

    def pread(self, off, n):
        self._bounds(off, n)
        parts = []
        try:
            while n:
                b = os.pread(self._fd, n, off)
                if not b:
                    raise FatxError(f"unexpected end of disk at {off:#x}")
                parts.append(b)
                off += len(b)
                n -= len(b)
        except OSError as e:
            raise FatxError(f"read error at {off:#x}: {e.strerror}") from e
        return parts[0] if len(parts) == 1 else b"".join(parts)

    def pwrite(self, off, data):
        if not self.writable:
            raise ReadOnly("the disk is open read-only")
        with memoryview(data) as raw, raw.cast("B") as mv:
            n = len(mv)
            self._bounds(off, n)
            done = 0
            try:
                while done < n:
                    done += os.pwrite(self._fd, mv[done:], off + done)
            except OSError as e:
                raise FatxError(f"write error at {off + done:#x}: {e.strerror}") from e

    def zero(self, off, n):
        """Zero a range, skipping parts that already are (keeps sparse images sparse)."""
        while n > 0:
            k = min(n, len(_ZEROS))
            z = _ZEROS if k == len(_ZEROS) else _ZEROS[:k]
            if self.pread(off, k) != z:
                self.pwrite(off, z)
            off += k
            n -= k

    def flush(self):
        if self.writable and self._fd >= 0:
            try:
                os.fsync(self._fd)
            except OSError as e:
                raise FatxError(f"could not flush the disk: {e.strerror}") from e

    def close(self):
        if self._fd >= 0:
            try:
                self.flush()
            finally:
                fd, self._fd = self._fd, -1
                os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
