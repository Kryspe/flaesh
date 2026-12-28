# Flæsh

**A USB toolkit for Linux.** Say it like "flash": /flæʃ/ is how the dictionary writes it. Pick a USB stick or SD card, then copy its files to your PC, check that it is not a fake, wipe it, split it into partitions and format it, or do all of that in one go. No terminal, no password.

| | | |
|---|---|---|
| ![Main window](docs/window.png) | ![Confirmation](docs/confirm.png) | ![Wiping](docs/wiping.png) |

- **Copy files to this PC** into a new dated folder. With several partitions, each gets its own subfolder.
- **Format** as exFAT, FAT32, NTFS or ext4, with an optional name. The app says what each one is good for.
- **Partitions**: split the drive into up to four, each with its own format, name and size. The last one takes what is left.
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

You need GTK 4.10+, libadwaita 1.5+, udisks2 and rsync, and Rust 1.92+ to build it.

```sh
# Arch, CachyOS
sudo pacman -S --needed rust libadwaita udisks2 rsync dosfstools exfatprogs ntfsprogs

# Fedora (untested)
sudo dnf install cargo gcc libadwaita-devel udisks2 rsync dosfstools exfatprogs ntfsprogs

# Debian, Ubuntu (untested, get Rust from https://rustup.rs if theirs is too old)
sudo apt install cargo libadwaita-1-dev udisks2 rsync dosfstools exfatprogs ntfs-3g
```

Then:

```sh
git clone https://github.com/Kryspe/flaesh.git
cd flaesh
./install.sh
```

The first build takes a minute or two.

Open **Flæsh** from your launcher, typing "usb" finds it too. You can also run `cargo run --release` without installing.

## Partitions

Making partitions always erases the whole drive. The app cannot shrink or add to what is already there, use GNOME Disks or GParted for that.

Think twice before splitting a stick you use elsewhere: many TVs and radios, and Windows older than version 1703 (2017), only see the first partition.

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

The test formats the drive, fills it with known data and reads all of it back. Only then does it make the layout you asked for. After every 256 MB it also re-checks older data, so a fake is caught soon after its real size runs out, not after a day of writing. An honest drive has to be written and read completely, which can take hours.

It covers everything files can use, about 97 % of the drive.

For a command line tool that does this job, see [F3](https://github.com/AltraMayor/f3).

## How it works

Written in Rust: `src/lib.rs` finds the drives and does the work, `src/window.rs` is the window. [udisks2](https://storaged.org/doc/udisks2-api/latest/), the service that desktop file managers use too, does the privileged work, and `rsync` does the copying. That is why it never asks for a password: by default the logged-in user may format removable drives, but not system disks.

Drives up to 2 TiB get an MBR partition table, which old devices can read. Bigger ones get GPT.

## Tests

```sh
cargo test                       # everything, about a minute
cargo test --test vm -- wipe     # one part
```

The tests never touch your disks, and talk to udisks as a normal user: anything that would bring up a password prompt fails them. They boot your own system read-only in throwaway QEMU virtual machines with emulated USB sticks, then really format, partition, copy, wipe, test and eject those. One part clicks through the real window on a hidden display. Two of the emulated drives lie about their size, in the two ways real fakes do. Needs `qemu`, `virtiofsd`, KVM and about 12 GB of free RAM, and expects the paths Arch uses.

**Status:** new. Tested this way on CachyOS, but hardly on real drives yet, so try it first on a stick you do not need.

## Not included

- **Writing ISO images.** [Impression](https://apps.gnome.org/Impression/) and [Fedora Media Writer](https://github.com/FedoraQt/MediaWriter) do that well.
- Changing partitions without erasing the drive. Use GNOME Disks or GParted.

## License

[MIT](LICENSE)
