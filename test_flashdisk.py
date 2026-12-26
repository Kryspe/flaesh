#!/usr/bin/python3 -B
"""Run it: boots this system read-only in a throwaway QEMU VM with fake USB sticks and formats those."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

PARTS = ["refusals", "wipe", "fake", "vfat", "exfat", "ext4", "encrypted", "big"] + ["ntfs"] * bool(shutil.which("mkfs.ntfs"))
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
                 "root=host rootfstype=virtiofs ro console=ttyS0 loglevel=4 panic=-1 "
                 f"init={HERE}/test_flashdisk.py -- {part}"],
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
    sh("/usr/lib/systemd/systemd-udevd --daemon >/dev/null 2>&1; udevadm trigger --action=add; udevadm settle -t 15")
    log = open("/run/log", "w")
    for cmd in (["dbus-daemon", "--system", "--nofork", "--nopidfile"], ["/usr/lib/polkit-1/polkitd", "--no-debug"],
                ["/usr/lib/udisks2/udisksd"]):
        subprocess.Popen(cmd, stdout=log, stderr=log)
        time.sleep(1.5)
    sys.path.insert(0, HERE)
    import flashdisk as f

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
        job().format(stick(), part, "Foto 1")
        assert not stick().mounts
        got = sh(f"udevadm settle; blkid -p -o export {stick().dev}1").replace("\\", "").lower().split("\n")
        ptype = {"vfat": "0xc", "exfat": "0x7", "ext4": "0x83", "ntfs": "0x7"}[part]
        assert {f"type={part}", "label=foto 1", f"part_entry_type={ptype}"} <= set(got), got
        ok(f"{part}: formatted, labelled, right partition type")
        m = mount()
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
        job().format(stick(), "exfat", "")
        assert not stick().volumes[0].label
        ok(f"{part}: reformatted while mounted")
        d = stick()
        job().format(d, part, "")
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
            job().format(stick(), "exfat", "")
            m = mount()
            with open(f"{m}/secret", "wb") as out:
                out.write(secret * 2_000_000)
            unmount()
            with open(stick().dev, "r+b") as raw:
                raw.seek(-(1 << 20), 2)
                raw.write(b"x" * (1 << 20))

        soil()
        job().format(stick(), "exfat", "")
        assert leftovers()[0] > 1_000_000, "the control must find the files after a normal format"
        ok("control: a normal format leaves the old file readable on the raw drive")
        j, seen = job(), []
        j.report = lambda msg, fraction: seen.append((msg, fraction))
        j.format(stick(), "exfat", "Cista", wipe=True)
        assert leftovers() == (0, False), leftovers()
        assert any(fraction and "left" in msg for msg, fraction in seen), seen
        assert stick().volumes[0].label.lower() == "cista"
        os.listdir(mount())
        unmount()
        ok(f"a wipe leaves nothing, first to last byte, and the drive works after ({seen[1][0]})")
        soil()
        j = job()
        j.report = lambda msg, fraction: fraction and j.stop()
        refuses("The wipe did not finish", j.format, stick(), "exfat", "", True)
        job().format(stick(), "exfat", "")
        ok("Stop during a wipe says it did not finish, and the drive can be formatted again")

    elif part == "fake":
        # 300 MB that claims 3 GB and wraps around: late writes land on the oldest data
        sh("modprobe scsi_debug dev_size_mb=300 virtual_gb=3 removable=1; sleep 2; udevadm settle -t 10; sleep 1")
        d = next(d for d in f.drives() if "scsi_debug" in d.name)
        job().format(d, "exfat", "")
        for name, d in (("wraps around", d), ("drops data", None)):
            if not d:
                # the same size, but everything past 300 MB vanishes without an error
                sh(f"printf '0 600000 linear {stick().dev} 0\\n600000 5400000 zero\\n' | dmsetup create fake;"
                   "mkfs.exfat /dev/mapper/fake; udevadm trigger; udevadm settle -t 10; sleep 1")
                dev = os.path.realpath("/dev/mapper/fake")
                path = next(p for p, i in f.objects().items() if f.BLOCK in i and f.text(i[f.BLOCK]["Device"]) == dev)
                d = SimpleNamespace(id="fake", size=5400000 * 512, volumes=[SimpleNamespace(path=path)], mounts=[])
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
        job().format(stick(), "ext4", "")
        m = mount()
        fill(m)
        want = sums(m)
        refuses("on the flash drive itself", job().copy, stick(), m)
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
        refuses("Stopped", j.format, stick(), "exfat", "")
        ok("Stop pressed during the copy")
        with open(f"{m}/big.bin"):
            refuses("busy", job().format, stick(), "exfat", "")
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
        refuses("unplugged or swapped", job().format, old, "exfat", "")
        assert sums(mount()) == want
        ok("drive re-plugged since it was picked; files still identical after all of this")
        d = stick()
        job().format(d, "exfat", "")
        j = job()
        j.report = lambda msg, fraction: fraction and j.stop()
        refuses("the test did not finish", j.test, d)
        assert not stick().mounts and os.listdir(mount()) == [], "test files must not stay behind"
        ok("Stop pressed during the capacity test")

    elif part == "encrypted":
        f.call(stick().path, f.BLOCK, "Format", "(sa{sv})", "ext4", {"encrypt.passphrase": f.GLib.Variant("s", "x")})
        assert len(stick().volumes) == 1 and not stick().lost, stick()
        fill(mount())
        job().format(stick(), "exfat", "")
        assert "exFAT" in stick().volumes[0].info, stick()
        ok("an unlocked encrypted drive can be read and reformatted")
        f.call(stick().path, f.BLOCK, "Format", "(sa{sv})", "ext4", {"encrypt.passphrase": f.GLib.Variant("s", "x")})
        f.call(stick().path, f"{f.UD}.Encrypted", "Lock", "(a{sv})", {})
        time.sleep(1)
        assert stick().lost and not stick().volumes, stick()
        refuses("no readable files", job().copy, stick(), "/run/pc")
        job().format(stick(), "exfat", "")
        ok("a locked one is reported as not copyable and can be reformatted")

    elif part == "big":
        job().format(stick("BIG"), "exfat", "BIG")
        assert "PTTYPE=gpt" in sh(f"udevadm settle; blkid -p -o export {stick('BIG').dev}")
        ok("3 TB drive gets GPT")
        job().format(stick(), "exfat", "")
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
