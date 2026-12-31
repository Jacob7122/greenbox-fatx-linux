"""Command line for Greenbox."""
from __future__ import annotations

import argparse
import contextlib
import functools
import getpass
import os
import re
import signal
import stat
import sys
from datetime import datetime

from . import devices
from .blockio import BlockIO
from .disk import Disk, create_image
from .fatx import FatxError, NotFound

_UNITS = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


class Aborted(Exception):
    pass


def clean(text) -> str:
    """Names come from the disk; keep them from driving the terminal."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


def human(n: int) -> str:
    value = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError


def parse_size(text: str) -> int:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?", text.strip(), re.IGNORECASE)
    if not m:
        raise argparse.ArgumentTypeError(f"{text!r} is not a size such as 64K, 8G or 1T")
    return int(float(m[1]) * _UNITS[m[2].upper()]) if "." in m[1] \
        else int(m[1]) * _UNITS[m[2].upper()]


def open_disk(source: str, writable: bool = False, allow_foreign: bool = False) -> Disk:
    try:
        mode = os.stat(source).st_mode
    except OSError as exc:
        raise FatxError(f"{source}: {exc.strerror}") from exc
    if stat.S_ISBLK(mode):
        io = devices.open_device(source, writable, allow_foreign=allow_foreign)
    elif stat.S_ISREG(mode):
        io = BlockIO(source, writable=writable)
    else:
        raise FatxError(f"{source} is neither a disk image nor a disk")
    try:
        return Disk(io)
    except BaseException:
        io.close()
        raise


def split_target(disk: Disk, target: str):
    """"E:/UDATA" -> (partition, "/UDATA")."""
    letter, colon, path = target.partition(":")
    if not colon:
        raise FatxError(f"{target!r} needs a partition, for example E:/{target.strip('/')}")
    for part in disk.partitions:
        if part.letter.upper() == letter.upper():
            pieces = [p for p in path.split("/") if p]
            if any(p in (".", "..") for p in pieces):
                raise FatxError("'.' and '..' are not allowed in Xbox paths")
            return part, "/" + "/".join(pieces)
    known = ", ".join(p.letter for p in disk.partitions) or "none"
    raise NotFound(f"there is no partition {letter}: (found: {known})")


def resolve(disk: Disk, target: str):
    part, path = split_target(disk, target)
    if not part.formatted:
        raise FatxError(f"partition {part.letter}: is not formatted")
    return disk.volume(part.letter), path


def confirm(what: str, name: str, yes: bool, note: str = "This cannot be undone.") -> None:
    if yes:
        return
    print(f"{what}\n{note} Type {name} to go on: ", end="",
          file=sys.stderr, flush=True)
    if sys.stdin.readline().strip() != name:
        raise Aborted("nothing was changed")


@contextlib.contextmanager
def interruptible():
    """Ctrl+C asks the copy to stop cleanly instead of cutting a write short."""
    hit = []
    try:
        old = signal.signal(signal.SIGINT, lambda *_: hit.append(1))
    except ValueError:  # not the main thread
        yield lambda: False
        return
    try:
        yield lambda: bool(hit)
    finally:
        signal.signal(signal.SIGINT, old)
    if hit:
        raise KeyboardInterrupt


def progress_bar():
    if not sys.stderr.isatty():
        return None

    def show(done, total, name):
        share = 100 * done // total if total else 100
        print(f"\r\033[K{share:3d}%  {clean(name)[:60]}", end="", file=sys.stderr, flush=True)
    return show


@contextlib.contextmanager
def long_job():
    """The progress and cancel arguments of a long job."""
    bar = progress_bar()
    try:
        with interruptible() as cancel:
            yield {"progress": bar, "cancel": cancel}
    finally:
        end_bar(bar)


def end_bar(show) -> None:
    if show:
        print("\r\033[K", end="", file=sys.stderr, flush=True)


# commands

def cmd_devices(args) -> int:
    found = devices.list_devices()
    for d in found:
        state = "system" if d.is_system else "in use" if d.in_use \
            else "PC data" if d.foreign else "free"
        kind = d.transport + (" removable" if d.removable else "")
        print(f"{d.path:<14} {human(d.size):>10}  {state:<7} {kind:<14} {clean(d.model)}")
        if d.foreign:
            print(f"{'':<14} contains PC data: {clean('; '.join(d.foreign))}")
    if not found:
        print("no disks found")
    return 0


def cmd_info(args) -> int:
    with contextlib.closing(open_disk(args.source)) as disk:
        print(f"{args.source}: {len(disk.partitions)} partition(s), partition table: "
              f"{'yes' if disk.has_table else 'no'}")
        for p in disk.partitions:
            line = f"{p.letter:<5} offset {p.offset:#014x}  {human(p.size):>10}  "
            if not p.formatted:
                line += "not formatted"
            else:
                try:
                    v = disk.volume(p.letter)
                    line += (f"{human(v.free_bytes):>10} free  {v.cluster_size // 1024}K clusters"
                             f"  id {v.volume_id:08X}")
                except FatxError as exc:
                    line += f"unreadable: {clean(exc)}"
            print(line + (f"  {clean(p.label)}" if p.label else ""))
    return 0


def _row(entry, long: bool) -> str:
    name = clean(entry.name) + ("/" if entry.is_dir else "")
    if not long:
        return name
    flags = "".join(c if entry.attr & bit else "-" for c, bit in
                    (("d", 0x10), ("r", 1), ("h", 2), ("s", 4), ("a", 0x20)))
    when = entry.modified.strftime("%Y-%m-%d %H:%M") if entry.modified else "-"
    return f"{flags} {entry.size:>11} {when:<16} {name}"


def cmd_ls(args) -> int:
    with contextlib.closing(open_disk(args.source)) as disk:
        if args.path is None:
            for p in disk.partitions:
                print(f"{p.letter}:" + ("" if p.formatted else "  (not formatted)"))
            return 0
        vol, path = resolve(disk, args.path)
        entry = None if path == "/" else vol.stat(path)
        if entry is not None and not entry.is_dir:
            print(_row(entry, args.long))
            return 0
        if not args.recursive:
            for e in vol.listdir(path):
                print(_row(e, args.long))
            return 0
        for i, (folder, dirs, files) in enumerate(vol.walk(path)):
            print(("\n" if i else "") + clean(folder) + ":")
            for e in [*dirs, *files]:
                print(_row(e, args.long))
    return 0


def cmd_get(args) -> int:
    with contextlib.closing(open_disk(args.source)) as disk:
        vol, path = resolve(disk, args.path)
        name = path.rsplit("/", 1)[1] or split_target(disk, args.path)[0].letter
        name = name.replace("\0", "_")
        dest = args.dest
        if os.path.isdir(dest):
            dest = os.path.join(dest, name if name not in (".", "..") else "_")
        if os.path.lexists(dest) and not args.overwrite:
            raise FatxError(f"{dest} already exists (use --overwrite)")
        bar = progress_bar()
        try:
            with interruptible() as cancel:
                vol.extract(path, dest, progress=bar, cancel=cancel)
        finally:
            end_bar(bar)
    return 0


def _inside(vol, path: str, name: str) -> str:
    """Like cp and mv: an existing folder as target means "into it"."""
    if path == "/" or (vol.exists(path) and vol.stat(path).is_dir):
        return path.rstrip("/") + "/" + name
    return path


def cmd_put(args) -> int:
    local = os.path.abspath(args.local)
    if not os.path.exists(local):
        raise FatxError(f"{args.local} does not exist")
    with contextlib.closing(open_disk(args.source, writable=True)) as disk:
        vol, path = resolve(disk, args.path)
        dest = _inside(vol, path, os.path.basename(local))
        bar = progress_bar()
        try:
            with interruptible() as cancel:
                vol.inject(local, dest, progress=bar, cancel=cancel, overwrite=args.overwrite)
        finally:
            end_bar(bar)
            vol.flush()
        for item in vol.skipped:
            print(f"skipped (link or special file): {clean(item)}", file=sys.stderr)
    return 0


def cmd_rm(args) -> int:
    with contextlib.closing(open_disk(args.source, writable=True)) as disk:
        vol, path = resolve(disk, args.path)
        if path == "/":
            raise FatxError("this would remove a whole partition; use format for that")
        entry = vol.stat(path)
        if entry.is_dir and not args.recursive:
            raise FatxError(f"{args.path} is a folder (use -r)")
        kind = "folder and everything in it" if entry.is_dir else "file"
        confirm(f"Delete the {kind} {clean(args.path)} from {args.source}.",
                clean(entry.name), args.yes)
        vol.remove(path, recursive=args.recursive)
        vol.flush()
    return 0


def cmd_mkdir(args) -> int:
    with contextlib.closing(open_disk(args.source, writable=True)) as disk:
        vol, path = resolve(disk, args.path)
        if args.parents:
            step = ""
            for piece in path.strip("/").split("/"):
                step += "/" + piece
                if piece and not vol.exists(step):
                    vol.mkdir(step)
        else:
            vol.mkdir(path)
        vol.flush()
    return 0


def cmd_mv(args) -> int:
    with contextlib.closing(open_disk(args.source, writable=True)) as disk:
        vol, src = resolve(disk, args.path)
        vol2, dst = resolve(disk, args.dest)
        if vol is not vol2:
            raise FatxError("mv works within one partition; use get and put between partitions")
        if src == "/":
            raise FatxError("a partition cannot be moved")
        if src.lower() != dst.lower():
            dst = _inside(vol, dst, src.rsplit("/", 1)[1])
        vol.rename(src, dst)
        vol.flush()
    return 0


def cmd_check(args) -> int:
    bad = 0
    with contextlib.closing(open_disk(args.source)) as disk:
        chosen = disk.partitions
        if args.partition:
            chosen = [split_target(disk, args.partition.rstrip(":") + ":")[0]]
        for p in chosen:
            if not p.formatted:
                print(f"{p.letter}: not formatted")
                bad += bool(args.partition)
                continue
            try:
                problems = disk.volume(p.letter).check()
            except FatxError as exc:
                problems = [str(exc)]
            bad += len(problems)
            print(f"{p.letter}: {'OK' if not problems else f'{len(problems)} problem(s)'}")
            for text in problems:
                print(f"  {clean(text)}")
        if not chosen:
            print("no partitions found")
            bad = 1
    return 1 if bad else 0


def cmd_create_image(args) -> int:
    create_image(args.image, args.size, f_size=args.f_size, g_size=args.g_size,
                 write_table=not args.no_table)
    print(f"created {args.image} ({human(args.size)})")
    return 0


def _agree_to_erase(source: str):
    """The PC disk the user agreed to erase, or None if it holds no PC data."""
    real = os.path.realpath(source)
    device = next((d for d in devices.list_devices() if d.path == real), None)
    # open_device gives the reason for refusing these.
    if device is None or device.is_system or device.in_use or not device.foreign:
        return None
    if not sys.stdin.isatty():
        raise FatxError("erasing a disk with PC data must be confirmed at a terminal")
    confirm(f"{device.path} ({clean(device.model)}, {human(device.size)}) contains PC data:\n  "
            + "\n  ".join(clean(x) for x in device.foreign)
            + "\nALL of it will be erased to make an Xbox disk.", device.path, False)
    return device


@contextlib.contextmanager
def _open_to_erase(source: str, erase_foreign: bool):
    """-> (disk, the PC disk the user agreed to erase or None)"""
    agreed = _agree_to_erase(source) if erase_foreign and not os.path.isfile(source) else None
    with contextlib.closing(open_disk(source, writable=True, allow_foreign=agreed is not None)) as disk:
        # Names like /dev/sdb can move to another disk while the question
        # is on screen. The disk is held open now, so this comparison lasts.
        if agreed and agreed not in devices.list_devices():
            raise FatxError(f"{agreed.path} changed since you confirmed; nothing was erased")
        yield disk, agreed


def _preloads(items, letter=None, option="--preload") -> dict:
    """["E=folder"] -> {"E": "folder"}"""
    found = {}
    for item in items or ():
        name, equals, path = item.partition("=")
        key = name.strip().rstrip(":").upper()
        if not equals or not key or not path:
            raise FatxError(f"{option} {item!r} should look like E=folder or E=file.zip")
        if key in found:
            raise FatxError(f"{option} names partition {key} twice")
        if letter and key != letter:
            raise FatxError(f"{option} {key} does not belong to the partition being formatted")
        found[key] = path
    return found


def _plan_for(args, size: int):
    from . import formatting
    sizes = {"f_size": args.f_size, "g_size": args.g_size}
    preset = args.preset
    if preset and args.no_table and preset.startswith("table"):
        raise FatxError(f"--no-table does not go with --preset {preset}")
    if preset is None:
        preset = "table-custom"
        if args.no_table:
            if args.f_size or args.g_size:
                raise FatxError("custom partition sizes need a partition table")
            preset = "stock" if args.f_size == 0 else "f-only-no-table"
            sizes = {}
    return formatting.plan(size, preset, **sizes)


def cmd_format(args) -> int:
    whole = args.partition is None
    extra = bool(args.preset or args.wipe or args.preload)
    if whole and args.cluster_size:
        raise FatxError("--cluster-size needs a partition letter")
    if not whole and (args.f_size or args.g_size or args.no_table or args.preset):
        raise FatxError("--preset, --f-size, --g-size and --no-table are for a whole disk")
    if not whole and args.erase_foreign:
        raise FatxError("--erase-foreign is for a whole disk")
    with _open_to_erase(args.source, args.erase_foreign) as (disk, agreed):
        if extra:
            from . import formatting
            letter = None if whole else split_target(disk, args.partition.rstrip(":") + ":")[0].letter
            preload = _preloads(args.preload, letter)
            if whole:
                plan = _plan_for(args, disk.io.size)
                text = "\n".join([f"  {p.letter:<5} {human(p.size):>10}  {p.cluster_size >> 10}K clusters"
                                  for p in plan.partitions] + [f"  note: {w}" for w in plan.warnings])
                if agreed:
                    print(text, file=sys.stderr)
                else:
                    confirm(f"Erase ALL partitions on {args.source} and make a new Xbox disk:\n{text}",
                            os.path.basename(args.source), args.yes)
                with long_job() as job:
                    skipped = formatting.apply(disk, plan, args.wipe, preload,
                                               clear_foreign=agreed is not None, **job)
            else:
                confirm(f"Erase partition {letter}: on {args.source}.", f"{letter}:", args.yes)
                with long_job() as job:
                    skipped = formatting.format_partition(
                        disk, letter, args.cluster_size, args.wipe, preload.get(letter), **job)
            for item in skipped:
                print(f"skipped (link or special file): {clean(item)}", file=sys.stderr)
        elif agreed:
            disk.format_disk(f_size=args.f_size, g_size=args.g_size,
                             write_table=not args.no_table)
            # Old signatures outside the new structures would keep marking this
            # as a PC disk: btrfs and others near the start, GPT and RAID at the end.
            disk.io.zero(0x800, 0x80000 - 0x800)
            disk.io.zero(disk.io.size - 0x20000, 0x20000)
        elif whole:
            confirm(f"Erase ALL partitions on {args.source} and make a new Xbox disk.",
                    os.path.basename(args.source), args.yes)
            disk.format_disk(f_size=args.f_size, g_size=args.g_size,
                             write_table=not args.no_table)
        else:
            letter = split_target(disk, args.partition.rstrip(":") + ":")[0].letter
            confirm(f"Erase partition {letter}: on {args.source}.", f"{letter}:", args.yes)
            disk.format_partition(letter, cluster_size=args.cluster_size)
    print("formatted")
    return 0


def _print_checks(checks) -> None:
    for c in checks:
        print(f"{c.level.upper():<5}{clean(c.text)}")


def cmd_build(args) -> int:
    from . import builder
    sources = {}
    if args.kit:
        sources = builder.read_kit(args.kit)
        for name in builder.kit_leftovers(args.kit):
            print(f"not used from the kit: {clean(name)}", file=sys.stderr)
    sources.update(_preloads(args.files, option="--from"))
    folders = not args.no_folders
    if args.check:
        if args.preset or args.f_size is not None or args.g_size is not None or args.dry_run:
            raise FatxError("--check only looks at files; leave out the layout options and --dry-run")
        if args.target and sources:
            raise FatxError("--check looks at either one SOURCE or at --kit and --from")
        if sources or (args.target and os.path.isdir(args.target)):
            checks = builder.inspect(sources or builder.read_kit(args.target), args.mode, folders)
        elif args.target:
            with contextlib.closing(open_disk(args.target)) as disk:
                checks = builder.inspect_disk(disk, args.mode)
        else:
            raise FatxError("name a kit folder, a disk or a disk image to check")
        _print_checks(checks)
        return 1 if any(c.level == "stop" for c in checks) else 0
    if not args.target:
        raise FatxError("name the disk or disk image to build")
    if not args.mode:
        raise FatxError(f"--mode is needed: {' or '.join(builder.MODES)}")
    preset = args.preset
    if preset is None and (args.f_size is not None or args.g_size is not None):
        preset = "table-custom"
    with contextlib.closing(open_disk(args.target, writable=not args.dry_run)) as disk:
        with long_job() as job:
            plan = builder.make_plan(disk.io.size, preset, sources, args.mode, folders,
                                     f_size=args.f_size, g_size=args.g_size, cancel=job["cancel"])
        for p in plan.partitions:
            print(f"  {p.letter:<5} {human(p.size):>10}  {p.cluster_size >> 10}K clusters")
        if plan.folders:
            print(f"  new folders: {', '.join(plan.folders)}")
        _print_checks(plan.checks)
        if not plan.can_build:
            raise FatxError("this cannot be built; nothing was written")
        if args.dry_run:
            print("dry run: nothing was written")
            return 0
        # Only an image can be erased without typing its name.
        confirm(f"Erase EVERYTHING on {args.target} and build an Xbox disk with {plan.files:,} files "
                f"({human(plan.bytes)}).", os.path.basename(args.target),
                args.yes and os.path.isfile(args.target))
        with long_job() as job:
            report = builder.build(disk, plan, **job)
    for item in report.skipped:
        print(f"skipped (link or special file): {clean(item)}", file=sys.stderr)
    print(f"{report.files:,} files ({human(report.bytes)}) written and verified")
    print("The finished disk:")
    _print_checks(report.checks)
    for text in report.problems:
        print(f"PROBLEM {clean(text)}", file=sys.stderr)
    return 0 if report.ok else 1


def _partition(disk: Disk, text: str):
    return split_target(disk, text.rstrip(":") + ":")[0]


def cmd_backup(args) -> int:
    from . import backup
    with contextlib.closing(open_disk(args.source)) as disk:
        offset, size = 0, None
        if args.partition:
            p = _partition(disk, args.partition)
            offset, size = p.offset, p.size
        with long_job() as job:
            digest = backup.backup(disk.io, args.dest, offset, size, not args.no_sparse,
                                   not args.no_verify, check_space=not args.ignore_space, **job)
    print(f"{digest}  {args.dest}")
    return 0


def cmd_restore(args) -> int:
    from . import backup
    with contextlib.closing(open_disk(args.source, writable=True)) as disk:
        offset, size, what = 0, None, f"EVERYTHING on {args.source}"
        name = os.path.basename(args.source)
        if args.partition:
            p = _partition(disk, args.partition)
            offset, size = p.offset, disk._declared[p.letter]
            what, name = f"partition {p.letter}: on {args.source}", f"{p.letter}:"
        confirm(f"Replace {what} with {args.backup}.", name, args.yes)
        with long_job() as job:
            digest = backup.restore(args.backup, disk.io, offset, size, not args.no_verify,
                                    allow_smaller=args.allow_smaller, sha256=args.sha256, **job)
        disk.reload()
    print(f"restored, sha256 {digest}")
    return 0


def cmd_undelete(args) -> int:
    from . import recover
    if (args.item is None) != (args.dest is None):
        raise FatxError("--item needs a place to copy to, and the other way round")
    with contextlib.closing(open_disk(args.source)) as disk:
        vol, _ = resolve(disk, _partition(disk, args.partition).letter + ":")
        with long_job() as job:
            found = recover.scan(vol, **job)
        if args.item is None:
            for i, d in enumerate(found, 1):
                when = d.modified.strftime("%Y-%m-%d %H:%M") if d.modified else "-"
                print(f"{i:>5} {d.chance:<7} {d.size:>11} {when:<16} "
                      f"{clean(d.path_hint)}{'/' if d.is_dir else ''}")
            if found:
                print("Copy one out with --item NUMBER DEST. Even \"good\" is a guess: it assumes "
                      "the file was stored in one piece.", file=sys.stderr)
            else:
                print("nothing deleted was found", file=sys.stderr)
            return 0
        if not 1 <= args.item <= len(found):
            raise FatxError(f"there is no item {args.item}")
        item, dest = found[args.item - 1], args.dest
        if os.path.isdir(dest):
            dest = os.path.join(dest, item.name)
        with long_job() as job:
            notes = recover.recover(vol, item, dest, **job)
    for note in notes:
        print(f"warning: {clean(note)}", file=sys.stderr)
    print(f"copied to {clean(dest)}")
    return 0


def cmd_table(args) -> int:
    from . import parttable
    writing = args.action in ("restore", "write", "remove")
    if writing and not args.backup:
        raise FatxError("--backup FILE is needed: the old sector is saved there first")
    if args.action in ("save", "restore") and not args.file:
        raise FatxError(f"table {args.action} needs a file")
    if args.action not in ("save", "restore") and args.file:
        raise FatxError(f"table {args.action} takes no file")
    with contextlib.closing(open_disk(args.source, writable=writing)) as disk:
        io = disk.io
        if args.action == "show":
            table = parttable.read(io)
            if table is None:
                print("no partition table")
                return 0
            for e in table.entries:
                if e.in_use:
                    print(f"{e.letter:<5} offset {e.offset:#014x}  {human(e.size):>10}  {clean(e.label)}")
            for text in table.warnings:
                print(f"warning: {text}")
            return 0
        if args.action == "save":
            parttable.save(io, args.file)
            print(f"saved to {args.file}")
            return 0
        confirm(f"Change the partition table of {args.source}; partition contents are not touched.",
                os.path.basename(args.source), args.yes, f"The old one is saved to {args.backup}.")
        how = {"backup_path": args.backup, "force": args.force}
        if args.action == "restore":
            parttable.restore(args.file, io, **how)
        elif args.action == "write":
            parttable.write_standard(io, args.f_size, args.g_size, **how)
        else:
            parttable.remove(io, **how)
        disk.reload()
    print(f"done; the old sector is in {args.backup}")
    return 0


def cmd_sectors(args) -> int:
    from . import sectors
    with contextlib.closing(open_disk(args.source)) as disk:
        lba = args.lba
        if args.find is not None or args.find_hex is not None:
            try:
                want = args.find.encode() if args.find is not None else bytes.fromhex(args.find_hex)
            except ValueError:
                raise FatxError(f"{args.find_hex!r} is not hexadecimal") from None
            with long_job() as job:
                hit = sectors.find(disk.io, want, lba * 512, **job)
            if hit is None:
                print("not found", file=sys.stderr)
                return 1
            print(f"found at byte {hit:#x} (sector {hit // 512})")
            lba = hit // 512
        for i in range(args.count):
            print(sectors.hexdump(sectors.read(disk.io, lba + i), (lba + i) * 512))
    return 0


def cmd_repair(args) -> int:
    from . import repair
    if args.undo:
        with contextlib.closing(open_disk(args.source, writable=True)) as disk:
            confirm(f"Put back what a repair changed on {args.source}, from {args.undo}.",
                    os.path.basename(args.source), args.yes)
            with long_job() as job:
                repair.undo(disk.io, args.undo, force=args.force, **job)
            disk.reload()
        print("the repair was undone")
        return 0
    if not args.partition:
        raise FatxError("name the partition to repair, for example E")
    with contextlib.closing(open_disk(args.source, writable=bool(args.undo_file))) as disk:
        part = _partition(disk, args.partition)
        vol = resolve(disk, part.letter + ":")[0]
        with long_job() as job:
            fixes = repair.plan(vol, **job)
        for f in fixes:
            print(f"{f.kind:<10} {clean(f.path + ': ' if f.path else '')}{clean(f.description)}")
        if not fixes:
            print("nothing to repair")
            return 0
        if not args.undo_file:
            print("Nothing was changed. Add --undo-file FILE to carry this out.", file=sys.stderr)
            return 1
        confirm(f"Make these {len(fixes)} repairs on partition {part.letter}: of {args.source}.",
                f"{part.letter}:", args.yes, f"They can be undone with {args.undo_file}.")
        with long_job() as job:
            done = repair.apply(vol, fixes, args.undo_file, **job)
    print(f"{len(done)} repairs done; go back with: repair {args.source} --undo {args.undo_file}")
    return 0


def cmd_memory_unit(args) -> int:
    from . import formatting
    if args.size and args.erase_foreign:
        raise FatxError("--erase-foreign is for a USB stick, not a new image")
    if args.size:
        formatting.create_memory_unit(args.image, args.size, args.cluster_size)
        print(f"created {args.image} ({human(args.size)})")
        return 0
    with _open_to_erase(args.image, args.erase_foreign) as (disk, agreed):
        if disk.io.size > 4 << 30:
            print("note: consoles are reported to accept only sticks of up to 4 GB", file=sys.stderr)
        if not agreed:
            confirm(f"Erase {args.image} and make it a memory unit.", os.path.basename(args.image), args.yes)
        formatting.format_memory_unit(disk.io, args.cluster_size, clear_foreign=agreed is not None)
        disk.reload()
    print("formatted")
    return 0


def _read_eeprom(path: str):
    from . import eeprom
    try:
        with open(path, "rb") as f:
            return eeprom.parse(f.read(4096))
    except OSError as exc:
        raise FatxError(f"cannot read {path}: {exc.strerror}") from exc


def cmd_eeprom(args) -> int:
    e = _read_eeprom(args.file)
    for name, value in (("version", e.version), ("serial", e.serial), ("MAC", e.mac),
                        ("region", e.region), ("video", e.video),
                        ("checksums", "ok" if e.checksums_ok else "WRONG")):
        print(f"{name:<13}{clean(value if value is not None else 'unreadable')}")
    if not args.show_key:
        print(f"{'disk key':<13}{'present; --show-key prints it' if e.hdd_key else 'unreadable'}")
    else:
        print(f"{'disk key':<13}{e.hdd_key.hex() if e.hdd_key else 'unreadable'}")
        print(f"{'online key':<13}{e.online_key.hex()}")
    return 0


def cmd_security(args) -> int:
    from . import atasec
    locking, file = args.action == "lock", args.recovery_file
    if locking and not file:
        raise FatxError("lock needs --recovery-file FILE, a new file that will hold the password")
    if locking and os.path.lexists(file):
        raise FatxError(f"{file} already exists; choose a new name for the recovery file")
    if file and args.eeprom and not locking:
        raise FatxError("give either --recovery-file or --eeprom")
    state = atasec.status(args.source)
    if args.action != "status":
        # An argument would show up in the process list, so the key is typed or comes from a file.
        from . import eeprom
        if file and not locking:
            key = None
        elif args.eeprom:
            key = _read_eeprom(args.eeprom).hdd_key
            if key is None:
                raise FatxError(f"{args.eeprom} has no readable hard disk key")
        else:
            key = eeprom.parse_hdd_key(getpass.getpass("Hard disk key of the console (hidden): "))
            # Nothing else can tell a mistyped key from the right one.
            if locking and key != eeprom.parse_hdd_key(getpass.getpass("The same key again: ")):
                raise FatxError("the two keys differ; nothing was changed")
        password = eeprom.hdd_password(key, state.model, state.serial) if key else \
            atasec.load_recovery(file, state)
        if locking:
            # Always typed, --yes or not: the wrong key here shuts out the right console.
            file = os.path.abspath(file)
            confirm(f"Lock {args.source} ({clean(state.model)}, serial {clean(state.serial.strip())}) with a "
                    "password made from this console's key.\n"
                    "Nothing on the disk changes, and it stays readable until it loses power or is reset. After that "
                    "only this console, or someone with the key or the recovery file, can open it.\n"
                    f"The password will be saved in {clean(file)}. Keep a copy away from this disk.",
                    args.source, False, "Keep the disk's power on, and the computer awake, until this is done.")
            state = atasec.lock(args.source, password, file, power_cycled=args.power_cycled)
            print(f"The password is set. The disk stays readable until it loses power or is reset, "
                  f"then it is locked.\nRecovery file: {clean(file)}\n{atasec.LOCKED_NOTE}")
        elif args.action == "unlock":
            state = atasec.unlock(args.source, password, power_cycled=args.power_cycled)
        else:
            confirm(f"Remove the password from {args.source} ({clean(state.model)}).\n"
                    "An unmodified console will not accept the disk without it.", args.source, args.yes,
                    "Only that console's key can put it back.")
            state = atasec.disable(args.source, password, power_cycled=args.power_cycled)
    print("EXPERIMENTAL: this has not been tried on a real drive", file=sys.stderr)
    print(f"{clean(state.model.strip())}")
    for name in ("supported", "enabled", "locked", "frozen", "expired"):
        print(f"{name:<11}{'yes' if getattr(state, name) else 'no'}")
    return 0


def cmd_health(args) -> int:
    info = devices.health(args.source)
    for name in ("model", "serial", "firmware"):
        print(f"{name:<20}{clean(info[name] or '-')}")
    if info["smart"] is None:
        print(clean(info["note"] or "SMART is not available"))
        return 0
    for name, value in info["smart"].items():
        if name == "updated":
            value = datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
        elif isinstance(value, bool):
            value = "yes" if value else "NO"
        print(f"{name.replace('_', ' '):<20}{'unknown' if value is None else value}")
    return 0


def cmd_mount(args) -> int:
    from .fusefs import mount
    with contextlib.closing(open_disk(args.source, writable=args.write)) as disk:
        print(f"{args.source} on {args.mountpoint} "
              f"({'read-write' if args.write else 'read-only'}); Ctrl+C or "
              f"'fusermount3 -u {args.mountpoint}' unmounts", flush=True)
        mount(disk, args.mountpoint, foreground=True, read_only=not args.write)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="greenbox", description="Manage original Xbox (FATX) disks and disk images.",
        epilog="SOURCE is an image file or a disk such as /dev/sdX. Paths on it look like "
               "E:/UDATA. Disks are opened read-only unless the command changes something.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, run, text, source=True):
        p = sub.add_parser(name, help=text, description=text)
        p.set_defaults(run=run)
        if source:
            p.add_argument("source", metavar="SOURCE")
        return p

    add("devices", cmd_devices, "list the disks in this computer", source=False)
    add("info", cmd_info, "show partitions and free space")
    p = add("ls", cmd_ls, "list a folder, or the partitions")
    p.add_argument("path", nargs="?")
    p.add_argument("-l", "--long", action="store_true", help="sizes, dates and attributes")
    p.add_argument("-R", "--recursive", action="store_true")
    p = add("get", cmd_get, "copy a file or folder from the Xbox disk")
    p.add_argument("path")
    p.add_argument("dest", nargs="?", default=".")
    p.add_argument("--overwrite", action="store_true")
    p = add("put", cmd_put, "copy a file or folder to the Xbox disk")
    p.add_argument("local")
    p.add_argument("path")
    p.add_argument("--overwrite", action="store_true", help="replace files that exist")
    p = add("rm", cmd_rm, "delete a file or folder")
    p.add_argument("path")
    p.add_argument("-r", "--recursive", action="store_true")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p = add("mkdir", cmd_mkdir, "make a folder")
    p.add_argument("path")
    p.add_argument("-p", "--parents", action="store_true")
    p = add("mv", cmd_mv, "move or rename within a partition")
    p.add_argument("path")
    p.add_argument("dest")
    p = add("check", cmd_check, "look for damage; changes nothing")
    p.add_argument("partition", nargs="?")
    p = add("create-image", cmd_create_image, "make a new formatted disk image", source=False)
    p.add_argument("image")
    p.add_argument("size", type=parse_size, help="for example 8G")
    p2 = add("format", cmd_format, "erase and format a disk or one partition")
    p2.add_argument("partition", nargs="?", help="letter; without it the whole disk")
    p2.add_argument("--cluster-size", type=parse_size)
    p2.add_argument("--yes", action="store_true", help="do not ask")
    p2.add_argument("--erase-foreign", action="store_true",
                    help="allow erasing a disk with PC data; asks you to type its path")
    for q in (p, p2):
        q.add_argument("--f-size", type=parse_size)
        q.add_argument("--g-size", type=parse_size)
        q.add_argument("--no-table", action="store_true", help="do not write a partition table")
    p2.add_argument("--preset", choices=["stock", "f-only-no-table", "table-split", "table-f-max",
                                         "table-custom"], help="layout for a whole disk")
    p2.add_argument("--wipe", action="store_true", help="overwrite everything with zeros first")
    p2.add_argument("--preload", action="append", metavar="E=FOLDER",
                    help="fill a partition from a folder or zip file; can be repeated")

    p = add("build", cmd_build, "erase a disk and prepare it for a modified console from your own files",
            source=False)
    p.add_argument("target", nargs="?", metavar="TARGET",
                   help="disk or existing image; with --check, a kit folder, disk or image")
    p.add_argument("--mode", choices=["modchip", "softmod"], help="how the console is modified")
    p.add_argument("--kit", metavar="FOLDER", help="folder with subfolders named C, E, F or G")
    p.add_argument("--from", dest="files", action="append", metavar="C=PATH",
                   help="folder or zip for one partition, instead of the kit's; can be repeated")
    p.add_argument("--preset", choices=["stock", "f-only-no-table", "table-split", "table-f-max",
                                        "table-custom"], help="layout; without it, no partition table")
    p.add_argument("--f-size", type=parse_size)
    p.add_argument("--g-size", type=parse_size)
    p.add_argument("--no-folders", action="store_true", help="do not add the usual empty folders")
    p.add_argument("--dry-run", action="store_true", help="show the plan and write nothing")
    p.add_argument("--check", action="store_true", help="only look at the files; write nothing")
    p.add_argument("--yes", action="store_true", help="do not ask (disk images only)")

    p = add("backup", cmd_backup, "copy a whole disk or one partition to an image file")
    p.add_argument("dest", metavar="FILE")
    p.add_argument("--partition", metavar="LETTER")
    p.add_argument("--no-verify", action="store_true", help="do not read the copy back")
    p.add_argument("--no-sparse", action="store_true", help="store empty areas, too")
    p.add_argument("--ignore-space", action="store_true",
                   help="start even if the full size may not fit")
    p = add("restore", cmd_restore, "write a backup back to a disk or partition")
    p.add_argument("backup", metavar="FILE")
    p.add_argument("--partition", metavar="LETTER")
    p.add_argument("--allow-smaller", action="store_true",
                   help="accept a backup of a smaller whole disk")
    p.add_argument("--sha256", help="refuse the backup unless it has this checksum")
    p.add_argument("--no-verify", action="store_true", help="do not read the disk back")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p = add("undelete", cmd_undelete, "list deleted files, or copy one to this computer")
    p.add_argument("partition", metavar="LETTER")
    p.add_argument("dest", nargs="?")
    p.add_argument("--item", type=int, metavar="NUMBER", help="number from the list")
    p = add("table", cmd_table, "look at or change the partition table", source=False)
    p.add_argument("action", choices=["show", "save", "restore", "write", "remove"])
    p.add_argument("source", metavar="SOURCE")
    p.add_argument("file", nargs="?", metavar="FILE", help="for save and restore")
    p.add_argument("--backup", metavar="FILE", help="where a change saves the old sector")
    p.add_argument("--f-size", type=parse_size)
    p.add_argument("--g-size", type=parse_size)
    p.add_argument("--force", action="store_true",
                   help="allow a table that makes partitions unreadable")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p = add("sectors", cmd_sectors, "show raw sectors")
    number = functools.partial(int, base=0)
    number.__name__ = "number"
    p.add_argument("lba", nargs="?", type=number, default=0)
    p.add_argument("count", nargs="?", type=number, default=1)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--find", metavar="TEXT", help="search from there on")
    g.add_argument("--find-hex", metavar="HEX")
    p = add("repair", cmd_repair, "show what a repair would do; with --undo-file, do it")
    p.add_argument("partition", nargs="?", metavar="LETTER")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--undo-file", metavar="FILE", help="carry it out, saving the way back here")
    g.add_argument("--undo", metavar="FILE", help="undo an earlier repair")
    p.add_argument("--force", action="store_true",
                   help="undo although the disk changed (only after a cut-off repair)")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p = add("memory-unit", cmd_memory_unit, "make a memory unit image, or format an existing one "
            "or a USB stick (not verified on hardware)", source=False)
    p.add_argument("image", help="image file, or a USB stick such as /dev/sdX")
    p.add_argument("size", nargs="?", type=parse_size, help="for a new image, for example 8M")
    p.add_argument("--cluster-size", type=parse_size, help="4K, 8K or 16K (default)")
    p.add_argument("--erase-foreign", action="store_true",
                   help="allow erasing a stick with PC data; asks you to type its path")
    p.add_argument("--yes", action="store_true", help="do not ask")
    p = add("eeprom", cmd_eeprom, "show a console's EEPROM backup", source=False)
    p.add_argument("file")
    p.add_argument("--show-key", action="store_true", help="print the secret keys, too")
    p = add("security", cmd_security, "EXPERIMENTAL: state of the disk's password; lock, unlock or remove it",
            source=False)
    p.add_argument("action", choices=["status", "lock", "unlock", "disable"])
    p.add_argument("source", metavar="DISK")
    p.add_argument("--eeprom", metavar="FILE", help="take the key from here instead of asking")
    p.add_argument("--recovery-file", metavar="FILE", help="lock: the new file to save the password in; "
                   "unlock, disable: take the password from this file")
    p.add_argument("--power-cycled", action="store_true",
                   help="the drive was off and on since the last failed attempt")
    p.add_argument("--yes", action="store_true", help="do not ask (lock always asks)")
    add("health", cmd_health, "show the condition of a disk")
    p = add("mount", cmd_mount, "show the disk as a folder")
    p.add_argument("mountpoint")
    p.add_argument("--write", action="store_true", help="allow changes")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except Aborted as exc:
        print(f"greenbox: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("greenbox: stopped", file=sys.stderr)
        return 130
    except BrokenPipeError:
        # The reader (head, less) went away; keep Python from complaining too.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
    except (FatxError, OSError) as exc:
        print(f"greenbox: {clean(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
