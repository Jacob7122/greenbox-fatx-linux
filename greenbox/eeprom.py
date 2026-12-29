"""Reading an original Xbox EEPROM backup, to unlock that console's own disk.

Nothing here talks to hardware and nothing writes an EEPROM. Keys are left out
of repr() and of every error message.

Sources, checked December 2026 (facts only, no code taken):
  layout, checksums, region and video values   https://xboxdevwiki.net/EEPROM
  decryption steps, password from key + drive  https://xboxdevwiki.net/Hard_Drive
  per-version hash states: the same values in four published tools,
    github.com/Ernegien/XboxEepromEditor (Cryptography/HmacSha1.cs)
    github.com/mborgerson/xbeeprom (XKSHA1.cpp)
    github.com/Ryzee119/xbox_eeprom (xbox_eeprom.c)
    github.com/LasDesu/XboxHDkey (BootHddKey.c)
  model before serial in the password: LasDesu/XboxHDkey (main.c)
"""
from __future__ import annotations

import hmac
import re
import struct
from dataclasses import dataclass, field

from .fatx import FatxError

SIZE = 256

# The console hashes with HMAC-SHA1 under a secret 16-byte key. What is
# published is the SHA-1 state after the inner and the outer key block, which
# does the same job. One pair for each generation of the console.
_STATES = {
    "debug": ((0x85F9E51A, 0xE04613D2, 0x6D86A50C, 0x77C32E3C, 0x4BD717A4),
              (0x5D7A9C6B, 0xE1922BEB, 0xB82CCDBC, 0x3137AB34, 0x486B52B3)),
    "1.0": ((0x72127625, 0x336472B9, 0xBE609BEA, 0xF55E226B, 0x99958DAC),
            (0x76441D41, 0x4DE82659, 0x2E8EF85E, 0xB256FACA, 0xC4FE2DE8)),
    "1.1-1.5": ((0x39B06E79, 0xC9BD25E8, 0xDBC6B498, 0x40B4389D, 0x86BBD7ED),
                (0x9B49BED3, 0x84B430FC, 0x6B8749CD, 0xEBFE5FE5, 0xD96E7393)),
    "1.6": ((0x8058763A, 0xF97D4E0E, 0x865A9762, 0x8A3D920D, 0x08995B2C),
            (0x01075307, 0xA2F1E037, 0x1186EEEA, 0x88DA9992, 0x168A5609)),
}

_REGIONS = {1: "North America", 2: "Japan", 4: "Europe and Australia",
            0x80000000: "Manufacturing"}
_VIDEO = {0: "Not set", 0x00400100: "NTSC-M", 0x00400200: "NTSC-J",
          0x00800300: "PAL-I", 0x00400400: "PAL-M"}


@dataclass
class Eeprom:
    version: str | None         # None when the protected part cannot be read
    serial: str
    mac: str
    region: str | None          # None together with version
    video: str
    checksums_ok: bool          # both plain sections; not needed for the key
    hdd_key: bytes | None = field(repr=False)
    online_key: bytes = field(repr=False)


def _rol(x: int, n: int) -> int:
    return (x << n | x >> (32 - n)) & 0xFFFFFFFF


def _compress(state: tuple, block: bytes) -> tuple:
    """One SHA-1 block (FIPS 180-4). hashlib cannot start from a given state."""
    w = list(struct.unpack(">16I", block))
    for i in range(16, 80):
        w.append(_rol(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1))
    a, b, c, d, e = state
    for i, word in enumerate(w):
        if i < 20:
            f, k = b & c | ~b & d, 0x5A827999
        elif i < 40:
            f, k = b ^ c ^ d, 0x6ED9EBA1
        elif i < 60:
            f, k = b & c | b & d | c & d, 0x8F1BBCDC
        else:
            f, k = b ^ c ^ d, 0xCA62C1D6
        a, b, c, d, e = (_rol(a, 5) + f + e + k + word) & 0xFFFFFFFF, a, _rol(b, 30), c, d
    return tuple((x + y) & 0xFFFFFFFF for x, y in zip(state, (a, b, c, d, e)))


def _finish(state: tuple, data: bytes) -> bytes:
    """SHA-1 of data (under 56 bytes) that follows one block already hashed."""
    block = data + b"\x80" + bytes(55 - len(data)) + struct.pack(">Q", 512 + 8 * len(data))
    return struct.pack(">5I", *_compress(state, block))


def _console_hash(states: tuple, data: bytes) -> bytes:
    inner, outer = states
    return _finish(outer, _finish(inner, data))


def _rc4(key: bytes, data: bytes) -> bytes:
    s, j = list(range(256)), 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 255
        s[i], s[j] = s[j], s[i]
    out, i, j = bytearray(), 0, 0
    for byte in data:
        i = (i + 1) & 255
        j = (j + s[i]) & 255
        s[i], s[j] = s[j], s[i]
        out.append(byte ^ s[(s[i] + s[j]) & 255])
    return bytes(out)


def _checksum(data: bytes) -> int:
    total = sum(struct.unpack(f"<{len(data) // 4}I", data))
    return ~((total >> 32) + total) & 0xFFFFFFFF


def parse(data256: bytes) -> Eeprom:
    """Decode a 256-byte EEPROM backup.

    A backup whose protected part matches no known console generation (damaged,
    or saved already decrypted) still gives the plain fields, with version,
    region and hdd_key None.
    """
    data = bytes(data256)
    if len(data) != SIZE:
        raise FatxError(f"an Xbox EEPROM backup is {SIZE} bytes, this has {len(data)}")
    if len(set(data)) == 1:
        raise FatxError("this EEPROM backup is blank")
    version = key = region = None
    stored = data[:0x14]
    for name, states in _STATES.items():
        # 0x14: confounder (8), hard disk key (16), region (4)
        plain = _rc4(_console_hash(states, stored), data[0x14:0x30])
        if hmac.compare_digest(_console_hash(states, plain), stored):
            code = int.from_bytes(plain[24:28], "little")
            version, key = name, plain[8:24]
            region = _REGIONS.get(code, f"Unknown ({code:#x})")
            break
    sum2, = struct.unpack_from("<I", data, 0x30)
    sum3, = struct.unpack_from("<I", data, 0x60)
    video, = struct.unpack_from("<I", data, 0x58)
    return Eeprom(
        version=version,
        serial="".join(chr(b) if 32 < b < 127 else "?" for b in data[0x34:0x40]),
        mac=data[0x40:0x46].hex(":").upper(),
        region=region,
        video=_VIDEO.get(video, f"Unknown ({video:#010x})"),
        checksums_ok=(sum2 == _checksum(data[0x34:0x60]) and sum3 == _checksum(data[0x64:0xC0])),
        hdd_key=key,
        online_key=data[0x48:0x58])


def parse_hdd_key(text: str) -> bytes:
    """A typed key: 32 hex digits, with any spaces, colons or dashes."""
    digits = re.sub(r"[\s:-]", "", text)
    if not re.fullmatch(r"[0-9A-Fa-f]{32}", digits):
        raise FatxError("a hard disk key is 32 hexadecimal digits")
    return bytes.fromhex(digits)


def hdd_password(hdd_key: bytes, model: str | bytes, serial: str | bytes) -> bytes:
    """The ATA user password this console gives this drive, 32 bytes.

    model and serial must be the drive's own, from atasec.status(): lsblk and
    udev tidy them up. Only trailing spaces are dropped; leading ones count.
    """
    if len(hdd_key) != 16:
        raise FatxError("a hard disk key is 16 bytes")
    message = b""
    for text in (model, serial):
        try:
            raw = text.encode("latin-1") if isinstance(text, str) else bytes(text)
        except UnicodeEncodeError:
            raise FatxError("the drive's model or serial has characters no drive uses") from None
        message += raw.rstrip(b" ")
    if not message:
        raise FatxError("the drive's model and serial are needed")
    return hmac.digest(bytes(hdd_key), message, "sha1") + bytes(12)
