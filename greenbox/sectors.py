"""Looking at raw sectors. Nothing here writes."""
from .blockio import FatxError
from .fatx import _tick

SECTOR = 512
_CHUNK = 4 << 20


def read(io, lba, count=1):
    """count sectors starting at lba, as bytes."""
    if lba < 0 or count < 0:
        raise FatxError("sector numbers cannot be negative")
    if (lba + count) * SECTOR > io.size:
        raise FatxError(f"the disk ends at sector {io.size // SECTOR:,}")
    return io.pread(lba * SECTOR, count * SECTOR)


def hexdump(data, base=0):
    """Classic 16-column dump; base is the byte offset shown for the first byte."""
    lines = []
    for i in range(0, len(data), 16):
        row = bytes(data[i:i + 16])
        text = "".join(chr(b) if 0x20 <= b < 0x7F else "." for b in row)
        halves = f"{row[:8].hex(' '):<23}  {row[8:].hex(' '):<23}"
        lines.append(f"{base + i:010x}  {halves}  |{text}|")
    return "\n".join(lines)


def find(io, pattern, start=0, end=None, progress=None, cancel=None):
    """Byte offset of the first match at or after start, or None. pattern: bytes."""
    pattern = bytes(pattern)
    if not pattern:
        raise FatxError("nothing to search for")
    if len(pattern) > _CHUNK:
        raise FatxError("the search pattern is too long")
    end = io.size if end is None else min(end, io.size)
    if start < 0:
        raise FatxError("negative offset")
    pos, keep = start, b""
    while pos < end:
        _tick(cancel)
        block = io.pread(pos, min(_CHUNK, end - pos))
        hay = keep + block
        hit = hay.find(pattern)
        if hit >= 0:
            return pos - len(keep) + hit
        pos += len(block)
        keep = hay[-(len(pattern) - 1):] if len(pattern) > 1 else b""
        if progress:
            progress(pos - start, end - start, "searching")
    return None
