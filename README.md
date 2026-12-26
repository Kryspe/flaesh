# Flash drives

A small Linux app for USB sticks and SD cards. Pick a drive, then copy its files to your PC, wipe it, format it, check that it is not a fake, or do all of that in one go. No terminal, no `sudo`.

| | | |
|---|---|---|
| ![Main window](docs/window.png) | ![Confirmation](docs/confirm.png) | ![Wiping](docs/wiping.png) |

- **Copy files to this PC** into a new dated folder. With several partitions, each gets its own subfolder.
- **Format** as exFAT, FAT32, NTFS or ext4, with an optional name. The app says what each one is good for.
- **Wipe completely** overwrites the whole drive with zeros first, with progress and time left. You can stop it.
- **Test for fake capacity** finds sticks that claim to be bigger than they are, before they eat your files.
- **Unplug safely** with the eject button next to each drive.
- A notification when a long job ends while you are in another window.
- Drives show up by themselves when you plug them in. Nothing stays running after you close the window.

## Which format?

| Format | Use it for | Needs |
|---|---|---|
| exFAT | Anything: Windows, Mac and Linux. The default | `exfatprogs` |
| FAT32 | Old TVs, car radios, consoles. Files up to 4 GB | `dosfstools` |
| NTFS | Mainly Windows | `ntfsprogs` (Debian and Ubuntu: `ntfs-3g`) |
| ext4 | Linux only | `e2fsprogs` |

A format is only offered when its tool is installed.

## Install

You need Python 3.12+, GTK 4, libadwaita 1.5+, udisks2 and rsync.

```sh
# Arch, CachyOS
sudo pacman -S --needed python-gobject libadwaita udisks2 rsync dosfstools exfatprogs ntfsprogs

# Fedora (untested)
sudo dnf install python3-gobject libadwaita udisks2 rsync dosfstools exfatprogs ntfsprogs

# Debian, Ubuntu (untested)
sudo apt install python3-gi gir1.2-adw-1 udisks2 rsync dosfstools exfatprogs ntfs-3g
```

Then:

```sh
git clone https://github.com/Kryspe/flashdisk.git
cd flashdisk
./install.sh
```

Open **Flash drives** from your launcher. You can also run `./flashdisk.py` without installing.

## What stops you from losing files

- Internal disks, and any drive the system runs from, are never listed.
- With copy and format together, nothing is erased unless every single file was copied.
- You confirm with the drive's name, its size and what is on it. Parts that cannot be copied, such as a locked encrypted partition, are listed there.
- If the drive was unplugged or swapped after you picked it, the app refuses, even if the new one got the same `/dev` name.
- A drive that another program is using is not touched.
- It will not copy a drive onto itself, or onto a PC without enough space.

## What a wipe can and cannot do

A normal format only makes a new, empty table of contents, so recovery tools can often bring old files back. **Wipe completely** overwrites everything the drive lets a computer reach, and those tools then find nothing.

It is not a guarantee against a lab. Flash drives keep spare memory cells that no computer can address, and old data can survive in them. [NIST SP 800-88r2](https://csrc.nist.gov/pubs/sp/800/88/r2/final) says that on flash with spare cells and wear levelling, overwriting makes it "infeasible for a user to sanitize all previous data". If the stick held something truly secret, destroy it. For next time, encrypt it from the start.

A wipe writes the whole drive once, so a big slow stick can take hours. The PC is kept from falling asleep meanwhile, but closing a laptop's lid can still suspend it.

## How the fake capacity test works

Cheap "2 TB" sticks are often 32 GB sticks that lie. Everything past the real size silently disappears, or overwrites your older files.

The test fills the freshly formatted drive with known data, reads all of it back, then deletes it. After every 256 MB it also re-checks older data, so a fake is caught soon after its real size runs out, not after a day of writing. An honest drive has to be written and read completely, which can take hours.

It covers what files can use: about 97 % of the drive with exFAT, FAT32 and NTFS, and about 86 % with ext4, which keeps some space for itself (measured on a small 600 MB drive).

For a command line tool that does this job, see [F3](https://github.com/AltraMayor/f3).

## How it works

One Python file. [udisks2](https://storaged.org/doc/udisks2-api/latest/), the service that desktop file managers use too, does the privileged work, and `rsync` does the copying. That is why there is no `sudo`: by default the logged-in user may format removable drives, but not system disks.

Drives up to 2 TiB get an MBR partition table, which old devices can read. Bigger ones get GPT.

## Tests

```sh
./test_flashdisk.py          # everything, about a minute
./test_flashdisk.py wipe     # one part
```

The tests never touch your disks. They boot your own system read-only in throwaway QEMU virtual machines with emulated USB sticks, then really format, copy, wipe, test and eject those. Two of the emulated drives lie about their size, in the two ways real fakes do. Needs `qemu`, `virtiofsd`, KVM and about 12 GB of free RAM, and expects the paths Arch uses.

**Status:** new. Tested this way on CachyOS, but not on real drives yet, so try it first on a stick you do not need.

## Not included

- **Writing ISO images.** [Impression](https://apps.gnome.org/Impression/) and [Fedora Media Writer](https://github.com/FedoraQt/MediaWriter) do that well.
- Several partitions on one drive, or resizing. Use GNOME Disks or GParted.

## License

[MIT](LICENSE)
