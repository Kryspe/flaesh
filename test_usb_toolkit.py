#!/usr/bin/python3 -B
"""Run it: boots this system read-only in a throwaway QEMU VM with fake USB sticks and formats those."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from xml.etree import ElementTree

PARTS = ["refusals", "wipe", "fake", "partitions", "vfat", "exfat", "ext4", "encrypted", "big"]
PARTS += ["ntfs"] * bool(shutil.which("mkfs.ntfs"))
MAX_IMAGES = 3 << 30  # real bytes per VM. Without discard=unmap, TRIM on the 3 TB image fills the host disk
HERE = os.path.dirname(os.path.abspath(__file__))


def sh(cmd, **kw):
    return subprocess.run(cmd, shell=True, check=True, text=True, capture_output=True, **kw).stdout.strip()


def vm(part, tmp):
    """Boot one VM for one part. Returns its console output, also when it hangs."""
    images = {"stick": "600M", "big": "3T", "internal": "1G"}
    for name, size in images.items():
        sh(f"truncate -s {size} {tmp}/{name}")
    fsd = subprocess.Popen(["/usr/lib/virtiofsd", f"--socket-path={tmp}/fs.sock", "--shared-dir=/", "--readonly",
                            "--sandbox=none"], stderr=subprocess.DEVNULL)
    try:
        while not os.path.exists(f"{tmp}/fs.sock"):
            time.sleep(0.1)
        with open(f"{tmp}/console", "w") as console:
            qemu = subprocess.Popen(
                ["qemu-system-x86_64", "-enable-kvm", "-cpu", "host", "-smp", "2", "-m", "1200M", "-nographic",
                 "-no-reboot", "-nic", "none", "-object", "memory-backend-memfd,id=m,size=1200M,share=on",
                 "-numa", "node,memdev=m", "-chardev", f"socket,id=c,path={tmp}/fs.sock",
                 "-device", "vhost-user-fs-pci,chardev=c,tag=host", "-device", "qemu-xhci",
                 # slowed down, so that a wipe takes long enough to watch and stop
                 "-drive", f"file={tmp}/stick,format=raw,discard=unmap,if=none,id=a"
                 + ",throttling.bps-write=150000000" * (part == "wipe"),
                 "-device", "usb-storage,drive=a,removable=on,serial=STICK",
                 "-drive", f"file={tmp}/big,format=raw,discard=unmap,if=none,id=b", "-device", "usb-storage,drive=b,serial=BIG",
                 "-drive", f"file={tmp}/internal,format=raw,if=virtio",
                 "-kernel", f"/usr/lib/modules/{os.uname().release}/vmlinuz", "-append",
                 "root=host rootfstype=virtiofs ro console=ttyS0 loglevel=1 panic=-1 "
                 f"init={HERE}/test_usb_toolkit.py -- {part}"],
                stdin=subprocess.DEVNULL, stdout=console, stderr=console)
            end = time.monotonic() + 60
            while qemu.poll() is None:
                used = sum(os.stat(f"{tmp}/{i}").st_blocks * 512 for i in images)
                if used > MAX_IMAGES or time.monotonic() > end:
                    qemu.kill()
                    print(f"{part}: VM killed, {'timeout' if used <= MAX_IMAGES else 'images grew too big'}")
                time.sleep(0.05)
    finally:
        fsd.terminate()
        fsd.wait()
    return open(f"{tmp}/console", errors="replace").read()


def host():
    def one(part):
        with tempfile.TemporaryDirectory() as tmp:
            return vm(part, tmp)
    parts = sys.argv[1:] or PARTS
    with ThreadPoolExecutor(6) as pool:  # each VM can use about 2 GB of RAM with its images
        results = dict(zip(parts, pool.map(one, parts)))
    failed = [p for p, out in results.items() if "PART PASSED" not in out]
    for p, out in results.items():
        print(f"--- {p}\n" + (out[-5000:] if p in failed else "\n".join(re.findall(r"ok   .*", out))))
    print(f"FAILED: {failed}" if failed else "ALL PASSED")
    sys.exit(bool(failed))


def guest(part):
    os.environ.update(PATH="/usr/bin", HOME="/run", LANG="C.UTF-8")
    sh("mount -t proc proc /proc; mount -t sysfs sys /sys; mountpoint -q /dev || mount -t devtmpfs dev /dev;"
       "mount -t tmpfs run /run; mount -t tmpfs var /var/lib; mkdir -p /run/dbus /run/pc /run/media /run/m")
    # daemons must not inherit the captured pipe, sh() would wait for them forever
    # the emulated fake drive is a mapped device, which udisks would otherwise treat as part of the system
    sh("mkdir -p /run/udev/rules.d; echo 'KERNEL==\"dm-*\", ENV{UDISKS_SYSTEM}=\"0\"' > /run/udev/rules.d/99-test.rules")
    sh("/usr/lib/systemd/systemd-udevd --daemon >/dev/null 2>&1; udevadm trigger --action=add; udevadm settle -t 15")
    # Root is never asked for a password, so the app has to talk to udisks as a normal user. What would make a
    # password prompt pop up on a desktop is refused here, so the test fails.
    policy = ElementTree.parse("/usr/share/polkit-1/actions/org.freedesktop.UDisks2.policy")
    free = [a.get("id") for a in policy.iter("action") if a.findtext("defaults/allow_active") == "yes"]
    os.makedirs("/run/polkit-1/rules.d")
    with open("/run/polkit-1/rules.d/00-test.rules", "w") as rules:
        rules.write("""polkit.addRule(function(action, subject) {
            if (action.id.indexOf("org.freedesktop.udisks2.") !== 0) return;
            // there are no login seats in this VM
            if (%s.indexOf(action.id.replace("-other-seat", "")) >= 0) return polkit.Result.YES;
            polkit.log("WOULD ASK FOR A PASSWORD: " + action.id);
            return polkit.Result.NO;
        });""" % json.dumps(free))
    log = open("/run/log", "w")
    for cmd, name in ((["dbus-daemon", "--system", "--nofork", "--nopidfile"], "org.freedesktop.DBus"),
                      (["/usr/lib/polkit-1/polkitd", "--log-level=notice"], "org.freedesktop.PolicyKit1"),
                      (["/usr/lib/udisks2/udisksd"], "org.freedesktop.UDisks2")):
        subprocess.Popen(cmd, stdout=log, stderr=log)
        while not os.path.exists("/run/dbus/system_bus_socket"):
            time.sleep(0.05)
        sh(f"gdbus wait --system --timeout 15 {name}")
    sys.path.insert(0, HERE)
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # noqa: F401, loaded before the switch below, after it GTK would quit
    user = os.stat(HERE).st_uid
    os.seteuid(user)  # the bus remembers who opened the connection, the import does that
    try:
        import usb_toolkit as f
    finally:
        os.seteuid(0)

    while len(f.drives()) < 2:  # USB needs a moment after boot, the host gives up after a minute
        time.sleep(0.1)

    def stick(serial="STICK"):
        return next(d for d in f.drives() if serial in d.id[1])

    def job():
        return f.Job(lambda *a: None)

    def ok(msg):
        print(f"ok   {msg}", flush=True)

    def refuses(words, fn, *args):
        try:
            fn(*args)
        except Exception as e:
            assert words in f.why(e), f"wrong error: {f.why(e)}"
        else:
            raise AssertionError(f"should have refused: {words}")

    def mount():
        m = f.call(stick().volumes[0].path, f.FS, "Mount", "(a{sv})", {})[0]
        time.sleep(0.5)
        return m

    def unmount():
        f.call(stick().volumes[0].path, f.FS, "Unmount", "(a{sv})", {})

    def fill(m):
        os.makedirs(f"{m}/Fotky/léto")
        open(f"{m}/Fotky/léto/žluťoučký kůň.txt", "w").write("ahoj")
        with open(f"{m}/big.bin", "wb") as out:
            for _ in range(100):
                out.write(os.urandom(1 << 20))

    def sums(folder):
        return sh(f"cd '{folder}' && find . -type f -exec sha256sum {{}} + | sort")

    if part in ("vfat", "exfat", "ext4", "ntfs"):
        assert len(f.drives()) == 2 and not any("/vd" in d.dev for d in f.drives()), f.drives()
        ok("only the two USB drives are offered, the internal disk is not")
        job().format(stick(), [(part, "Foto 1", 0)])
        assert not stick().mounts
        got = sh(f"udevadm settle; blkid -p -o export {stick().dev}1").replace("\\", "").lower().split("\n")
        ptype = {"vfat": "0xc", "exfat": "0x7", "ext4": "0x83", "ntfs": "0x7"}[part]
        assert {f"type={part}", "label=foto 1", f"part_entry_type={ptype}"} <= set(got), got
        ok(f"{part}: formatted, labelled, right partition type")
        m = mount()
        assert os.stat(m).st_uid == user, "the user could not write to their own drive"
        fill(m)
        want = sums(m)
        for mounted in (True, False):
            if not mounted:
                unmount()
            dest = job().copy(stick(), "/run/pc")
            assert sums(dest) == want
            assert bool(stick().mounts) == mounted, "mount state should be left as it was"
            sh(f"rm -r '{dest}'")
        ok(f"{part}: every copied file identical, from a mounted and an unmounted drive")
        mount()
        job().format(stick(), [("exfat", "", 0)])
        assert not stick().volumes[0].label
        ok(f"{part}: reformatted while mounted")
        d = stick()
        job().format(d, [(part, "", 0)])
        tested = job().test(d)
        assert tested > d.size * 0.85, tested
        assert not stick().mounts and "capacity-test" not in os.listdir(mount())
        ok(f"{part}: an honest drive passes the capacity test, {tested / d.size:.0%} of it checked, and is empty after")

    elif part == "wipe":
        secret = b"TAJNY-SOUBOR"

        def leftovers():
            """How often the secret is still on the raw drive, and whether its last MiB is dirty."""
            with open(stick().dev, "rb") as raw:
                found, tail = 0, b""
                while chunk := raw.read(1 << 20):
                    found, tail = found + chunk.count(secret), chunk
            return found, any(tail)

        def soil():
            job().format(stick(), [("exfat", "", 0)])
            m = mount()
            with open(f"{m}/secret", "wb") as out:
                out.write(secret * 2_000_000)
            unmount()
            with open(stick().dev, "r+b") as raw:
                raw.seek(-(1 << 20), 2)
                raw.write(b"x" * (1 << 20))

        soil()
        job().format(stick(), [("exfat", "", 0)])
        assert leftovers()[0] > 1_000_000, "the control must find the files after a normal format"
        ok("control: a normal format leaves the old file readable on the raw drive")
        j, seen = job(), []
        j.report = lambda msg, fraction: seen.append((msg, fraction))
        j.format(stick(), [("exfat", "Cista", 0)], wipe=True)
        assert leftovers() == (0, False), leftovers()
        assert any(fraction and "left" in msg for msg, fraction in seen), seen
        assert stick().volumes[0].label.lower() == "cista"
        os.listdir(mount())
        unmount()
        ok(f"a wipe leaves nothing, first to last byte, and the drive works after ({seen[1][0]})")
        soil()
        j = job()
        j.report = lambda msg, fraction: fraction and j.stop()
        refuses("The wipe did not finish", j.format, stick(), [("exfat", "", 0)], True)
        job().format(stick(), [("exfat", "", 0)])
        ok("Stop during a wipe says it did not finish, and the drive can be formatted again")

    elif part == "fake":
        # 300 MB that claims 3 GB and wraps around: late writes land on the oldest data
        sh("modprobe scsi_debug dev_size_mb=300 virtual_gb=3 removable=1; sleep 2; udevadm settle -t 10; sleep 1")
        d = next(d for d in f.drives() if "scsi_debug" in d.name)
        job().format(d, [("exfat", "", 0)])
        for name, d in (("wraps around", d), ("drops data", None)):
            if not d:
                # the same size, but everything past 300 MB vanishes without an error
                sh(f"printf '0 600000 linear {stick().dev} 0\\n600000 5400000 zero\\n' | dmsetup create fake;"
                   "mkfs.exfat /dev/mapper/fake; udevadm trigger; udevadm settle -t 10; sleep 1")
                dev = os.path.realpath("/dev/mapper/fake")
                path = next(p for p, i in f.objects().items() if f.BLOCK in i and f.text(i[f.BLOCK]["Device"]) == dev)
                d = SimpleNamespace(id="fake", size=5400000 * 512, volumes=[SimpleNamespace(path=path)], mounts=[],
                                    unlocked=[])
                f.drives = lambda: [d]
            try:
                job().test(d)
            except RuntimeError as e:
                assert "fake or broken" in str(e), e
                caught = re.search(r"about ([\d.,]+)\sMB", str(e))
                assert caught and float(caught[1].replace(",", ".")) < 1100, f"caught too late: {e}"
                ok(f"a fake that {name} is caught: {e}")
            else:
                raise AssertionError(f"a fake that {name} passed")

    elif part == "refusals":
        job().format(stick(), [("ext4", "", 0)])
        m = mount()
        fill(m)
        want = sums(m)
        refuses("on the USB drive itself", job().copy, stick(), m)
        ok("copying onto the drive itself")
        sh("mount -t tmpfs -o size=50M small /run/m")
        refuses("Not enough space", job().copy, stick(), "/run/m")
        ok("PC without enough space")
        sh("umount /run/m; mount -t tmpfs -o nr_inodes=4 few /run/m")
        refuses("nothing was erased", job().copy, stick(), "/run/m")
        ok("a file that fails to copy")
        j = job()
        j.report = lambda msg, fraction: fraction and j.stop()
        refuses("Stopped", j.copy, stick(), "/run/pc")
        refuses("Stopped", j.format, stick(), [("exfat", "", 0)])
        ok("Stop pressed during the copy")
        with open(f"{m}/big.bin"):
            refuses("busy", job().format, stick(), [("exfat", "", 0)])
        ok("drive in use by another program")
        refuses("busy", lambda d, held: job().eject(d), stick(), open(f"{m}/big.bin"))
        ok("ejecting a drive in use")
        assert sums(m) == want
        unmount()
        old = stick()
        dev = old.dev[5:]
        host = next(p for p in os.path.realpath(f"/sys/block/{dev}/device").split("/") if re.fullmatch(r"host\d+", p))
        sh(f"echo 1 > /sys/block/{dev}/device/delete; udevadm settle -t 5; sleep 1;"
           f"echo '- - -' > /sys/class/scsi_host/{host}/scan; sleep 2; udevadm settle -t 5; sleep 1")
        refuses("unplugged or swapped", job().format, old, [("exfat", "", 0)])
        assert sums(mount()) == want
        ok("drive re-plugged since it was picked; files still identical after all of this")
        d, j = stick(), job()
        j.format(d, [("exfat", "", 0)])
        j.report = lambda msg, fraction: fraction and j.stop()
        refuses("The drive is erased", j.test, d)
        assert not stick().mounts and os.listdir(mount()) == [], "test files must not stay behind"
        ok("Stop pressed during the capacity test")

    elif part == "partitions":
        layout = [("exfat", "Windows", 200 * 10**6), ("vfat", "Radio", 150 * 10**6), ("ext4", "Linux", 0)]
        job().format(stick(), layout)
        made = [(o[f.PART], o[f.BLOCK]) for p, o in sorted(f.objects().items())
                if o.get(f.PART, {}).get("Table") == stick().path]
        assert [(b["IdType"], b["IdLabel"].lower()) for _, b in made] == [(t, n.lower()) for t, n, _ in layout], made
        for (part_, _), (_, _, size) in zip(made, layout):
            assert part_["Offset"] % f.MIB == 0 and (not size or abs(part_["Size"] - size) < 2 * f.MIB), part_
        assert all(a["Offset"] + a["Size"] <= b["Offset"] for (a, _), (b, _) in zip(made, made[1:])), "overlap"
        end = made[-1][0]["Offset"] + made[-1][0]["Size"]
        assert stick().size - end < 3 * f.MIB, "the last partition should reach the end"
        ok("three partitions with the right formats, names and sizes, no overlap, no wasted space")
        for v in stick().volumes:
            m = f.call(v.path, f.FS, "Mount", "(a{sv})", {})[0]
            open(f"{m}/{v.label}.txt", "w").write(v.label)
            f.call(v.path, f.FS, "Unmount", "(a{sv})", {})
        dest = job().copy(stick(), "/run/pc")
        found = sorted(x.lower() for _, _, files in os.walk(dest) for x in files)
        assert found == ["linux.txt", "radio.txt", "windows.txt"] and len(os.listdir(dest)) == 3, found
        ok("copying takes the files from all of them")
        for v in stick().volumes:
            f.call(v.path, f.FS, "Mount", "(a{sv})", {})
        job().format(stick(), [("exfat", "", 0)])
        assert len(stick().volumes) == 1 and not stick().lost
        ok("three mounted partitions go back to one")
        job().format(stick("BIG"), [("exfat", "A", 10**12), ("ext4", "B", 0)])
        assert [v.label for v in stick("BIG").volumes] == ["A", "B"]
        ok("a 3 TB drive splits past the 2 TB mark")
        refuses("creating partition 1 of 2 failed", job().format, stick(), [("exfat", "", 10**10), ("exfat", "", 0)])
        ok("a layout bigger than the drive fails with a clear message")

    elif part == "encrypted":
        f.call(stick().path, f.BLOCK, "Format", "(sa{sv})", "ext4", {"encrypt.passphrase": f.GLib.Variant("s", "x")})
        assert len(stick().volumes) == 1 and not stick().lost, stick()
        fill(mount())
        job().format(stick(), [("exfat", "", 0)])
        assert "exFAT" in stick().volumes[0].info, stick()
        ok("an unlocked encrypted drive can be read and reformatted")
        f.call(stick().path, f.BLOCK, "Format", "(sa{sv})", "ext4", {"encrypt.passphrase": f.GLib.Variant("s", "x")})
        f.call(stick().path, f"{f.UD}.Encrypted", "Lock", "(a{sv})", {})
        time.sleep(1)
        assert stick().lost and not stick().volumes, stick()
        refuses("no readable files", job().copy, stick(), "/run/pc")
        job().format(stick(), [("exfat", "", 0)])
        ok("a locked one is reported as not copyable and can be reformatted")

    elif part == "big":
        job().format(stick("BIG"), [("exfat", "BIG", 0)])
        assert "PTTYPE=gpt" in sh(f"udevadm settle; blkid -p -o export {stick('BIG').dev}")
        ok("3 TB drive gets GPT")
        job().format(stick(), [("exfat", "", 0)])
        mount()
        for serial in ("STICK", "BIG"):  # one is ejected, the other powered off
            d = stick(serial)
            job().eject(d)
            time.sleep(1)
            assert not any(x.id == d.id for x in f.drives()), f.drives()
        assert "/run/media" not in open("/proc/mounts").read()
        ok("a mounted stick ejects and a USB disk powers off")
    print("PART PASSED", flush=True)


if os.getpid() == 1:
    try:
        guest(sys.argv[1])
    except BaseException as e:
        import traceback
        traceback.print_exc()
        print(getattr(e, "stderr", ""), open("/run/log").read()[-3000:] if os.path.exists("/run/log") else "")
    sys.stdout.flush()
    time.sleep(0.5)
    open("/proc/sysrq-trigger", "w").write("o")
    time.sleep(10)
else:
    host()
