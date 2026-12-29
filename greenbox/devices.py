"""Finding physical disks and opening them through udisks2.

Everything here fails closed: if it cannot be shown that a disk is idle, the
disk is reported as busy and cannot be opened for writing.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import time
from dataclasses import dataclass, field

from . import udisks_lite
from .blockio import BlockIO
from .fatx import FatxError, ReadOnly


class ForeignDisk(FatxError):
    """The disk is idle but holds something other than Xbox data, or may do."""

    def __init__(self, path: str, foreign: list[str]):
        self.path, self.foreign = path, list(foreign)
        super().__init__(f"{path} contains PC data: {'; '.join(foreign)}. "
                         "Greenbox will not write to it")


@dataclass
class Device:
    path: str
    model: str
    size: int
    removable: bool
    transport: str
    in_use: bool      # mounted, or claimed by LUKS, LVM, RAID and the like
    is_system: bool   # holds a mounted filesystem or active swap
    # What is on it besides Xbox data, e.g. "sda2 238.5G ntfs". Never empty when
    # the contents could not be determined.
    foreign: list[str] = field(default_factory=list)
    # foreign says only that the contents could not be determined. A drive locked
    # with a password looks like this, because nothing can be read from it.
    unknown: bool = False


_COLUMNS = "NAME,PATH,MAJ:MIN,MODEL,SIZE,TYPE,RM,HOTPLUG,TRAN,FSTYPE,UUID,LABEL,PTTYPE,"
# Members of pools whose use lsblk cannot show as a mount point.
_ALWAYS_SYSTEM = {"zfs_member"}
_ALWAYS_BUSY = {"jbd", "xfs_external_log", "bcache", "drbd", "ceph_bluestore",
                "mpath_member", "vmfs_volume_member"}
_LVM = {"lvm2_member", "lvm1_member"}
_UDEV_DIR = "/run/udev/data"
# atasec's root helper leaves a file here, named after the disk's number, when it
# unlocks a drive: older udev data was gathered while nothing could be read.
_RECHECK_DIR = "/run/greenbox-recheck"


def _run_lsblk() -> dict:
    """Plain read-only lsblk. Older versions lack the last columns."""
    error = "lsblk failed"
    env = dict(os.environ, LC_ALL="C")
    for column in ("PARTTYPENAME,MOUNTPOINTS", "MOUNTPOINTS", "MOUNTPOINT"):
        try:
            done = subprocess.run(
                ["lsblk", "--json", "--bytes", "--output", _COLUMNS + column],
                capture_output=True, text=True, errors="replace", timeout=20, env=env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise FatxError(f"cannot list disks: {exc}") from exc
        if done.returncode == 0:
            try:
                return json.loads(done.stdout)
            except ValueError as exc:
                raise FatxError("cannot understand the output of lsblk") from exc
        error = done.stderr.strip() or error
    raise FatxError(f"cannot list disks: {error}")


def _kernel_sources() -> set[str]:
    """Device paths the kernel names as mounted or as swap: a second opinion
    in case lsblk leaves a mount out."""
    found: set[str] = set()

    def add(text: str) -> None:
        text = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)
        if text.startswith("/dev/"):
            # bcachefs lists its members as /dev/a:/dev/b
            found.update(os.path.realpath(p) for p in re.split(r":(?=/dev/)", text))

    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as f:
            for line in f:
                tail = line.partition(" - ")[2].split()
                if len(tail) > 1:
                    add(tail[1])
        with open("/proc/swaps", encoding="utf-8", errors="replace") as f:
            for line in f.readlines()[1:]:
                if line.split():
                    add(line.split()[0])
    except OSError as exc:
        raise FatxError(f"cannot read the mount table: {exc}") from exc
    return found


def _recheck_pending(number: str) -> bool:
    """Whether udev has not examined a disk again since it was unlocked."""
    try:
        note = os.stat(f"{_RECHECK_DIR}/{number}").st_mtime_ns
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:    # udev replaces this file each time it examines the disk
        return os.stat(f"{_UDEV_DIR}/b{number}").st_mtime_ns <= note
    except OSError:
        return True


def wait_examined(number: str, seconds: float = 10) -> bool:
    """Give udev time to examine a disk that was just unlocked. False if it did
    not: the disk then keeps counting as unknown."""
    end = time.monotonic() + seconds
    while _recheck_pending(number):
        if time.monotonic() >= end:
            return False
        time.sleep(0.1)
    return True


def _udev(number: str) -> dict[str, str] | None:
    """udev's properties for a disk, or None if udev has not examined it.
    lsblk shows a blank disk and an unexamined one alike."""
    if _recheck_pending(number):    # before reading, in case udev is just finishing
        return None
    try:
        with open(f"{_UDEV_DIR}/b{number}", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    if not any(line.startswith("I:") for line in lines):  # not initialised yet
        return None
    return dict(line[2:].partition("=")[::2] for line in lines if line.startswith("E:"))


def _short_size(n: int) -> str:
    value = float(n)
    for unit in "BKMGT":
        if value < 1024 or unit == "T":
            return f"{value:.1f}".removesuffix(".0") + unit
        value /= 1024
    raise AssertionError


def _foreign(root: dict, below: list[dict], number: str) -> tuple[list[str], bool]:
    """What is on the disk, and whether that is only a guess for want of data."""
    def describe(node, what):
        text = f"{node['path'].rsplit('/', 1)[1]} {_short_size(int(node.get('size') or 0))} {what}"
        if node.get("label"):
            text += f' "{node["label"]}"'
        return "".join(c if c.isprintable() else "?" for c in text)

    udev = _udev(number)
    known = udev or {}
    found = []
    table = root.get("pttype") or known.get("ID_PART_TABLE_TYPE")
    if table:
        found.append(describe({**root, "label": None}, f"{table} partition table"))
    fstype = root.get("fstype") or known.get("ID_FS_TYPE")
    if fstype:
        found.append(describe(root, fstype))
    elif known.get("ID_FS_AMBIVALENT"):
        found.append(describe(root, "several conflicting filesystems"))
    for node in below:
        found.append(describe(node, node.get("fstype") or node.get("parttypename")
                              or "unknown content"))
    # What udev saw while the drive was locked says nothing about its contents.
    locked = known.get("ID_ATA_FEATURE_SET_SECURITY_LOCKED") == "1"
    unknown = not found and (udev is None or locked or "pttype" not in root or "fstype" not in root)
    if unknown:
        why = ("the drive was locked with a password when udev examined it" if locked else
               "udev has no current data about this disk")
        found.append(describe(root, f"contents unknown ({why}, so it may not be blank)"))
    return found, unknown


def _truth(value) -> bool:
    return value in (True, 1, "1", "true")


def _mounted(node: dict, sources: set[str]) -> bool:
    points = node.get("mountpoints") or []
    if isinstance(points, str):
        points = [points]
    return (any(points) or bool(node.get("mountpoint"))
            or os.path.realpath(node.get("path") or "") in sources)


def _descend(node: dict):
    yield node
    for child in node.get("children") or []:
        yield from _descend(child)


def _fs_key(node: dict):
    fstype, uuid = node.get("fstype"), node.get("uuid")
    return (fstype, uuid) if fstype and uuid else None


def _scan(tree: dict, sources: set[str]) -> list[tuple[Device, str]]:
    roots = tree.get("blockdevices")
    if not isinstance(roots, list):
        raise FatxError("cannot understand the output of lsblk")
    nodes = [n for root in roots for n in _descend(root)]
    # A node is live if it or anything stacked on it is mounted. A shared
    # device (RAID, LVM) may have its children printed under one parent only,
    # so work by path; and every member of a multi-device filesystem has the
    # same UUID while only one shows the mount. Repeat until nothing changes.
    children: dict[str, set[str]] = {}
    for n in nodes:
        children.setdefault(n["path"], set()).update(
            c["path"] for c in n.get("children") or [])
    by_fs: dict[tuple, set[str]] = {}
    for n in nodes:
        if key := _fs_key(n):
            by_fs.setdefault(key, set()).add(n["path"])
    live = {n["path"] for n in nodes if _mounted(n, sources)
            or (n.get("fstype") or "").lower() in _ALWAYS_SYSTEM}
    while True:
        more = {p for p, kids in children.items() if kids & live}
        for members in by_fs.values():
            if members & live:
                more |= members
        if more <= live:
            break
        live |= more

    lvm_active = any(n.get("type") == "lvm" for n in nodes)
    kinds = {n["path"]: n.get("type") for n in nodes}
    result = []
    for root in roots:
        path, size = root["path"], int(root.get("size") or 0)
        if root.get("type") != "disk" or not size:
            continue
        if re.match(r"/dev/(zram|ram|loop|nbd|fd|sr)\d", path):
            continue
        below, todo = set(), [path]
        while todo:
            p = todo.pop()
            if p not in below:
                below.add(p)
                todo.extend(children.get(p, ()))
        types = {(n.get("fstype") or "").lower() for n in nodes if n["path"] in below}
        system = path in live
        busy = (system
                or any(kinds.get(p) != "part" for p in below - {path})
                or bool(types & _ALWAYS_BUSY)
                or (lvm_active and bool(types & _LVM)))
        number = str(root.get("maj:min") or "").strip()
        inner = {n["path"]: n for n in nodes if n["path"] in below - {path}}
        foreign, unknown = _foreign(root, list(inner.values()), number)
        result.append((Device(
            path=path,
            model=" ".join((root.get("model") or "").split()) or "Unknown disk",
            size=size,
            removable=_truth(root.get("rm")) or _truth(root.get("hotplug")),
            transport=root.get("tran") or "",
            in_use=busy, is_system=system,
            foreign=foreign, unknown=unknown), number))
    return result


def _devices() -> list[tuple[Device, str]]:
    try:
        return _scan(_run_lsblk(), _kernel_sources())
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise FatxError("cannot understand the output of lsblk") from exc


def list_devices() -> list[Device]:
    """Whole physical disks. Loop, RAM, compressed-RAM and optical devices are
    left out."""
    return [device for device, _ in _devices()]


def _find(path: str) -> tuple[Device, str]:
    real = os.path.realpath(path)
    for device, number in _devices():
        if device.path == real:
            return device, number
    raise FatxError(f"{path} is not a whole disk that Greenbox can use")


def _refuse_write(device: Device, allow_foreign: bool, allow_unknown: bool = False) -> None:
    if device.is_system:
        raise ReadOnly(f"{device.path} holds a mounted filesystem or swap; "
                       "Greenbox will not write to it")
    if device.in_use:
        raise ReadOnly(f"{device.path} is in use by another program or volume; "
                       "Greenbox will not write to it")
    if device.foreign and not allow_foreign and not (allow_unknown and device.unknown):
        raise ForeignDisk(device.path, device.foreign)


def check_writable(path: str, *, allow_foreign: bool = False,
                   allow_unknown: bool = False) -> tuple[Device, str]:
    """The checks open_device makes before writing, for code that changes a disk
    some other way. Returns the disk and its device number, for _check_fd.

    allow_unknown accepts a disk whose contents could not be determined, but not
    one known to hold PC data. It is only for removing a drive's password: that
    writes no contents, and a locked drive cannot be examined."""
    device, number = _find(path)
    _refuse_write(device, allow_foreign, allow_unknown)
    return device, number


def _udisks_open(path: str, writable: bool) -> int:
    """Ask udisks2 for a file descriptor; polkit may show its own prompt."""
    flags = os.O_CLOEXEC
    if writable:
        # On a block device O_EXCL makes the kernel refuse if anything on the
        # disk is mounted or claimed, and keeps others from claiming it later.
        flags |= os.O_EXCL
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except (ImportError, ValueError) as exc:
        if udisks_lite.available():
            return udisks_lite.open_fd(path, writable, flags)
        raise FatxError("opening a disk needs PyGObject (python-gobject)") from exc
    name = "org.freedesktop.UDisks2"
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        found = bus.call_sync(
            name, "/org/freedesktop/UDisks2/Manager", name + ".Manager", "ResolveDevice",
            GLib.Variant("(a{sv}a{sv})", ({"path": GLib.Variant("s", path)}, {})),
            GLib.VariantType("(ao)"), Gio.DBusCallFlags.NONE, 30_000, None).unpack()[0]
        if len(found) != 1:
            raise FatxError(f"udisks does not know {path}")
        reply, fds = bus.call_with_unix_fd_list_sync(
            name, found[0], name + ".Block", "OpenDevice",
            GLib.Variant("(sa{sv})", ("rw" if writable else "r",
                                      {"flags": GLib.Variant("i", flags)})),
            GLib.VariantType("(h)"), Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION,
            GLib.MAXINT32, None, None)
        return fds.get(reply.unpack()[0])
    except GLib.Error as exc:
        Gio.DBusError.strip_remote_error(exc)
        raise FatxError(f"cannot open {path}: {exc.message}") from exc


def _check_fd(fd: int, number: str) -> None:
    """The descriptor must be the very disk that was checked."""
    info = os.fstat(fd)
    if not stat.S_ISBLK(info.st_mode):
        raise FatxError("udisks returned something that is not a disk")
    if f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}" != number:
        raise FatxError("the disk changed while it was being opened; try again")


def open_device(path: str, writable: bool = False, *, allow_foreign: bool = False) -> BlockIO:
    """Open a whole disk. Writing is always refused for a disk in use, and
    raises ForeignDisk for one with PC data unless allow_foreign is given,
    which is only for erasing the whole disk after the user agreed to it."""
    device, number = _find(path)
    if writable:
        _refuse_write(device, allow_foreign)
    fd = _udisks_open(device.path, writable)
    try:
        _check_fd(fd, number)
        if writable:
            # The password prompt can stay open for minutes, so look again
            # now, before anything is able to write.
            again, number = _find(device.path)
            _refuse_write(again, allow_foreign)
            _check_fd(fd, number)
        io = BlockIO(fd, writable=writable, size=device.size)
        io.path = device.path
        return io
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _udisks_properties(path: str) -> tuple[dict, dict]:
    """What udisks already knows about a disk: its Drive and Drive.Ata
    properties. Only reads them; the disk is not opened and needs no password."""
    try:
        import gi
        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except (ImportError, ValueError) as exc:
        if udisks_lite.available():
            return udisks_lite.drive_properties(path)
        raise FatxError("disk health needs PyGObject (python-gobject)") from exc
    name = "org.freedesktop.UDisks2"

    def call(where, interface, method, args, reply):
        return bus.call_sync(name, where, interface, method, args, GLib.VariantType(reply),
                             Gio.DBusCallFlags.NONE, 30_000, None).unpack()[0]

    def properties(where, interface):
        return call(where, "org.freedesktop.DBus.Properties", "GetAll",
                    GLib.Variant("(s)", (interface,)), "(a{sv})")

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        found = call("/org/freedesktop/UDisks2/Manager", name + ".Manager", "ResolveDevice",
                     GLib.Variant("(a{sv}a{sv})", ({"path": GLib.Variant("s", path)}, {})), "(ao)")
        drive = properties(found[0], name + ".Block").get("Drive", "/") if len(found) == 1 else "/"
        if drive == "/":
            raise FatxError(f"health is not available for {path}: udisks does not know the drive")
        known = properties(drive, name + ".Drive")
        try:
            ata = properties(drive, name + ".Drive.Ata")
        except GLib.Error:      # not an ATA drive, or an adapter that hides it
            ata = {}
        return known, ata
    except GLib.Error as exc:
        Gio.DBusError.strip_remote_error(exc)
        raise FatxError(f"health is not available for {path}: {exc.message}") from exc


def health(path: str) -> dict:
    """model, serial, firmware, smart and note. smart is None, and note says why,
    when there is no SMART data; otherwise it is a dict with passed, temperature_c,
    power_on_hours, bad_sectors, failing_attributes (None = unknown) and updated
    (Unix time of the reading)."""
    device, _ = _find(path)
    drive, ata = _udisks_properties(device.path)
    result = {"model": drive.get("Model") or device.model, "serial": drive.get("Serial") or "",
              "firmware": drive.get("Revision") or "", "smart": None, "note": ""}
    if not ata.get("SmartSupported"):
        result["note"] = "SMART is not available (not supported, or hidden by the USB adapter)"
    elif not ata.get("SmartEnabled"):
        result["note"] = "SMART is turned off on this drive"
    elif not ata.get("SmartUpdated"):
        result["note"] = "SMART is not available: it has not been read yet"
    else:
        def known(key):         # udisks uses -1 for unknown
            value = ata.get(key)
            return value if value is not None and value >= 0 else None
        kelvin, seconds = ata.get("SmartTemperature"), ata.get("SmartPowerOnSeconds")
        result["smart"] = {
            "passed": None if ata.get("SmartFailing") is None else not ata["SmartFailing"],
            "temperature_c": round(kelvin - 273.15) if kelvin else None,
            "power_on_hours": seconds // 3600 if seconds else None,
            "bad_sectors": known("SmartNumBadSectors"),
            "failing_attributes": known("SmartNumAttributesFailing"),
            "updated": ata["SmartUpdated"]}
    return result
