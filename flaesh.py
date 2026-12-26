#!/usr/bin/python3
"""Flæsh, a USB toolkit: copy a USB drive's files to this PC, test, wipe, partition and format it.

udisks2 does the privileged work, so the app itself needs no password.
"""
import contextlib
import os
import random
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from types import SimpleNamespace

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

UD = "org.freedesktop.UDisks2"
BLOCK, PART, TABLE, FS, DRIVE, JOB, LUKS = (
    f"{UD}.{i}" for i in ("Block", "Partition", "PartitionTable", "Filesystem", "Drive", "Job", "Encrypted"))
NAME, APP_ID = "Flæsh", "io.github.kryspe.Flaesh"
FORMATS = {
    "exfat": ("exFAT", "Windows, Mac and Linux"),
    "vfat": ("FAT32", "old TVs and car radios, files up to 4 GB"),
    "ntfs": ("NTFS", "mainly Windows"),
    "ext4": ("ext4", "Linux only"),
}
# shortcut: one label rule for every format, the strictest (FAT); split it when someone needs longer names
LABEL = re.compile(r"[A-Za-z0-9 _-]{0,11}")
MIB = 1 << 20
GB, SMALLEST, MOST = 10**9, 10**8, 4  # an MBR partition table holds 4 partitions
TEST_FILE = 256  # MiB. FAT32 cannot hold files over 4 GiB, and early checks run once per file
bus = Gio.bus_get_sync(Gio.BusType.SYSTEM)


# --- drives -----------------------------------------------------------------

def call(path, iface, method, signature="()", *args):
    reply = bus.call_sync(UD, path, iface, method, GLib.Variant(signature, args), None,
                          Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION, GLib.MAXINT32, None)
    return reply.unpack()


def objects():
    return call("/org/freedesktop/UDisks2", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects")[0]


def text(raw):
    return bytes(raw).rstrip(b"\0").decode(errors="surrogateescape")


def load(path, objs):
    """One whole disk and everything on it: partitions plus unlocked encrypted volumes."""
    block = objs[path][BLOCK]
    drive = objs[block["Drive"]][DRIVE]
    parts = [p for p in objs if objs[p].get(PART, {}).get("Table") == path]
    inner = {p: b[BLOCK]["CryptoBackingDevice"] for p, b in objs.items()
             if b.get(BLOCK, {}).get("CryptoBackingDevice", "/") in [path, *parts]}

    volumes, lost = [], []
    for p in [*(parts or [path]), *inner]:
        b = objs[p][BLOCK]
        if p in inner.values() or objs[p].get(PART, {}).get("IsContainer"):
            continue  # its content is listed as a volume of its own
        dev = os.path.basename(text(b["Device"]))
        kind = FORMATS.get(b["IdType"], (b["IdType"] or "unknown",))[0]
        info = f"{dev}: {kind}{f' “{b["IdLabel"]}”' if b['IdLabel'] else ''}, {GLib.format_size(b['Size'])}"
        if b["IdUsage"] == "filesystem" and FS in objs[p]:
            volumes.append(SimpleNamespace(path=p, dev=dev, label=b["IdLabel"], info=info,
                                           mounts=[text(m) for m in objs[p][FS]["MountPoints"]]))
        elif parts or b["IdUsage"]:
            lost.append(info)
    # A whole-disk file system can be mounted even when the disk also has partitions (ISO sticks).
    whole = [text(m) for m in objs[path].get(FS, {}).get("MountPoints", [])] if parts else []
    return SimpleNamespace(
        path=path, dev=text(block["Device"]), size=block["Size"], volumes=volumes, lost=lost,
        unlocked=[*inner.values()],
        name=f"{drive['Vendor']} {drive['Model']}".strip() or "Drive",
        mounts=[(path, m) for m in whole] + [(v.path, m) for v in volumes for m in v.mounts],
        off="Eject" if drive["Ejectable"] else "PowerOff",  # powering off a card reader would take the reader away too
        # changes whenever the stick or card is swapped, even if it gets the same /dev name
        id=(block["Drive"], drive["Id"], drive["TimeDetected"], drive["TimeMediaDetected"], block["Size"]))


def drives():
    """Removable drives only. Internal disks and anything the system runs from never get in."""
    objs = objects()
    found = []
    for path, ifaces in sorted(objs.items()):
        b = ifaces.get(BLOCK)
        if (not b or PART in ifaces or b["Drive"] == "/" or b["HintSystem"] or not b["Size"]
                or text(b["Device"]).startswith("/dev/sr")):
            continue
        d = load(path, objs)
        if all(m.startswith(("/run/media/", "/media/", "/mnt/")) for _, m in d.mounts):
            found.append(d)
    return found


# --- work (runs in a thread) ------------------------------------------------

def stay_awake():
    """Keeps the PC from falling asleep until the returned file is closed: a wipe can take hours."""
    try:
        _, fds = bus.call_with_unix_fd_list_sync(
            "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager", "Inhibit",
            GLib.Variant("(ssss)", ("sleep:idle", NAME, "Working on a drive", "block")), None,
            Gio.DBusCallFlags.NONE, -1, None, None)
        return os.fdopen(fds.get(0))
    except GLib.Error:
        return contextlib.nullcontext()  # no logind here, the work itself does not need it


def duration(seconds):
    minutes = round(seconds / 60)
    return ("under a minute" if minutes < 1 else f"about {minutes} min" if minutes < 60 else
            f"about {minutes // 60} h {minutes % 60} min")


def test_data(seed):
    return random.Random(seed).randbytes(MIB)


class Job:
    def __init__(self, report):
        self.report, self.stopped, self.rsync = report, False, None
        self.dest, self.copied, self.erased, self.reported = None, False, False, 0

    def stop(self):
        self.stopped = True
        if self.rsync:
            self.rsync.terminate()

    def state(self):
        return "The drive is erased, format it before you use it." if self.erased else "Nothing was erased."

    def check(self):
        if self.stopped:
            raise RuntimeError(f"Stopped. {self.state()}")

    def progress(self, what, part, started):
        if part and time.monotonic() - self.reported > 0.5:
            self.reported = time.monotonic()
            left = (time.time() - started) * (1 - part) / part
            self.report(f"{what} {part:.0%}, {duration(left)} left", part)

    def copy(self, d, base):
        """Copy every volume into a new folder. Raises unless every file made it: a format may follow."""
        if not d.volumes:
            raise RuntimeError("There are no readable files on this drive.")
        if os.stat(base).st_dev in {os.stat(m).st_dev for _, m in d.mounts}:
            raise RuntimeError("That folder is on the USB drive itself. Pick one on this PC.")
        name = re.sub(r"[/\0]", "_", d.volumes[0].label or d.name)
        dest = os.path.join(base, f"{name} {time.strftime('%Y-%m-%d %H-%M-%S')}")
        os.mkdir(dest)
        self.dest = dest
        for v in d.volumes:
            self.check()
            src = v.mounts[0] if v.mounts else call(
                v.path, FS, "Mount", "(a{sv})", {"options": GLib.Variant("s", "ro")})[0]
            try:
                usage, free = shutil.disk_usage(src), shutil.disk_usage(base).free
                if usage.used > free:
                    raise RuntimeError(f"Not enough space: {v.dev} holds {GLib.format_size(usage.used)}, "
                                       f"this PC has {GLib.format_size(free)} free.")
                self.rsync_volume(v, src, dest if len(d.volumes) == 1 else os.path.join(dest, v.dev))
            finally:
                if not v.mounts:
                    call(v.path, FS, "Unmount", "(a{sv})", {})
        self.report("Finishing the copy…", None)
        os.sync()
        self.copied = True
        return dest

    def rsync_volume(self, v, src, target):
        # lost+found is root-only and would fail every ext4 copy
        self.rsync = subprocess.Popen(
            ["rsync", "-rlt", "--no-inc-recursive", "--info=progress2", "--outbuf=N", "--exclude=/lost+found",
             f"{src}/", f"{target}/"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
        self.check()
        errors = []
        with self.rsync.stdout as out:
            for line in out:
                if m := re.search(r"\s(\d+)%\s", line):
                    self.report(f"Copying {v.dev}… {m[1]} %", int(m[1]) / 100)
                elif line.strip():
                    errors.append(line.strip())
        if self.rsync.wait():
            self.check()
            raise RuntimeError("Some files could not be copied, so nothing was erased.\n" + "\n".join(errors[:3]))

    def release(self, d):
        """Unmount and lock everything on the drive, after checking that it is still the same drive."""
        now = next((x for x in drives() if x.id == d.id), None)
        if not now:
            raise RuntimeError(f"The drive was unplugged or swapped. {self.state()} Pick it again.")
        for path, _ in now.mounts:
            call(path, FS, "Unmount", "(a{sv})", {})
        for path in now.unlocked:
            call(path, LUKS, "Lock", "(a{sv})", {})
        return now

    def eject(self, d):
        self.release(d)
        with contextlib.suppress(GLib.Error):  # many sticks cannot do it, unmounted is already safe
            call(d.id[0], DRIVE, d.off, "(a{sv})", {})

    def format(self, d, parts, wipe=False):
        """parts: (file system, name, bytes) of every partition in order. The last one takes what is left."""
        self.check()
        self.report("Formatting… do not unplug the drive", None)
        self.release(d)
        # MBR is what TVs, radios and old Windows read, but it ends at 2 TiB
        table = "dos" if d.size < 2 << 40 else "gpt"
        # never pass "tear-down" here: udisks then asks for the password, as it might have to edit /etc/fstab
        if wipe:
            self.wipe(d, table, {"erase": GLib.Variant("s", "zero")})
        else:
            call(d.path, BLOCK, "Format", "(sa{sv})", table, {})
        self.erased = True
        yes, start = GLib.Variant("b", True), MIB
        for number, (fs, label, size) in enumerate(parts, 1):
            try:
                path = call(d.path, TABLE, "CreatePartitionAndFormat", "(ttssa{sv}sa{sv})", start,
                            0 if number == len(parts) else size // MIB * MIB, "", "", {}, fs,
                            {"label": GLib.Variant("s", label), "update-partition-type": yes, "take-ownership": yes})[0]
            except GLib.Error as e:
                raise RuntimeError(f"The drive is erased, but creating partition {number} of {len(parts)} failed. "
                                   f"Try again.\n{why(e)}")
            made = objects()[path][PART]
            start = -(-(made["Offset"] + made["Size"]) // MIB) * MIB

    def wipe(self, d, table, options):
        """Overwrite the whole drive with zeros, then write an empty partition table."""
        with ThreadPoolExecutor(1) as pool:
            erase = pool.submit(call, d.path, BLOCK, "Format", "(sa{sv})", table, options)
            while wait([erase], timeout=1).not_done:
                for path, ifaces in objects().items():
                    job = ifaces.get(JOB)
                    if not job or job["Operation"] != "format-erase" or d.path not in job["Objects"]:
                        continue
                    if self.stopped:
                        with contextlib.suppress(GLib.Error):  # it may have just ended by itself
                            call(path, JOB, "Cancel", "(a{sv})", {})
                    else:
                        self.progress("Wiping…", job["Progress"], job["StartTime"] / 1e6)
        try:
            erase.result()
        except GLib.Error as e:
            raise RuntimeError(f"{'Stopped. ' if self.stopped else ''}The wipe did not finish, so old files may "
                               f"still be recoverable. Format the drive before you use it again.\n{why(e)}")
        self.report("Formatting… do not unplug the drive", None)

    def test(self, d):
        """Fill the freshly formatted drive with known data and read it back. Returns how many bytes were tested.

        A fake drive claims more than it has: what goes past its real size is dropped or lands on older data.
        Earlier data is spot-checked after every file, so a fake "2 TB" stick is caught soon after its real size.
        """
        volume = self.release(d).volumes[0].path
        seed, written, problem = time.time_ns(), 0, None

        def mount():
            return os.path.join(call(volume, FS, "Mount", "(a{sv})", {})[0], "capacity-test")

        def good(n):
            self.check()
            with open(os.path.join(folder, str(n // TEST_FILE)), "rb") as f:
                f.seek(n % TEST_FILE * MIB)
                return f.read(MIB) == test_data(seed + n)

        folder = mount()
        try:
            os.mkdir(folder)
            # the last 2 % stay free for the file system's own tables
            total, started = shutil.disk_usage(folder).free * 98 // 100 // MIB, time.time()
            while written < total and not problem:
                new = range(written, min(written + TEST_FILE, total))
                with open(os.path.join(folder, str(written // TEST_FILE)), "wb") as f:
                    for n in new:
                        self.check()
                        f.write(test_data(seed + n))
                        self.progress("Testing 1 of 2, writing…", n / total, started)
                    f.flush()
                    os.fsync(f.fileno())
                    os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)  # read it from the drive, not from RAM
                written = new.stop
                sample = [*range(min(4, written)), *random.sample(range(written), min(8, written)),
                          *random.sample(new, min(4, len(new)))]
                if not all(good(n) for n in sample):
                    problem = f"lost data after about {GLib.format_size(written * MIB)}"
            if not problem:
                call(volume, FS, "Unmount", "(a{sv})", {})  # nothing may come from RAM in the final read
                folder, started = mount(), time.time()
                for n in range(total):
                    if not good(n):
                        problem = "part of the data came back wrong"
                        break
                    self.progress("Testing 2 of 2, reading back…", n / total, started)
        except (OSError, GLib.Error) as e:
            if not any(x.id == d.id for x in drives()):
                raise RuntimeError("The drive disconnected during the test. If you did not unplug it, it is faulty.")
            problem = f"failed after about {GLib.format_size(written * MIB)} ({why(e)})"
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            with contextlib.suppress(GLib.Error):
                call(volume, FS, "Unmount", "(a{sv})", {})
        if problem:
            raise RuntimeError(f"This drive is fake or broken. It claims {GLib.format_size(d.size)}, but {problem}. "
                               "Do not keep anything on it.")
        return total * MIB


def why(e):
    if isinstance(e, GLib.Error):
        Gio.DBusError.strip_remote_error(e)
        return e.message
    return str(e)


# --- window -----------------------------------------------------------------

class PartitionRow(Adw.PreferencesRow):
    """One partition to create. The last one has no size field, it takes what is left of the drive."""

    def __init__(self, formats, changed, remove):
        super().__init__(title="Partition", activatable=False)
        self.formats = formats
        self.entry = Gtk.Entry(placeholder_text="Name (optional)", max_length=11, width_chars=10, hexpand=True)
        self.fs = Gtk.DropDown.new_from_strings([FORMATS[f][0] for f in formats])
        self.gb = Gtk.SpinButton.new_with_range(SMALLEST / GB, 99999, 1)
        self.gb.set_digits(1)
        self.unit = Gtk.Label(label="GB")
        self.remove = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Remove this partition",
                                 css_classes=["flat"])
        for widget, label in ((self.entry, "Partition name"), (self.fs, "Format as"), (self.gb, "Size in GB")):
            widget.update_property([Gtk.AccessibleProperty.LABEL], [label])
        self.hint = Gtk.Label(xalign=0, wrap=True, css_classes=["caption", "dim-label"])
        line = Gtk.Box(spacing=8)
        for w in (self.entry, self.fs, self.gb, self.unit, self.remove):
            line.append(w)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin_top=10, margin_bottom=10,
                      margin_start=12, margin_end=12)
        box.append(line)
        box.append(self.hint)
        self.set_child(box)
        self.entry.connect("changed", changed)
        self.fs.connect("notify::selected", changed)
        self.gb.connect("value-changed", changed)
        self.remove.connect("clicked", lambda _: remove(self))

    def values(self):
        return self.formats[self.fs.get_selected()], self.entry.get_text().strip(), round(self.gb.get_value() * GB)

    def show_state(self, last, alone, left):
        """Returns whether this partition can be created."""
        for w in (self.gb, self.unit):
            w.set_visible(not last)
        self.remove.set_visible(not alone)
        good_name = bool(LABEL.fullmatch(self.entry.get_text()))
        fits = not last or left is None or left >= SMALLEST
        size = f", {GLib.format_size(left)}" if last and left is not None and fits else ""
        self.hint.set_text("For the name use plain letters, digits, spaces, - and _" if not good_name else
                           "The partitions do not fit on this drive" if not fits else
                           f"For {FORMATS[self.values()[0]][1]}{size}")
        self.hint.set_css_classes(["caption", "dim-label" if good_name and fits else "error"])
        return good_name and fits


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        # niri floats windows that cannot be resized
        super().__init__(application=app, title=NAME, resizable=False, default_width=520)
        self.selected = self.job = self.pending = None
        self.rows = []
        # never shown, it makes even a single drive a radio button, which cannot be unticked
        self.group = Gtk.CheckButton()
        self.formats = [f for f in FORMATS if call(
            "/org/freedesktop/UDisks2/Manager", f"{UD}.Manager", "CanFormat", "(s)", f)[0][0]]
        self.folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD) or GLib.get_home_dir()

        self.list = Adw.PreferencesGroup(title="Drive")

        self.copy_row = Adw.ExpanderRow(title="Copy files to this PC", show_enable_switch=True, enable_expansion=False)
        self.folder_row = Adw.ActionRow(title="Save to", subtitle=GLib.markup_escape_text(self.folder),
                                        activatable=True)
        self.folder_row.add_suffix(Gtk.Image(icon_name="folder-open-symbolic"))
        self.folder_row.connect("activated", self.pick_folder)
        self.copy_row.add_row(self.folder_row)

        self.format_row = Adw.ExpanderRow(title="Format", subtitle="Erases everything on the drive",
                                          show_enable_switch=True, enable_expansion=True, expanded=True)
        self.wipe_row = Adw.SwitchRow(title="Wipe completely",
                                      subtitle="Overwrites the whole drive with zeros, can take hours")
        self.format_row.add_row(self.wipe_row)
        self.test_row = Adw.SwitchRow(title="Test for fake capacity",
                                      subtitle="Fills the drive and reads it back, can take hours")
        self.format_row.add_row(self.test_row)
        self.parts = []
        self.add_button = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add a partition",
                                     css_classes=["flat"])
        self.add_button.connect("clicked", self.add_partition)
        self.layout = Adw.PreferencesGroup(title="Partitions", header_suffix=self.add_button)
        actions = Adw.PreferencesGroup(title="What to do")
        actions.add(self.copy_row)
        actions.add(self.format_row)

        self.bar = Gtk.ProgressBar(visible=False)
        self.status = Gtk.Label(wrap=True, max_width_chars=50, visible=False,
                                accessible_role=Gtk.AccessibleRole.STATUS)
        self.button = Gtk.Button(halign=Gtk.Align.CENTER, css_classes=["pill"])
        self.button.connect("clicked", self.clicked)

        self.form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        self.form.append(self.list)
        self.form.append(actions)
        self.form.append(self.layout)
        # small screens scroll, everyone else sees it all
        scroller = Gtk.ScrolledWindow(child=self.form, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                      propagate_natural_height=True, max_content_height=640)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=12, margin_bottom=24,
                      margin_start=24, margin_end=24, width_request=470)
        for w in (scroller, self.bar, self.status, self.button):
            box.append(w)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)

        self.copy_row.connect("notify::enable-expansion", self.update)
        self.format_row.connect("notify::enable-expansion", self.update)
        self.wipe_row.connect("notify::active", self.update)
        self.test_row.connect("notify::active", self.update)
        self.connect("close-request", self.closing)
        bus.signal_subscribe(UD, None, None, None, None, Gio.DBusSignalFlags.NONE, self.changed)
        self.refresh()
        self.add_partition()

    # one plug-in fires dozens of signals, so wait for them to settle
    def changed(self, *_):
        if not self.pending:
            self.pending = GLib.timeout_add(400, self.refresh)

    def refresh(self):
        self.pending = None
        if self.job:
            return
        found = drives()
        keep = self.selected and self.selected.id
        self.selected = next((d for d in found if d.id == keep), found[0] if len(found) == 1 else None)
        for row in self.rows:
            self.list.remove(row)
        self.rows = []
        for d in found:
            row = Adw.ActionRow(title=f"{d.name}, {GLib.format_size(d.size)}", use_markup=False,
                                subtitle="\n".join([v.info for v in d.volumes] + d.lost) or f"{d.dev}: empty")
            check = Gtk.CheckButton(active=d is self.selected, group=self.group, valign=Gtk.Align.CENTER)
            check.connect("toggled", self.choose, d)
            row.add_prefix(check)
            row.set_activatable_widget(check)
            eject = Gtk.Button(icon_name="media-eject-symbolic", tooltip_text="Unplug safely",
                               valign=Gtk.Align.CENTER, css_classes=["flat"])
            eject.update_property([Gtk.AccessibleProperty.LABEL], [f"Unplug {d.name} safely"])
            eject.connect("clicked", self.eject, d)
            row.add_suffix(eject)
            self.rows.append(row)
        if not found:
            self.rows.append(Adw.ActionRow(title="Plug in a USB drive or SD card", subtitle="It will show up here by itself"))
        for row in self.rows:
            self.list.add(row)
        self.update()

    def left(self):
        """What remains for the last partition, None without a drive."""
        return self.selected and self.selected.size - sum(row.values()[2] for row in self.parts[:-1])

    def add_partition(self, *_):
        if self.parts and self.selected:
            self.parts[-1].gb.set_value(max(self.left() / 2, SMALLEST) / GB)
        self.parts.append(PartitionRow(self.formats, self.update, self.remove_partition))
        self.layout.add(self.parts[-1])
        self.update()

    def remove_partition(self, row):
        self.parts.remove(row)
        self.layout.remove(row)
        self.update()

    def choose(self, check, d):
        if check.get_active():
            self.selected = d
            self.update()

    def update(self, *_):
        copy, fmt = self.copy_row.get_enable_expansion(), self.format_row.get_enable_expansion()
        several, left = len(self.parts) > 1, self.left()
        # a list, not a generator: every row has to refresh itself
        layout_ok = all([row.show_state(row is self.parts[-1], not several, left) for row in self.parts])
        self.layout.set_visible(fmt)
        self.layout.set_description("TVs, radios and Windows before 2017 only see the first one" if several else None)
        self.add_button.set_sensitive(bool(self.selected) and len(self.parts) < MOST)
        self.form.set_sensitive(not self.job)
        steps = ["copy"] * copy + fmt * (["test"] * self.test_row.get_active() +
                                         ["wipe"] * self.wipe_row.get_active() + ["format"])
        self.button.set_label("Stop" if self.job else " and ".join(
            filter(None, [", ".join(steps[:-1]), *steps[-1:]])).capitalize() or "Format")
        self.button.set_css_classes(["pill"] if self.job else
                                    ["pill", "destructive-action" if fmt else "suggested-action"])
        self.button.set_sensitive(bool(self.job or self.selected and (copy or fmt) and (layout_ok or not fmt)))

    def pick_folder(self, _row):
        def done(dialog, result):
            try:
                self.folder = dialog.select_folder_finish(result).get_path() or self.folder
            except GLib.Error:
                return  # cancelled
            self.folder_row.set_subtitle(GLib.markup_escape_text(self.folder))
        Gtk.FileDialog(title="Save files to", initial_folder=Gio.File.new_for_path(self.folder)
                       ).select_folder(self, None, done)

    def clicked(self, _button):
        if self.job:
            self.button.set_sensitive(False)
            self.job.stop()
            return
        d, copy = self.selected, self.folder if self.copy_row.get_enable_expansion() else None
        if not self.format_row.get_enable_expansion():
            return self.start(lambda job: self.run(job, d, copy))
        parts = [row.values() for row in self.parts]
        wipe, test = self.wipe_row.get_active(), self.test_row.get_active()
        text = ["\n".join([v.info for v in d.volumes] + d.lost) or "The drive looks empty."]
        if copy:
            text.append(f"The files are first copied to {copy}. If any file fails to copy, nothing is erased.")
            if d.lost:
                text.append("These cannot be copied and will be lost:\n" + "\n".join(d.lost))
        if test:
            text.append("The drive is first filled with test files and read back.")
        if wipe:
            text.append("The whole drive is overwritten, so normal recovery tools will find nothing.")
        if wipe or test:
            text.append("This can take hours, keep the drive plugged in.")
        sizes = [*(p[2] for p in parts[:-1]), self.left()]
        text.append("New layout:\n" + "\n".join(
            f"{FORMATS[fs][0]}{f' “{label}”' if label else ''}, {GLib.format_size(size)}"
            for (fs, label, _), size in zip(parts, sizes)))
        dialog = Adw.AlertDialog(heading=f"{'Wipe' if wipe else 'Erase'} {d.name}, {GLib.format_size(d.size)}?",
                                 body="\n\n".join(text), default_response="cancel", close_response="cancel")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("erase", (("copy and " if copy else "") + ("wipe" if wipe else "erase")).capitalize())
        dialog.set_response_appearance("erase", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response::erase",
                       lambda *_: self.start(lambda job: self.run(job, d, copy, parts, wipe, test)))
        dialog.present(self)

    def eject(self, _button, d):
        def task(job):
            GLib.idle_add(self.button.set_sensitive, False)
            job.eject(d)
            return GLib.markup_escape_text(f"You can unplug {d.name}.")
        self.start(task)

    def run(self, job, d, copy, parts=(), wipe=False, test=False):
        """Everything one press of the button does. Runs in the thread, returns the final message as markup."""
        done = []
        if copy:
            dest = job.copy(d, copy)
            done.append(f'Files copied to <a href="{GLib.markup_escape_text(GLib.filename_to_uri(dest))}">'
                        f"{GLib.markup_escape_text(dest)}</a>.")
        if parts and test:
            # exFAT leaves the most room for test files, whatever the final layout is
            job.format(d, [("exfat" if "exfat" in self.formats else self.formats[0], "", 0)])
            done.append(f"Test passed: {GLib.format_size(job.test(d))} written and read back.")
        if parts:
            if not wipe:  # a wipe can be stopped, a format takes seconds
                GLib.idle_add(self.button.set_sensitive, False)
            job.format(d, parts, wipe)
            names = ", ".join(FORMATS[fs][0] for fs, _, _ in parts)
            done.append(("Wiped and formatted" if wipe else "Formatted") +
                        (f" as {names}." if len(parts) == 1 else f" into {len(parts)} partitions: {names}."))
        done.append("You can unplug the drive." if parts or not d.mounts else
                    "Press the eject button before you unplug the drive.")
        return "\n".join(done)

    def start(self, task):
        self.job = job = Job(lambda *a: GLib.idle_add(self.progress, *a))
        self.progress("Starting…", None)
        self.update()

        def work():
            try:
                with stay_awake():
                    message = task(job)
                GLib.idle_add(self.finish, message, False)
            except Exception as e:
                where = ("" if not job.dest else f"\nYour files are safe in {job.dest}" if job.copied else
                         f"\nThe unfinished copy is in {job.dest}")
                GLib.idle_add(self.finish, why(e) + where, True)
        threading.Thread(target=work).start()

    def progress(self, message, fraction):
        self.say(message)
        self.bar.set_visible(True)
        self.bar.set_fraction(fraction or 0)

    def say(self, message, css=(), markup=False):
        self.status.set_css_classes(list(css))
        (self.status.set_markup if markup else self.status.set_text)(message)
        self.status.set_visible(True)

    def finish(self, message, failed):
        self.job = None
        self.bar.set_visible(False)
        self.refresh()
        self.say(message, ["error" if failed else "success"], markup=not failed)
        if not self.is_active():
            note = Gio.Notification.new(f"{NAME}: something went wrong" if failed else f"{NAME}: done")
            note.set_body(self.status.get_text())
            self.get_application().send_notification("finished", note)

    def closing(self, _window):
        if self.job:
            self.say("Still working. Press Stop first, or wait for the format to finish.")
        return bool(self.job)


if __name__ == "__main__":
    app = Adw.Application(application_id=APP_ID)
    app.connect("activate", lambda a: (a.get_active_window() or Window(a)).present())
    app.run()
