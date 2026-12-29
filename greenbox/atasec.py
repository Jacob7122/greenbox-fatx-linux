"""EXPERIMENTAL: unlocking an Xbox hard disk through the ATA security commands.

For the owner of a console, with the password worked out from that console's own
key (see eeprom.py). It can read the state, unlock until the next power cycle,
and remove the password. Nothing here can set a password, lock, freeze or erase.
Never tried on a real drive yet.

The kernel lets only root send these commands, so a small helper (this same file)
runs through pkexec. The request, password included, goes to it over stdin: the
password is never in an argument, the environment, a file or an error message.
The helper repeats every check after the password prompt, on the disk it opened.

Sources:
  commands F2h/F6h, IDENTIFY word 128     linux/hdreg.h, xboxdevwiki.net/Hard_Drive
  password block (bit 0 = 0: user; bytes 2-33) Hitachi HTS5432xx spec, tables 93-94
  ATA PASS-THROUGH (16), SG_IO            T10 SAT; scsi/sg.h
"""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from . import devices
from .fatx import FatxError, ReadOnly


class NotSent(FatxError):
    """Refused by a check; the drive has not been given a password."""


class AttemptFailed(FatxError):
    """The drive was given the password and did not accept it. Stop here."""


@dataclass
class Security:
    supported: bool
    enabled: bool
    locked: bool
    frozen: bool
    expired: bool   # too many wrong passwords since the drive was powered on
    model: str      # exactly as the drive gives them, for eeprom.hdd_password()
    serial: str


_IDENTIFY, _UNLOCK, _DISABLE = 0xEC, 0xF2, 0xF6
_COMMANDS = {"unlock": _UNLOCK, "disable": _DISABLE}
_KINDS = {"readonly": ReadOnly, "notsent": NotSent, "attempt": AttemptFailed, "error": FatxError}
_RUN_DIR = "/run/greenbox-atasec"   # emptied at boot; holds hashes of drive names only
_POWER = ("Turn the drive's power off and on (unplugging only the data cable is not enough) "
          "before another attempt: drives accept only a few wrong passwords")


# ---- in the helper, as root ------------------------------------------------

class _SgIo(ctypes.Structure):      # struct sg_io_hdr
    _fields_ = [("interface_id", ctypes.c_int), ("dxfer_direction", ctypes.c_int),
                ("cmd_len", ctypes.c_ubyte), ("mx_sb_len", ctypes.c_ubyte),
                ("iovec_count", ctypes.c_ushort), ("dxfer_len", ctypes.c_uint),
                ("dxferp", ctypes.c_void_p), ("cmdp", ctypes.c_void_p),
                ("sbp", ctypes.c_void_p), ("timeout", ctypes.c_uint),
                ("flags", ctypes.c_uint), ("pack_id", ctypes.c_int),
                ("usr_ptr", ctypes.c_void_p), ("status", ctypes.c_ubyte),
                ("masked_status", ctypes.c_ubyte), ("msg_status", ctypes.c_ubyte),
                ("sb_len_wr", ctypes.c_ubyte), ("host_status", ctypes.c_ushort),
                ("driver_status", ctypes.c_ushort), ("resid", ctypes.c_int),
                ("duration", ctypes.c_uint), ("info", ctypes.c_uint)]


def _ioctl(fd: int, header: _SgIo) -> None:
    fcntl.ioctl(fd, 0x2285, header)     # SG_IO


def _ata(fd: int, command: int, block: bytearray | None = None) -> bytes | None:
    """Send one single-sector PIO command; None unless it ended cleanly.
    With a block the sector goes to the drive, otherwise it comes from it."""
    if command not in ((_IDENTIFY,) if block is None else (_UNLOCK, _DISABLE)):
        raise FatxError("this command is not allowed")
    out = block is not None
    cdb = (ctypes.c_ubyte * 16)()
    cdb[0] = 0x85                       # ATA PASS-THROUGH (16)
    cdb[1] = (5 if out else 4) << 1     # PIO data out / in
    cdb[2] = 0x06 if out else 0x0E      # length in the count field, in sectors; direction
    cdb[6] = 1
    cdb[14] = command
    sense = (ctypes.c_ubyte * 32)()
    data = (ctypes.c_ubyte * 512).from_buffer(block if out else bytearray(512))
    header = _SgIo(interface_id=ord("S"), dxfer_direction=-2 if out else -3, cmd_len=16,
                   mx_sb_len=32, dxfer_len=512, dxferp=ctypes.addressof(data),
                   cmdp=ctypes.addressof(cdb), sbp=ctypes.addressof(sense), timeout=30_000)
    try:
        _ioctl(fd, header)
    except OSError:
        return None
    if header.status or header.host_status or header.driver_status:
        return None
    return bytes(data)


def _identify(fd: int) -> Security:
    data = _ata(fd, _IDENTIFY)
    if data is None:
        raise NotSent("the drive did not answer an ATA identify command. Many USB adapters "
                      "do not pass these commands on; try a SATA or IDE port")
    # A checksum is there only on newer drives, marked by A5h.
    if not any(data) or (data[510] == 0xA5 and sum(data) & 0xFF):
        raise NotSent("the drive's identification is damaged")

    def text(first: int, last: int) -> str:
        raw = bytearray(data[2 * first:2 * last + 2])
        raw[::2], raw[1::2] = raw[1::2], raw[::2]
        return raw.rstrip(b" ").decode("latin-1")

    bits = int.from_bytes(data[256:258], "little")
    on = [bool(bits >> n & 1) for n in range(5)]
    return Security(supported=on[0], enabled=on[1], locked=on[2], frozen=on[3], expired=on[4],
                    model=text(27, 46), serial=text(10, 19))


def _marker(state: Security) -> Path:
    """Remembers that a drive refused a password, also for later runs."""
    folder = Path(_RUN_DIR)
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if folder.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise NotSent(f"{folder} is not safe to use")
    name = f"{state.model}\0{state.serial}".encode("latin-1")
    return folder / hashlib.sha256(name).hexdigest()


def _perform(request: dict) -> Security:
    action, path = request["action"], request["path"]
    if action == "status":
        device, number = devices._find(path)
    elif action in _COMMANDS:
        device, number = devices.check_writable(path)
    else:
        raise NotSent("unknown request")
    # O_EXCL: the kernel refuses if anything on the disk is mounted or claimed.
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(device.path, flags | (0 if action == "status" else os.O_EXCL))
    except OSError as exc:
        raise NotSent(f"cannot open {device.path}: {exc.strerror}") from None
    try:
        devices._check_fd(fd, number)
        devices._check_fd(fd, request["number"])
        state = _identify(fd)
        if action == "status":
            return state
        return _send(fd, action, state, request)
    finally:
        os.close(fd)


def _send(fd: int, action: str, state: Security, request: dict) -> Security:
    if not state.model or not state.serial:
        raise NotSent("the drive does not give a model and serial number")
    if (state.model, state.serial) != (request["model"], request["serial"]):
        raise NotSent("this is not the drive that was examined before; nothing was sent")
    if not state.supported:
        raise NotSent("this drive has no ATA security")
    if not (state.locked if action == "unlock" else state.enabled):
        return state        # nothing to do
    if state.frozen:
        raise NotSent("the drive is frozen: the PC's firmware blocks security commands until "
                      "the drive is powered off and on. Reconnect its power after Linux has started")
    if state.expired:
        raise NotSent("the drive has had too many wrong passwords. " + _POWER)
    if action == "disable" and state.locked:
        raise NotSent("unlock the drive first")
    marker = _marker(state)
    if request.get("power_cycled") is True:
        marker.unlink(missing_ok=True)
    if marker.exists():
        raise NotSent("this drive already refused a password. " + _POWER)
    password = bytes.fromhex(request["password"])
    if len(password) != 32:
        raise NotSent("the password must be 32 bytes")
    # Word 0 stays 0: the user password, which is the one the console sets.
    block = bytearray(512)
    block[2:34] = password
    marker.touch(mode=0o600)    # first, so that a crash counts as an attempt
    try:
        _ata(fd, _COMMANDS[action], block)
    finally:
        block[:] = bytes(512)
    # Adapters misreport errors, so only the drive's own state decides.
    try:
        after = _identify(fd)
    except NotSent:
        raise AttemptFailed("the drive stopped answering after the command. " + _POWER) from None
    same = (after.model, after.serial) == (state.model, state.serial)
    if not same or (after.locked if action == "unlock" else after.enabled):
        raise AttemptFailed("the drive did not accept the password. " + _POWER)
    marker.unlink(missing_ok=True)
    return after


def _helper() -> int:
    """One JSON request on stdin, one JSON answer on stdout."""
    try:
        answer = {"ok": asdict(_perform(json.loads(sys.stdin.readline(65536))))}
    except tuple(_KINDS.values()) as exc:
        kind = next(k for k, c in _KINDS.items() if isinstance(exc, c))
        answer = {"error": kind, "message": str(exc)}
    except Exception as exc:    # the type only: its text could quote the request
        answer = {"error": "error", "message": f"the helper failed ({type(exc).__name__})"}
    print(json.dumps(answer), flush=True)
    return 0


# ---- in the application ----------------------------------------------------

# -I ignores the environment and current folder; -B leaves no root-owned caches.
_BOOT = ("import sys; sys.path.append(sys.argv[1]); "
         "from greenbox.atasec import _helper; sys.exit(_helper())")
_seen: dict[str, Security] = {}

# Root cannot read the files inside a running AppImage. There the system's own
# Python runs the helper, and the modules it needs go ahead of the request on stdin.
_MODULES = ("__init__", "fatx", "blockio", "udisks_lite", "devices", "atasec")
_BOOT_STDIN = """
import importlib.abc, importlib.util, json, sys
sources = json.loads(sys.stdin.readline())
class Finder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name in sources:
            return importlib.util.spec_from_loader(name, self, is_package=name == "greenbox")
    def exec_module(self, module):
        exec(compile(sources[module.__name__], module.__name__, "exec"), module.__dict__)
sys.meta_path.insert(0, Finder())
from greenbox.atasec import _helper
sys.exit(_helper())
"""


def _in_appimage() -> bool:
    return bool(os.environ.get("APPIMAGE") and os.environ.get("APPDIR"))


def _preamble() -> str:
    if not _in_appimage():
        return ""
    here = Path(__file__).resolve().parent
    return json.dumps({"greenbox" if m == "__init__" else f"greenbox.{m}":
                       (here / f"{m}.py").read_text("utf-8") for m in _MODULES}) + "\n"


def _command() -> list[str]:
    if _in_appimage():
        if not os.path.exists("/usr/bin/python3"):
            raise FatxError("unlocking from the AppImage needs Python 3.11 or newer on this computer")
        return ["pkexec", "/usr/bin/python3", "-I", "-B", "-c", _BOOT_STDIN]
    command = [sys.executable, "-I", "-B", "-c", _BOOT,
               str(Path(__file__).resolve().parent.parent)]
    return command if os.geteuid() == 0 else ["pkexec", *command]


def _ask(request: dict) -> Security:
    try:
        done = subprocess.run(_command(), input=_preamble() + json.dumps(request) + "\n",
                              capture_output=True, text=True)
    except OSError:
        raise FatxError("cannot start the helper: pkexec (polkit) is needed") from None
    if done.returncode in (126, 127) and not done.stdout:
        raise NotSent("permission was not given")
    try:
        answer = json.loads(done.stdout)
        if "ok" in answer:
            return Security(**answer["ok"])
        kind, message = _KINDS[answer["error"]], str(answer["message"])
    except (ValueError, KeyError, TypeError):
        text = "the helper gave no usable answer"
        if request["action"] != "status":
            raise AttemptFailed(f"{text}; a password may have been sent. " + _POWER) from None
        raise FatxError(text) from None
    raise kind(message)


def status(path: str) -> Security:
    """Ask the drive for its security state. Changes nothing; needs the root prompt."""
    device, number = devices._find(path)
    _seen.pop(device.path, None)
    state = _ask({"action": "status", "path": device.path, "number": number})
    _seen[device.path] = state
    return state


def _act(action: str, path: str, password: bytes, power_cycled: bool) -> Security:
    password = bytes(password)
    if len(password) != 32:
        raise NotSent("the password must be 32 bytes; see eeprom.hdd_password()")
    device, number = devices.check_writable(path)
    state = _seen.get(device.path)
    if state is None:
        raise NotSent("read the drive's status first")
    after = _ask({"action": action, "path": device.path, "number": number,
                  "model": state.model, "serial": state.serial,
                  "password": password.hex(), "power_cycled": bool(power_cycled)})
    _seen[device.path] = after
    return after


def unlock(path: str, password: bytes, *, power_cycled: bool = False) -> Security:
    """Unlock until the drive loses power. The disk's contents do not change.

    status(path) must have been called in this process: the password only goes to
    the drive it described. After AttemptFailed never retry by yourself; pass
    power_cycled=True only once the user says the drive has been off and on.
    """
    return _act("unlock", path, password, power_cycled)


def disable(path: str, password: bytes, *, power_cycled: bool = False) -> Security:
    """Remove the password from an unlocked drive, for good. Same rules as unlock().

    An unmodified console does not accept a disk without its password, so ask the
    user first; Greenbox cannot put the password back.
    """
    return _act("disable", path, password, power_cycled)
