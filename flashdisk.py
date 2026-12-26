#!/usr/bin/python3
"""Flash drive app: copy a drive's files to this PC, wipe, format and test it. udisks2 does the privileged work."""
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
BLOCK, PART, TABLE, FS, DRIVE, JOB = (
    f"{UD}.{i}" for i in ("Block", "Partition", "PartitionTable", "Filesystem", "Drive", "Job"))
FORMATS = {
    "exfat": ("exFAT", "Windows, Mac and Linux"),
    "vfat": ("FAT32", "Old TVs and car radios, files up to 4 GB"),
    "ntfs": ("NTFS", "Mainly Windows"),
    "ext4": ("ext4", "Linux only"),
}
# shortcut: one label rule for every format, the strictest (FAT); split it when someone needs longer names
LABEL = re.compile(r"[A-Za-z0-9 _-]{0,11}")
MIB = 1 << 20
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
            GLib.Variant("(ssss)", ("sleep:idle", "Flash drives", "Working on a drive", "block")), None,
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
        self.dest, self.copied, self.reported = None, False, 0

    def stop(self):
        self.stopped = True
        if self.rsync:
            self.rsync.terminate()

    def check(self, message="Nothing was erased."):
        if self.stopped:
            raise RuntimeError(f"Stopped. {message}")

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
            raise RuntimeError("That folder is on the flash drive itself. Pick one on this PC.")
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

    def unmount(self, d, otherwise):
        now = next((x for x in drives() if x.id == d.id), None)
        if not now:
            raise RuntimeError(f"The drive was unplugged or swapped. {otherwise}")
        for path, _ in now.mounts:
            call(path, FS, "Unmount", "(a{sv})", {})
        return now

    def eject(self, d):
        self.unmount(d, "Pick it again.")
        with contextlib.suppress(GLib.Error):  # many sticks cannot do it, unmounted is already safe
            call(d.id[0], DRIVE, d.off, "(a{sv})", {})

    def format(self, d, fs, label, wipe=False):
        self.check()
        self.report("Formatting… do not unplug the drive", None)
        self.unmount(d, "Nothing was erased, pick it again.")
        yes = GLib.Variant("b", True)
        # MBR is what TVs, radios and old Windows read, but it ends at 2 TiB
        table, options = "dos" if d.size < 2 << 40 else "gpt", {"tear-down": yes}
        if wipe:
            self.wipe(d, table, {**options, "erase": GLib.Variant("s", "zero")})
        else:
            call(d.path, BLOCK, "Format", "(sa{sv})", table, options)
        try:
            call(d.path, TABLE, "CreatePartitionAndFormat", "(ttssa{sv}sa{sv})", 1 << 20, 0, "", "", {}, fs,
                 {"label": GLib.Variant("s", label), "update-partition-type": yes, "take-ownership": yes})
        except GLib.Error as e:
            raise RuntimeError(f"The drive is erased, but creating the new file system failed. Try again.\n{why(e)}")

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
        volume = self.unmount(d, "The test did not run.").volumes[0].path
        seed, written, problem = time.time_ns(), 0, None

        def mount():
            return os.path.join(call(volume, FS, "Mount", "(a{sv})", {})[0], "capacity-test")

        def good(n):
            self.check("The drive is formatted, but the test did not finish.")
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
                        self.check("The drive is formatted, but the test did not finish.")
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

class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        # niri floats windows that cannot be resized
        super().__init__(application=app, title="Flash drives", resizable=False, default_width=520)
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
        self.fs_row = Adw.ComboRow(title="Format as", model=Gtk.StringList.new([FORMATS[f][0] for f in self.formats]))
        self.name_row = Adw.EntryRow(title="Drive name (optional)", max_length=11)
        self.format_row.add_row(self.fs_row)
        self.format_row.add_row(self.name_row)
        self.wipe_row = Adw.SwitchRow(title="Wipe completely",
                                      subtitle="Overwrites the whole drive with zeros, can take hours")
        self.format_row.add_row(self.wipe_row)
        self.test_row = Adw.SwitchRow(title="Test for fake capacity",
                                      subtitle="Fills the drive and reads it back, can take hours")
        self.format_row.add_row(self.test_row)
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
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, margin_top=12, margin_bottom=24,
                      margin_start=24, margin_end=24, width_request=470)
        for w in (self.form, self.bar, self.status, self.button):
            box.append(w)
        view = Adw.ToolbarView(content=box)
        view.add_top_bar(Adw.HeaderBar())
        self.set_content(view)

        self.copy_row.connect("notify::enable-expansion", self.update)
        self.format_row.connect("notify::enable-expansion", self.update)
        self.fs_row.connect("notify::selected", self.update)
        self.name_row.connect("changed", self.update)
        self.wipe_row.connect("notify::active", self.update)
        self.test_row.connect("notify::active", self.update)
        self.connect("close-request", self.closing)
        bus.signal_subscribe(UD, None, None, None, None, Gio.DBusSignalFlags.NONE, self.changed)
        self.refresh()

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
            self.rows.append(Adw.ActionRow(title="Plug in a flash drive", subtitle="It will show up here by itself"))
        for row in self.rows:
            self.list.add(row)
        self.update()

    def choose(self, check, d):
        if check.get_active():
            self.selected = d
            self.update()

    def update(self, *_):
        copy, fmt = self.copy_row.get_enable_expansion(), self.format_row.get_enable_expansion()
        self.fs_row.set_subtitle(FORMATS[self.formats[self.fs_row.get_selected()]][1])
        name_ok = bool(LABEL.fullmatch(self.name_row.get_text()))
        self.name_row.set_title("Drive name (optional)" if name_ok else "Use plain letters, digits, spaces, - and _")
        (self.name_row.remove_css_class if name_ok else self.name_row.add_css_class)("error")
        self.form.set_sensitive(not self.job)
        steps = ["copy"] * copy + fmt * (["wipe"] * self.wipe_row.get_active() + ["format"] +
                                         ["test"] * self.test_row.get_active())
        self.button.set_label("Stop" if self.job else " and ".join(
            filter(None, [", ".join(steps[:-1]), *steps[-1:]])).capitalize() or "Format")
        self.button.set_css_classes(["pill"] if self.job else
                                    ["pill", "destructive-action" if fmt else "suggested-action"])
        self.button.set_sensitive(bool(self.job or self.selected and (copy or fmt) and (name_ok or not fmt)))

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
        fs, label = self.formats[self.fs_row.get_selected()], self.name_row.get_text().strip()
        wipe, test = self.wipe_row.get_active(), self.test_row.get_active()
        text = ["\n".join([v.info for v in d.volumes] + d.lost) or "The drive looks empty."]
        if copy:
            text.append(f"The files are first copied to {copy}. If any file fails to copy, nothing is erased.")
            if d.lost:
                text.append("These cannot be copied and will be lost:\n" + "\n".join(d.lost))
        if wipe:
            text.append("The whole drive is overwritten, so normal recovery tools will find nothing.")
        if test:
            text.append("After formatting, the drive is filled with test files, read back and emptied again.")
        if wipe or test:
            text.append("This can take hours, keep the drive plugged in.")
        text.append(f"New format: {FORMATS[fs][0]}")
        dialog = Adw.AlertDialog(heading=f"{'Wipe' if wipe else 'Erase'} {d.name}, {GLib.format_size(d.size)}?",
                                 body="\n\n".join(text), default_response="cancel", close_response="cancel")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("erase", (("copy and " if copy else "") + ("wipe" if wipe else "erase")).capitalize())
        dialog.set_response_appearance("erase", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.connect("response::erase",
                       lambda *_: self.start(lambda job: self.run(job, d, copy, fs, label, wipe, test)))
        dialog.present(self)

    def eject(self, _button, d):
        def task(job):
            GLib.idle_add(self.button.set_sensitive, False)
            job.eject(d)
            return GLib.markup_escape_text(f"You can unplug {d.name}.")
        self.start(task)

    def run(self, job, d, copy, fs=None, label="", wipe=False, test=False):
        """Everything one press of the button does. Runs in the thread, returns the final message as markup."""
        done = []
        if copy:
            dest = job.copy(d, copy)
            done.append(f'Files copied to <a href="{GLib.markup_escape_text(GLib.filename_to_uri(dest))}">'
                        f"{GLib.markup_escape_text(dest)}</a>.")
        if fs:
            if not wipe:  # a wipe can be stopped, a format takes seconds
                GLib.idle_add(self.button.set_sensitive, False)
            job.format(d, fs, label, wipe)
            done.append(f"{'Wiped and formatted' if wipe else 'Formatted'} as {FORMATS[fs][0]}.")
            if test:
                GLib.idle_add(self.button.set_sensitive, True)
                done.append(f"Test passed: {GLib.format_size(job.test(d))} written and read back.")
        done.append("You can unplug the drive." if fs or not d.mounts else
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
            note = Gio.Notification.new("Flash drive: something went wrong" if failed else "Flash drive: done")
            note.set_body(self.status.get_text())
            self.get_application().send_notification("finished", note)

    def closing(self, _window):
        if self.job:
            self.say("Still working. Press Stop first, or wait for the format to finish.")
        return bool(self.job)


if __name__ == "__main__":
    app = Adw.Application(application_id="local.flashdisk")
    app.connect("activate", lambda a: (a.get_active_window() or Window(a)).present())
    app.run()
