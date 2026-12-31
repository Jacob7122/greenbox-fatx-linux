"""EXPERIMENTAL: locking and unlocking an Xbox hard disk with ATA security commands.

For the owner of a console, with the password worked out from that console's own
key (see eeprom.py). It can read the state, unlock until the next power cycle,
remove the password, and set it, which a console with a stock BIOS requires.
Nothing here can set the master password, use the Maximum level, freeze or erase.
Locking and unlocking have worked on a real drive, with little testing so far.

The kernel lets only root send these commands, so a small helper (this same file)
runs through pkexec. The request, password included, goes to it over stdin: the
password is never in an argument, the environment, a file or an error message.
The helper repeats every check after the password prompt, on the disk it opened.

Sources:
  commands F1h/F2h/F6h, IDENTIFY word 128 linux/hdreg.h, xboxdevwiki.net/Hard_Drive
  password block (bit 0 = 0: user; bytes 2-33) Hitachi HTS5432xx spec, tables 93-94
  F1h block                               Hitachi Deskstar P7K500 spec, table 147:
    word 0 bit 0: 0 user, 1 master; bit 8: 0 High, 1 Maximum; words 1-16 password;
    word 17 only for a master password. The lock starts at the next power-on
    or hard reset, which a sleeping computer or a failing link can cause too.
    T10/06-070r2 tables 8 and 11 give the same fields.
  ATA PASS-THROUGH (16), SG_IO            T10 SAT; scsi/sg.h
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from . import devices
from .fatx import FatxError, ReadOnly


class NotSent(FatxError):
    """Refused by a check; the drive has not been given a password."""


class AttemptFailed(FatxError):
    """The drive was given the password and did not accept it. Stop here."""


class LockFailed(AttemptFailed):
    """Locking stopped after something was sent: the drive may have a password it
    does not accept back. Unlike other failures, its power must stay on."""


@dataclass
class Security:
    supported: bool
    enabled: bool
    locked: bool
    frozen: bool
    expired: bool   # too many wrong passwords since the drive was powered on
    model: str      # exactly as the drive gives them, for eeprom.hdd_password()
    serial: str
    maximum: bool = False   # level Maximum: a master password could not unlock it


_IDENTIFY, _SET, _UNLOCK, _DISABLE = 0xEC, 0xF1, 0xF2, 0xF6
_COMMANDS = {"unlock": _UNLOCK, "disable": _DISABLE}
_KINDS = {"readonly": ReadOnly, "notsent": NotSent, "lock": LockFailed,
          "attempt": AttemptFailed, "error": FatxError}
_RUN_DIR = "/run/greenbox-atasec"   # emptied at boot; holds hashes of drive names only
_POWER = ("Turn the drive's power off and on (unplugging only the data cable is not enough) "
          "before another attempt: drives accept only a few wrong passwords")
_FROZEN = ("the drive is frozen: the PC's firmware blocks security commands until the drive is "
           "powered off and on. Reconnect its power after Linux has started")
_KEEP_ON = ("Keep the drive's power ON, and do not restart the computer or let it sleep: a drive "
            "with a password stays readable only until it loses power or is reset. First copy off "
            "anything you need")
# For a drive that is open now, but whose password was refused or not tried.
_STILL_OPEN = _KEEP_ON + (". Another attempt needs the drive's power off and on, and after that "
                          "only the right password opens it")
_REMOVE = _KEEP_ON + ", then remove the password with the recovery file"
_LOCKING = "lock"       # in a marker: the password was set here, not refused
# What a successful lock() cannot promise. The application shows it.
LOCKED_NOTE = (
    "Test it before you rely on it. An adapter that changes what it is sent can go unnoticed, and "
    "the last command could not be checked at all. While the drive is still readable, copy off "
    "anything you cannot lose, and copy the recovery file to another device. Then turn the drive's "
    "power off and on, read its status, and unlock it with the recovery file. If a USB adapter was "
    "used, do this on a SATA or IDE port or another adapter if you can. If the drive does not open "
    "there, try the adapter that locked it.")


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
    if command not in ((_IDENTIFY,) if block is None else (_SET, _UNLOCK, _DISABLE)):
        raise FatxError("this command is not allowed")
    # Word 0 bits would select the master password or the Maximum level.
    if block is not None and (len(block) != 512 or any(block[:2]) or any(block[34:])):
        raise FatxError("this password block is not allowed")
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
                    model=text(27, 46), serial=text(10, 19),
                    maximum=on[1] and bool(bits >> 8 & 1))


def _marker(state: Security) -> Path:
    """Remembers that a drive refused a password, or was given one here, also for later runs."""
    folder = Path(_RUN_DIR)
    folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if folder.is_symlink() or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise NotSent(f"{folder} is not safe to use")
    name = f"{state.model}\0{state.serial}".encode("latin-1")
    return folder / hashlib.sha256(name).hexdigest()


def _note_unlock(number: str) -> None:
    """From now until udev examines this disk again, devices treats it as unknown."""
    folder = Path(devices._RECHECK_DIR)
    folder.mkdir(exist_ok=True)
    folder.chmod(0o755)         # the application reads it, whatever the umask
    note = folder / number
    note.touch()
    os.utime(note)


def _reread(fd: int, number: str) -> None:
    """Have the kernel read the partition table again, and udev the contents."""
    with contextlib.suppress(OSError):
        fcntl.ioctl(fd, 0x125F)     # BLKRRPART
    with contextlib.suppress(OSError), open(f"/sys/dev/block/{number}/uevent", "w") as f:
        f.write("change")


def _look_again(fd: int, number: str) -> None:
    with contextlib.suppress(OSError):
        _note_unlock(number)
    time.sleep(0.02)        # file times are coarse; udev's must come out newer
    _reread(fd, number)


def _perform(request: dict) -> Security:
    try:
        return _run(request)
    except Exception as exc:
        # "begun" is set just before the first command that locks.
        if request["action"] != "lock" or "begun" in request or isinstance(exc, NotSent):
            raise
        text = str(exc) if isinstance(exc, FatxError) else f"the helper failed ({type(exc).__name__})"
    raise NotSent(text)


def _run(request: dict) -> Security:
    action, path = request["action"], request["path"]
    if action == "status":
        device, number = devices._find(path)
    elif action in _COMMANDS:       # a locked drive's contents cannot be known
        device, number = devices.check_writable(path, allow_unknown=True)
    elif action == "lock":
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
        after = _send(fd, action, state, request)
        if action != "lock" and not after.locked:
            _look_again(fd, number)
        return after
    finally:
        os.close(fd)


def _send(fd: int, action: str, state: Security, request: dict) -> Security:
    if not state.model or not state.serial:
        raise NotSent("the drive does not give a model and serial number")
    if (state.model, state.serial) != (request["model"], request["serial"]):
        raise NotSent("this is not the drive that was examined before; nothing was sent")
    if not state.supported:
        raise NotSent("this drive has no ATA security")
    if action == "lock":
        _check_lockable(state)
    elif not (state.locked if action == "unlock" else state.enabled):
        return state        # nothing to do
    if state.frozen and action == "disable" and not state.locked:
        raise NotSent("the drive is frozen, and stays so until its power has been off. It will "
                      "then be locked, so first copy off anything you need")
    refused = _STILL_OPEN if action == "disable" and not state.locked else _POWER
    if state.frozen:
        raise NotSent(_FROZEN)
    if state.expired:
        raise NotSent("the drive has had too many wrong passwords. " + refused)
    if action == "disable" and state.locked:
        raise NotSent("unlock the drive first")
    marker = _marker(state)
    # Set by _lock: refusing says nothing about wrong passwords. If the drive is
    # locked by now, its power was off in between.
    set_here = marker.exists() and marker.read_text() == _LOCKING
    if request.get("power_cycled") is True and not set_here:
        marker.unlink(missing_ok=True)
    if marker.exists() and not set_here:
        raise NotSent("this drive already refused a password. " + refused)
    password = bytes.fromhex(request["password"])
    if len(password) != 32:
        raise NotSent("the password must be 32 bytes")
    if action == "lock":
        marker.write_text(_LOCKING)
        request["begun"] = True
        with _uninterrupted():
            return _lock(fd, state, password)
    if action == "unlock" or not set_here:
        marker.write_text("")   # first, so that a crash counts as an attempt
    if action == "unlock":
        try:
            _note_unlock(request["number"])
        except OSError as exc:
            marker.unlink(missing_ok=True)
            raise NotSent(f"cannot use {devices._RECHECK_DIR}: {exc.strerror}") from None
    _send_password(fd, _COMMANDS[action], password)
    # Adapters misreport errors, so only the drive's own state decides.
    keep = action == "disable" and set_here
    try:
        after = _identify(fd)
    except NotSent:
        if keep:
            raise LockFailed("the drive stopped answering after the command. " + _KEEP_ON) from None
        raise AttemptFailed("the drive stopped answering after the command. " + refused) from None
    same = (after.model, after.serial) == (state.model, state.serial)
    if same and action == "disable" and after.locked:
        if not keep:        # a locked drive refuses this command without looking at the password
            marker.unlink(missing_ok=True)
        raise AttemptFailed("the drive was reset and locked itself before the password could be "
                            "removed. Unlock it again first")
    if not same or (after.locked if action == "unlock" else after.enabled):
        if keep:
            raise LockFailed("the drive did not accept the password back. " + _KEEP_ON)
        raise AttemptFailed("the drive did not accept the password. " + refused)
    marker.unlink(missing_ok=True)
    return after


def _check_lockable(state: Security) -> None:
    if not state.supported:
        raise NotSent("this drive has no ATA security, so it cannot be locked")
    if state.enabled or state.locked:
        raise NotSent("this drive already has a password. Remove it first")
    if state.frozen:
        raise NotSent(_FROZEN)
    if state.expired:
        raise NotSent("the drive has had too many wrong passwords. " + _POWER)


@contextlib.contextmanager
def _uninterrupted():
    """Ctrl+C, Ctrl+Z or a closed terminal must not stop the work between two commands."""
    old = {}
    try:
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT, signal.SIGTSTP):
            old[number] = signal.signal(number, signal.SIG_IGN)
    except ValueError:      # not the main thread, which is the one that gets signals
        pass
    try:
        yield
    finally:
        for number, handler in old.items():
            signal.signal(number, handler)


def _send_password(fd: int, command: int, password: bytes) -> None:
    # Word 0 stays 0: the user password, which is the one the console sets, and
    # for F1h the level High, which leaves a master password able to unlock.
    block = bytearray(512)
    block[2:34] = password
    try:
        _ata(fd, command, block)
    finally:
        block[:] = bytes(512)


# For each step: what to say if the drive's answer is wrong, and if there is none.
_LOCK_STEPS = (
    (_SET, True,
     "the drive did not take the password: it still reports that it has none, so it is most "
     "likely not locked. The adapter may block this command; try a SATA or IDE port. Keep the "
     "recovery file all the same: an adapter can hide that the drive has the password",
     "the drive stopped answering after the password was sent. It may now have a password "
     "that was never tested. " + _REMOVE),
    (_DISABLE, False,
     "the drive now has a password that it would not accept back. " + _REMOVE,
     "the drive stopped answering while its new password was tested. It may still have the "
     "password. " + _REMOVE),
    (_SET, True,
     "the drive passed the test but did not take the password again. It reports that it has "
     "none, so it is most likely not locked. Keep the recovery file all the same: an adapter can "
     "hide that the drive has the password",
     "the drive passed the test, then stopped answering when the password was set for good. "
     "It probably has the password now. " + _REMOVE),
)


def _lock(fd: int, state: Security, password: bytes) -> Security:
    """Set the password, prove the drive takes it back, set it again. No retries:
    after anything unexpected the drive is left as it is, still readable."""
    try:
        for step, (command, enabled, wrong, silent) in enumerate(_LOCK_STEPS):
            _send_password(fd, command, password)
            # Adapters misreport errors, so only the drive's own state decides.
            try:
                after = _identify(fd)
            except NotSent:
                raise LockFailed(silent) from None
            if (after.model, after.serial) != (state.model, state.serial):
                raise LockFailed(silent)
            if after.locked:        # first: a locked drive refuses the test whatever the password
                raise LockFailed("the drive was reset and locked itself before the work was over. "
                                 "Unlock it with the recovery file")
            if after.enabled != enabled:
                raise LockFailed(wrong)
            if after.maximum:
                raise LockFailed("the drive set the password at the Maximum level, which was not "
                                 "asked for: the adapter may change what is sent. " + _REMOVE)
            if after.frozen and step == 1:
                raise LockFailed("the drive passed the test, then froze. It reports that it has "
                                 "no password, so it is not locked")
            if after.frozen and step == 0:
                raise LockFailed("the drive now has a password, but froze before it could be "
                                 "tested, so it cannot be removed until the power has been off. "
                                 + _KEEP_ON)
        return after
    except FatxError:
        raise
    except Exception as exc:    # the type only, as in _helper
        name = type(exc).__name__
    raise LockFailed(f"the helper failed ({name}) after it had started. The drive may have "
                     "a password. " + _REMOVE)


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
            raise NotSent("locking and unlocking from the AppImage need Python 3.11 or newer on this computer")
        return ["pkexec", "/usr/bin/python3", "-I", "-B", "-c", _BOOT_STDIN]
    command = [sys.executable, "-I", "-B", "-c", _BOOT,
               str(Path(__file__).resolve().parent.parent)]
    return command if os.geteuid() == 0 else ["pkexec", *command]


def _ask(request: dict) -> Security:
    try:
        done = subprocess.run(_command(), input=_preamble() + json.dumps(request) + "\n",
                              capture_output=True, text=True)
    except OSError as exc:
        if exc.filename is None:    # not from starting the program
            raise FatxError("the connection to the helper was lost") from None
        raise NotSent("cannot start the helper: pkexec (polkit) is needed") from None
    if done.returncode in (126, 127) and not done.stdout:
        raise NotSent("permission was not given")
    try:
        answer = json.loads(done.stdout)
        if "ok" in answer:
            return Security(**answer["ok"])
        kind, message = _KINDS[answer["error"]], str(answer["message"])
    except (ValueError, KeyError, TypeError):
        text = "the helper gave no usable answer"
        if request["action"] == "lock":
            raise LockFailed(f"{text}. The drive may have a password. " + _REMOVE) from None
        if request["action"] == "disable":      # the drive was open, so never "off and on"
            raise LockFailed(f"{text}. The drive may still have its password. {_KEEP_ON}, then "
                             "read the status again") from None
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


def _examined(path: str, password: bytes, **allow) -> tuple[devices.Device, str, Security]:
    if len(password) != 32:
        raise NotSent("the password must be 32 bytes; see eeprom.hdd_password()")
    device, number = devices.check_writable(path, **allow)
    state = _seen.get(device.path)
    if state is None:
        raise NotSent("read the drive's status first")
    return device, number, state


def _act(action: str, path: str, password: bytes, power_cycled: bool) -> Security:
    password = bytes(password)
    device, number, state = _examined(path, password, allow_unknown=True)
    after = _ask({"action": action, "path": device.path, "number": number,
                  "model": state.model, "serial": state.serial,
                  "password": password.hex(), "power_cycled": bool(power_cycled)})
    _seen[device.path] = after
    if not after.locked:
        devices.wait_examined(number)       # in vain: the disk stays unknown, and read-only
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
    user first. lock() can put it back, given the same console's key.
    The drive is readable at this point. LockFailed here means that a password set
    by lock() was not accepted, or that the helper did not answer: power stays on.
    """
    return _act("disable", path, password, power_cycled)


_FORMAT = "greenbox-drive-password"
_USE = ("This is the password of one hard disk. If the disk does not open, start Greenbox, choose "
        "to lock or unlock a drive, and pick this file to unlock the disk or remove its password. "
        "Keep the file private and keep a copy away from the disk.")


def _volatile(path: str) -> bool:
    """Whether a file here is gone after a restart, which is when it is needed. An
    overlay is what a live system runs on: it keeps changes in memory."""
    folder = os.path.realpath(os.path.dirname(os.path.abspath(path)))
    best, kind = "", ""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                head, _, tail = line.partition(" - ")
                point = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), head.split()[4])
                if os.path.commonpath((point, folder)) == point and len(point) >= len(best):
                    best, kind = point, tail.split()[0]
    except (OSError, IndexError, ValueError):
        pass
    return kind in ("tmpfs", "ramfs", "devtmpfs", "overlay", "aufs") \
        or os.path.commonpath(("/tmp", folder)) == "/tmp"


def save_recovery(path: str | os.PathLike, state: Security, password: bytes) -> None:
    """Write a drive's password to a new file only its owner can read."""
    password = bytes(password)
    if len(password) != 32:
        raise NotSent("the password must be 32 bytes; see eeprom.hdd_password()")
    text = json.dumps({"format": _FORMAT, "version": 1, "use": _USE, "model": state.model,
                       "serial": state.serial, "date": datetime.now().isoformat(timespec="seconds"),
                       "password": password.hex()}, indent=2) + "\n"
    path = os.path.abspath(path)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    except FileExistsError:
        raise NotSent(f"{path} already exists; choose a new name for the recovery file") from None
    except OSError as exc:
        raise NotSent(f"cannot create the recovery file {path}: {exc.strerror}") from None
    try:
        with open(fd, "w", encoding="ascii") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        folder = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(folder)
        except OSError as exc:      # some network and FUSE folders cannot do this
            if exc.errno not in (errno.EINVAL, errno.ENOTSUP):
                raise
        finally:
            os.close(folder)
    except OSError as exc:
        _discard(path)
        raise NotSent(f"cannot save the recovery file {path}: {exc.strerror}") from None


def _discard(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def load_recovery(path: str | os.PathLike, state: Security) -> bytes:
    """The password in a recovery file, for unlock() or disable(). Refuses a file
    made for another drive than the one state describes."""
    data = None
    try:
        with open(path, "rb") as f:
            raw = f.read(65537)
    except OSError as exc:
        raise NotSent(f"cannot read the recovery file {path}: {exc.strerror}") from None
    try:
        if len(raw) <= 65536:
            data = json.loads(raw)
    except (ValueError, RecursionError):
        pass        # raised below: a JSON error carries the whole text along
    if not isinstance(data, dict) or data.get("format") != _FORMAT:
        raise NotSent(f"{path} is not a Greenbox recovery file")
    if data.get("version") != 1:
        raise NotSent(f"{path} was made by a newer version of Greenbox")
    password = data.get("password")
    if not isinstance(password, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", password):
        raise NotSent(f"{path} is damaged")
    if not state.model or not state.serial \
            or (data.get("model"), data.get("serial")) != (state.model, state.serial):
        raise NotSent(f"{path} belongs to another drive")
    return bytes.fromhex(password)


def lock(path: str, password: bytes, recovery_path: str | os.PathLike, *,
         power_cycled: bool = False) -> Security:
    """Give the drive a password. It locks when it next loses power, not before.

    status(path) must have been called in this process. The recovery file is
    written and read back first. It is deleted again only if nothing was sent
    (NotSent). After LockFailed the drive's power must stay on: tell the user.

    An adapter that changes the password the same way every time passes the test,
    and the drive then opens through that adapter only. The last of the three
    commands cannot be tested either: a further test would need a further set.
    So show LOCKED_NOTE after success.
    """
    password = bytes(password)
    device, number, state = _examined(path, password)
    _check_lockable(state)
    if not state.model or not state.serial:
        raise NotSent("the drive does not give a model and serial number")
    recovery_path = os.path.abspath(recovery_path)
    if _volatile(recovery_path):
        raise NotSent(f"{recovery_path} would be lost when the computer restarts. Save the recovery "
                      "file in a folder that is kept, or on a USB stick")
    save_recovery(recovery_path, state, password)
    saved = f". The password is saved in {recovery_path}"
    try:
        if load_recovery(recovery_path, state) != password:
            raise NotSent("the recovery file did not read back correctly")
        with _uninterrupted():      # the helper inherits this from its first moment
            after = _ask({"action": "lock", "path": device.path, "number": number,
                          "model": state.model, "serial": state.serial,
                          "password": password.hex(), "power_cycled": bool(power_cycled)})
    except NotSent:
        _discard(recovery_path)
        raise
    except LockFailed as exc:
        _seen.pop(device.path, None)
        raise LockFailed(f"{exc}{saved}") from None
    except FatxError as exc:
        _seen.pop(device.path, None)
        raise LockFailed(f"{exc}. The drive may have a password. {_REMOVE}{saved}") from None
    _seen[device.path] = after
    return after
