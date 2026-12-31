# Greenbox

Greenbox opens original Xbox (FATX) hard drives, memory units, USB sticks and disk images on Linux, in a window or from the terminal.

> **Early version, tested mostly on disk images.** On real hardware, reading, writing, locking and unlocking have worked on a hard drive, and two USB sticks have worked, one of them formatted by Greenbox and used on a console. Back up your drive before you change anything, and please report what works and what doesn't.
>
> Greenbox is an independent project. It is not affiliated with, or endorsed by, Microsoft or FATXplorer, and contains no code from either.

![The Greenbox window showing the partitions of a disk image](docs/window.png)

## What it does

- Browse the C, E, F, G and cache partitions, and copy files in and out
- Create, rename, move and delete files and folders
- Mount a disk as a normal folder
- Back up and restore a whole disk or one partition
- Format a disk or partition, with F and G sizes you choose, a full wipe, and files copied on from a folder or zip
- View, save, restore, write or remove the partition table
- List deleted files and copy them to your computer
- Check a partition for damage and repair it, with an undo file
- Make disk images and memory unit images, and format USB sticks as memory units
- Read a console's EEPROM backup
- Show drive details, drive health and raw sectors
- Build a drive for a modified console step by step: format it, copy your own files on, and check every copy
- **Experimental:** lock or unlock an Xbox drive with its own console's EEPROM backup or hard disk key

It does not support Xbox 360 drives.

## Install

### AppImage

Needs a 64-bit Intel or AMD PC and a Linux distribution from about 2022 or later. Download `Greenbox-*-x86_64.AppImage` from the Releases page, then:

```
chmod +x Greenbox-*-x86_64.AppImage
./Greenbox-*-x86_64.AppImage
```

Everything is inside except `fuse3` (to mount disks as folders), `udisks2` (to open real drives) and Python 3.11 or newer (only to unlock drives). Most distributions include the first two. If the window does not open on an X11 desktop, install `libxcb-cursor0` (Debian, Ubuntu) or `xcb-util-cursor` (Fedora, Arch).

### From source

You need Python 3.11 or newer. On Arch or CachyOS, `sudo pacman -S --needed pyside6 python-gobject udisks2 fuse3` installs the rest. Then:

```
./install.sh
```

This installs for your user only, under `~/.local`. Run it again to update; `./uninstall.sh` removes it. For a system-wide Arch package, run `makepkg -si` in `packaging/`.

## Connect an Xbox drive

1. A drive from an unmodified console is locked with a password tied to that console. It cannot be read until it is unlocked. Greenbox can try this (Tools menu, or `greenbox security`), but the feature is experimental and has had little testing on real drives.
2. Connect the drive with a SATA or USB adapter. Many USB adapters cannot unlock drives.
3. Open it read-only first. Check that the partitions and files look right.
4. Make a backup before you turn changes on.

**About unlocking.** Unlocking lasts until the drive loses power. *Removing* the password lasts until you lock the drive again, and an unmodified console refuses a drive without its password. Greenbox stops after one failed try, because drives accept only a few before they need a power cycle.

## Lock a drive

A console with its original BIOS, softmodded ones included, only accepts a drive locked with that console's own key. Most consoles with a modchip or custom BIOS don't need this.

**This is experimental. Locking and unlocking have worked on a real drive, but have had little testing. A failed lock can leave you unable to use the drive, so try it on a spare one first.**

You need the console's EEPROM backup or hard disk key. Use the drive password window in the Tools menu, or:

```
greenbox security lock /dev/sdX --eeprom eeprom.bin --recovery-file drive.json
```

Greenbox saves the password to the recovery file before it touches the drive, then sets the password, checks that the drive accepts it, and sets it again. Keep a copy of the recovery file on another device: it can unlock that drive on any PC. Treat it like a password.

If Greenbox says the check failed, **leave the drive powered on** and follow the message.

A successful check can't rule out every adapter fault. Before you rely on a locked drive, copy your data off it, turn its power off and on, and unlock it with the recovery file. The drive also locks itself if the computer sleeps or restarts.

Reading a drive's lock status, locking and unlocking it run a small helper as root, after your system asks for your password. With `./install.sh`, that helper is in your home folder, where other programs you run could change it. The system-wide package avoids this.

## Build a drive for a modified console

Use **Tools > Build Xbox Drive**, or `greenbox build --help`. Greenbox formats the drive or a new disk image, copies your files on, compares every copy with the original and checks each partition.

![Choosing files for each partition in the drive builder](docs/build.png)

You supply the dashboard and softmod files. Greenbox contains no Microsoft or softmod files and can't tell you where to get them. The easiest way is one folder with subfolders named `C`, `E`, `F` and `G`.

It warns about missing or damaged files, but a clean result is not a promise that the console will start: that depends on your console, BIOS and files.

## How your other disks are protected

- Everything opens read-only until you allow changes.
- Greenbox never writes to a disk this computer is using.
- It refuses to write to a disk that holds PC partitions or files. To turn a spare PC disk into an Xbox disk, use `greenbox format --erase-foreign /dev/sdX` in a terminal and type the device path when asked. This erases the whole disk.

A disk with no partition table and contents Linux doesn't recognise looks blank, so always check the model and size.

## USB sticks and memory units

Greenbox opens sticks and memory units that a console formatted, like any other drive. To make one from a normal USB stick, which erases it, unmount it first:

```
udisksctl unmount -b /dev/sdX1
greenbox memory-unit --erase-foreign /dev/sdX
```

You type the device path to confirm. This is a quick format: old files are no longer listed, but recovery tools may still find them. A stick with nothing on it can also be formatted in the window. Consoles are reported to accept only sticks of up to 4 GB; Greenbox refuses to format 8 GB or more this way. One 256 MB stick formatted by Greenbox has been tried on a console, and it worked. If yours is not accepted, format it on the console and open it here.

Memory units made with Greenbox 0.3.0 store their cluster size in a way consoles may not understand. They still open here; to convert one, copy the files off and run `greenbox memory-unit` on it.

Xbox 360 sticks are not supported.

## Large drives

F and G need a modified console. Partitions over 1 TiB use 128 KB clusters, which only some BIOSes can read. The layout of the extended partition table has not been checked against real hardware.

## Terminal

Paths on the Xbox disk start with the partition letter. The source is an image file or a disk such as `/dev/sdX`.

```
greenbox devices                                  # list disks
greenbox info disk.img                            # partitions and free space
greenbox ls -l disk.img E:/UDATA                  # list a folder
greenbox get disk.img E:/UDATA ./saves            # copy to this computer
greenbox put disk.img ./game E:/Games             # copy to the Xbox disk
greenbox backup /dev/sdX xbox.img                 # back up a whole disk
greenbox undelete disk.img E                      # list deleted files
greenbox check disk.img                           # look for damage
greenbox repair disk.img E --undo-file e.undo     # repair, with an undo file
greenbox create-image new.img 20G                 # make a formatted image
greenbox mount disk.img ./mnt                     # read-only; --write to change files
```

`greenbox --help` lists every command, and `greenbox COMMAND --help` its options. With the AppImage, use its file name in place of `greenbox`.

## Tests

```
QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests
```

The tests use temporary disk images and simulated drives, never real disks. Some of them compile `tools/fatxcheck.c`, a separate checker written to catch mistakes in the main engine, so they need `gcc`.

## Licence and thanks

Greenbox is under the [MIT License](LICENSE). Software bundled in the AppImage is listed in [THIRD-PARTY.md](packaging/THIRD-PARTY.md).

Format details came from the [xboxdevwiki](https://xboxdevwiki.net/), [libfatx](https://github.com/mborgerson/fatx) and [ReactOS](https://reactos.org/) projects' public work.
