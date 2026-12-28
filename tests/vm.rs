//! `cargo test` boots this system read-only in throwaway QEMU VMs with fake USB sticks and formats those.
//! `cargo test --test vm -- wipe` runs one part. The same program is the first process inside the VM.

#![allow(clippy::zombie_processes)] // the daemons in the VM end together with it

mod gui;

use adw::prelude::*;
use flaesh::*;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File};
use std::io::{Read, Seek, SeekFrom, Write};
use std::os::unix::{fs::MetadataExt, process::CommandExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread::{self, sleep};
use std::time::{Duration, Instant};
use std::{env, panic};

const PARTS: [&str; 11] =
    ["refusals", "wipe", "fake", "partitions", "vfat", "exfat", "ext4", "ntfs", "encrypted", "big", "window"];
/// Real bytes per VM. Without discard=unmap, TRIM on the 3 TB image fills the host disk.
const MAX_IMAGES: u64 = 3 << 30;
/// Each VM can use about 2 GB of RAM with its images.
const AT_ONCE: usize = 6;

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    if std::process::id() == 1 {
        inside(&args[0]);
    } else if args.first().is_some_and(|a| a == "--gui") {
        gui::test();
    } else {
        host(args);
    }
}

pub fn sh(cmd: &str) -> String {
    let out = Command::new("sh").args(["-ec", cmd]).output().unwrap();
    assert!(out.status.success(), "{cmd}\n{}", String::from_utf8_lossy(&out.stderr));
    String::from_utf8_lossy(&out.stdout).trim().to_owned()
}

pub fn ok(message: &str) {
    println!("ok   {message}");
}

pub fn wait_for(what: &str, mut ready: impl FnMut() -> bool) {
    let start = Instant::now();
    while !ready() {
        assert!(start.elapsed() < Duration::from_secs(20), "waited too long for {what}");
        sleep(Duration::from_millis(50));
    }
}

// --- on the PC -------------------------------------------------------------------------------------------------------

fn host(parts: Vec<String>) {
    let mut parts = if parts.is_empty() { PARTS.map(String::from).to_vec() } else { parts };
    if !Path::new("/usr/bin/mkfs.ntfs").exists() {
        parts.retain(|p| p != "ntfs");
        println!("skipping ntfs, mkfs.ntfs is not installed");
    }
    let (queue, failed) = (Mutex::new(parts.into_iter()), Mutex::new(vec![]));
    thread::scope(|threads| {
        for _ in 0..AT_ONCE {
            threads.spawn(|| {
                loop {
                    let Some(part) = queue.lock().unwrap().next() else { break };
                    let folder = env::temp_dir().join(format!("flaesh-{}-{part}", std::process::id()));
                    fs::create_dir(&folder).unwrap();
                    let out = vm(&part, &folder);
                    fs::remove_dir_all(&folder).unwrap();
                    if out.contains("PART PASSED") {
                        let oks: Vec<&str> = out.lines().filter(|l| l.starts_with("ok   ")).collect();
                        println!("--- {part}\n{}", oks.join("\n"));
                    } else {
                        let tail: Vec<&str> = out.lines().rev().take(60).collect();
                        println!("--- {part}\n{}", tail.into_iter().rev().collect::<Vec<_>>().join("\n"));
                        failed.lock().unwrap().push(part);
                    }
                }
            });
        }
    });
    let failed = failed.into_inner().unwrap();
    assert!(failed.is_empty(), "FAILED: {failed:?}");
    println!("ALL PASSED");
}

/// Boot one VM for one part. Returns its console output, also when it hangs.
fn vm(part: &str, folder: &Path) -> String {
    let dir = folder.display();
    let images = [("stick", 600 << 20), ("big", 3 << 40), ("internal", 1 << 30)];
    for (name, size) in images {
        File::create(folder.join(name)).unwrap().set_len(size).unwrap();
    }
    let mut files = Command::new("/usr/lib/virtiofsd")
        .args([&format!("--socket-path={dir}/fs.sock"), "--shared-dir=/", "--readonly", "--sandbox=none"])
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    wait_for("virtiofsd", || folder.join("fs.sock").exists());
    let console = File::create(folder.join("console")).unwrap();
    // slowed down, so that a wipe takes long enough to watch and stop
    let slow = if ["wipe", "window"].contains(&part) { ",throttling.bps-write=150000000" } else { "" };
    let mut qemu = Command::new("qemu-system-x86_64")
        .args("-enable-kvm -cpu host -smp 2 -m 1200M -nographic -no-reboot -nic none".split(' '))
        .args("-object memory-backend-memfd,id=m,size=1200M,share=on -numa node,memdev=m".split(' '))
        .args(["-chardev", &format!("socket,id=c,path={dir}/fs.sock")])
        .args("-device vhost-user-fs-pci,chardev=c,tag=host -device qemu-xhci".split(' '))
        .args(["-drive", &format!("file={dir}/stick,format=raw,discard=unmap,if=none,id=a{slow}")])
        .args(["-device", "usb-storage,drive=a,removable=on,serial=STICK"])
        .args(["-drive", &format!("file={dir}/big,format=raw,discard=unmap,if=none,id=b")])
        .args(["-device", "usb-storage,drive=b,serial=BIG"])
        .args(["-drive", &format!("file={dir}/internal,format=raw,if=virtio")])
        .args(["-kernel", &format!("/usr/lib/modules/{}/vmlinuz", sh("uname -r")), "-append"])
        .arg(format!(
            "root=host rootfstype=virtiofs ro console=ttyS0 loglevel=1 panic=-1 PATH=/usr/bin HOME=/run LANG=C.UTF-8 \
             RUST_BACKTRACE=0 init={} -- {part}",
            env::current_exe().unwrap().display()
        ))
        .stdin(Stdio::null())
        .stdout(console.try_clone().unwrap())
        .stderr(console)
        .spawn()
        .unwrap();
    let start = Instant::now();
    while qemu.try_wait().unwrap().is_none() {
        let used: u64 = images.iter().map(|(name, _)| fs::metadata(folder.join(name)).unwrap().blocks() * 512).sum();
        if used > MAX_IMAGES || start.elapsed() > Duration::from_secs(60) {
            println!("{part}: VM killed after {:?} with {used} bytes of images", start.elapsed());
            qemu.kill().unwrap();
        }
        sleep(Duration::from_millis(50));
    }
    let _ = files.kill(); // it may have ended together with the VM
    files.wait().unwrap();
    String::from_utf8_lossy(&fs::read(folder.join("console")).unwrap()).into_owned()
}

// --- in the VM -------------------------------------------------------------------------------------------------------

fn inside(part: &str) {
    println!(); // the BIOS leaves the cursor in the middle of a line
    let passed = panic::catch_unwind(|| {
        let user = boot();
        match part {
            "refusals" => refusals(),
            "wipe" => wipe(),
            "fake" => fake(),
            "partitions" => partitions(),
            "encrypted" => encrypted(),
            "big" => big(),
            "window" => window(user),
            _ => file_system(FORMATS.iter().find(|f| f.id == part).expect("a known part").id, user),
        }
    });
    match passed {
        Ok(()) => println!("PART PASSED"),
        Err(_) => {
            let log = fs::read_to_string("/run/log").unwrap_or_default();
            // the rest is about systemd and logind, which this VM does not have
            log.lines()
                .filter(|l| l.contains("PASSWORD") || l.contains("udisks-WARNING"))
                .for_each(|l| println!("{l}"));
        }
    }
    sleep(Duration::from_millis(500));
    fs::write("/proc/sysrq-trigger", "o").unwrap();
    sleep(Duration::from_secs(10));
}

/// Starts what the app needs. Returns the user it runs as.
fn boot() -> u32 {
    sh("mount -t proc proc /proc; mount -t sysfs sys /sys; mountpoint -q /dev || mount -t devtmpfs dev /dev
        mount -t tmpfs run /run; mount -t tmpfs var /var/lib; mkdir -p /run/dbus /run/pc /run/media /run/m
        mkdir -p /run/udev/rules.d /run/polkit-1/rules.d");
    // the emulated fake drive is a mapped device, which udisks would otherwise treat as part of the system
    fs::write("/run/udev/rules.d/99-test.rules", "KERNEL==\"dm-*\", ENV{UDISKS_SYSTEM}=\"0\"\n").unwrap();
    // daemons must not inherit the captured pipe, sh() would wait for them forever
    sh("/usr/lib/systemd/systemd-udevd --daemon >/dev/null 2>&1; udevadm trigger --action=add; udevadm settle -t 15");
    // Root is never asked for a password, so the app has to talk to udisks as a normal user. What would make a
    // password prompt pop up on a desktop is refused here, so the test fails.
    let policy = fs::read_to_string("/usr/share/polkit-1/actions/org.freedesktop.UDisks2.policy").unwrap();
    let free: Vec<&str> = policy
        .split("<action id=\"")
        .skip(1)
        .filter(|action| action.contains("<allow_active>yes</allow_active>"))
        .map(|action| action.split('"').next().unwrap())
        .collect();
    assert!(free.contains(&"org.freedesktop.udisks2.modify-device"), "{free:?}");
    let rule = format!(
        "polkit.addRule(function(action, subject) {{
            if (action.id.indexOf('org.freedesktop.udisks2.') !== 0) return;
            // there are no login seats in this VM
            if ({free:?}.indexOf(action.id.replace('-other-seat', '')) >= 0) return polkit.Result.YES;
            polkit.log('WOULD ASK FOR A PASSWORD: ' + action.id);
            return polkit.Result.NO;
        }});"
    );
    fs::write("/run/polkit-1/rules.d/00-test.rules", rule).unwrap();
    let log = File::create("/run/log").unwrap();
    for (cmd, name) in [
        ("dbus-daemon --system --nofork --nopidfile", "org.freedesktop.DBus"),
        ("/usr/lib/polkit-1/polkitd --log-level=notice", "org.freedesktop.PolicyKit1"),
        ("/usr/lib/udisks2/udisksd", "org.freedesktop.UDisks2"),
    ] {
        let mut words = cmd.split(' ');
        let mut daemon = Command::new(words.next().unwrap());
        daemon.args(words).stdout(log.try_clone().unwrap()).stderr(log.try_clone().unwrap()).spawn().unwrap();
        wait_for("D-Bus", || Path::new("/run/dbus/system_bus_socket").exists());
        sh(&format!("gdbus wait --system --timeout 15 {name}"));
    }
    let user = fs::metadata(env::current_exe().unwrap()).unwrap().uid();
    assert_ne!(user, 0, "run the tests as a normal user");
    // the bus remembers who opened the connection
    unsafe { libc::seteuid(user) };
    std::sync::LazyLock::force(&BUS);
    unsafe { libc::seteuid(0) };
    wait_for("the USB drives", || drives().unwrap().len() == 2);
    user
}

fn drive(serial: &str) -> Drive {
    drives().unwrap().into_iter().find(|d| d.id.1.contains(serial)).unwrap_or_else(|| panic!("{serial} is missing"))
}

fn stick() -> Drive {
    drive("STICK")
}

fn job() -> Job {
    Job::new(Arc::default(), |_, _| ())
}

/// Presses Stop as soon as there is some progress.
fn stopping_job() -> Job {
    let stop = Arc::<Stop>::default();
    Job::new(stop.clone(), move |_, fraction| {
        if fraction.is_some_and(|f| f > 0.0) {
            stop.press();
        }
    })
}

fn part(fs: &'static str, label: &str, size: u64) -> Part {
    Part { fs, label: label.into(), size }
}

fn format(d: &Drive, fs: &'static str, label: &str) {
    job().format(d, &[part(fs, label, 0)], false).unwrap();
}

fn refuses<T>(words: &str, result: Result<T>) {
    match result {
        Ok(_) => panic!("should have refused: {words}"),
        Err(Fail(why)) => assert!(why.contains(words), "wrong error: {why}"),
    }
}

fn mount_stick() -> PathBuf {
    let folder = mount(&stick().volumes[0].path, Options::new()).unwrap();
    sleep(Duration::from_millis(500));
    folder
}

fn unmount_stick() {
    unmount(&stick().volumes[0].path).unwrap();
}

fn fill(folder: &Path) {
    fs::create_dir_all(folder.join("Fotky/léto")).unwrap();
    fs::write(folder.join("Fotky/léto/žluťoučký kůň.txt"), "ahoj").unwrap();
    sh(&format!("head -c 100M /dev/urandom > '{}/big.bin'", folder.display()));
}

fn sums(folder: &Path) -> String {
    sh(&format!("cd '{}' && find . -type f -exec sha256sum {{}} + | sort", folder.display()))
}

fn is_empty(folder: &Path) -> bool {
    fs::read_dir(folder).unwrap().next().is_none()
}

fn file_system(fs: &'static str, user: u32) {
    assert!(!drives().unwrap().iter().any(|d| d.dev.contains("/vd")));
    ok("only the two USB drives are offered, the internal disk is not");
    format(&stick(), fs, "Foto 1");
    assert!(stick().mounts.is_empty());
    let got = sh(&format!("udevadm settle; blkid -p -o export {}1", stick().dev)).replace('\\', "").to_lowercase();
    let got: BTreeSet<&str> = got.lines().collect();
    let kind = BTreeMap::from([("vfat", "0xc"), ("exfat", "0x7"), ("ext4", "0x83"), ("ntfs", "0x7")])[fs];
    for want in [&format!("type={fs}"), "label=foto 1", &format!("part_entry_type={kind}")] {
        assert!(got.contains(want), "{want} is not in {got:?}");
    }
    ok(&format!("{fs}: formatted, labelled, right partition type"));
    let folder = mount_stick();
    assert_eq!(fs::metadata(&folder).unwrap().uid(), user, "the user could not write to their own drive");
    fill(&folder);
    let want = sums(&folder);
    for mounted in [true, false] {
        if !mounted {
            unmount_stick();
        }
        let dest = job().copy(&stick(), Path::new("/run/pc")).unwrap();
        assert_eq!(sums(&dest), want);
        assert_eq!(!stick().mounts.is_empty(), mounted, "the drive should be left as it was");
        fs::remove_dir_all(dest).unwrap();
    }
    ok(&format!("{fs}: every copied file identical, from a mounted and an unmounted drive"));
    mount_stick();
    format(&stick(), "exfat", "");
    assert_eq!(stick().volumes[0].label, "");
    ok(&format!("{fs}: reformatted while mounted"));
    let d = stick();
    format(&d, fs, "");
    let tested = job().test(&d).unwrap() as f64 / d.size as f64;
    assert!(tested > 0.85, "{tested}");
    assert!(stick().mounts.is_empty() && !mount_stick().join("capacity-test").exists());
    let percent = tested * 100.0;
    ok(&format!("{fs}: an honest drive passes the capacity test, {percent:.0}% of it checked, and is empty after"));
}

const SECRET: &[u8] = b"TAJNY-SOUBOR";

/// How often the secret is still on the raw drive, and whether its last MiB is dirty.
fn leftovers() -> (usize, bool) {
    let mut raw = File::open(stick().dev).unwrap();
    let (mut found, mut chunk) = (0, vec![0; MIB as usize]);
    while raw.read_exact(&mut chunk).is_ok() {
        found += chunk.windows(SECRET.len()).filter(|w| w[0] == SECRET[0] && *w == SECRET).count();
    }
    (found, chunk.iter().any(|byte| *byte != 0))
}

fn soil() {
    format(&stick(), "exfat", "");
    fs::write(mount_stick().join("secret"), SECRET.repeat(2_000_000)).unwrap();
    unmount_stick();
    let mut raw = File::options().write(true).open(stick().dev).unwrap();
    raw.seek(SeekFrom::End(-(MIB as i64))).unwrap();
    raw.write_all(&[b'x'; MIB as usize]).unwrap();
}

fn wipe() {
    soil();
    format(&stick(), "exfat", "");
    assert!(leftovers().0 > 1_000_000, "the control must find the files after a normal format");
    ok("control: a normal format leaves the old file readable on the raw drive");
    let seen = Arc::<Mutex<Vec<String>>>::default();
    let log = seen.clone();
    let mut watched = Job::new(Arc::default(), move |message, fraction| {
        if fraction.is_some() {
            log.lock().unwrap().push(message.into());
        }
    });
    watched.format(&stick(), &[part("exfat", "Cista", 0)], true).unwrap();
    assert_eq!(leftovers(), (0, false));
    let seen = seen.lock().unwrap();
    assert!(seen.iter().any(|m| m.contains("left")), "{seen:?}");
    assert_eq!(stick().volumes[0].label.to_lowercase(), "cista");
    assert!(is_empty(&mount_stick()));
    unmount_stick();
    ok(&format!("a wipe leaves nothing, first to last byte, and the drive works after ({})", seen[0]));
    soil();
    refuses("Stopped. The wipe did not finish", stopping_job().format(&stick(), &[part("exfat", "", 0)], true));
    format(&stick(), "exfat", "");
    ok("Stop during a wipe says it did not finish, and the drive can be formatted again");
}

fn fake() {
    let caught = |name: &str, result: Result<u64>| {
        let Err(Fail(why)) = result else { panic!("a fake that {name} passed") };
        assert!(why.contains("fake or broken"), "{why}");
        // "… lost data after about 536.9 MB." with a non-breaking space
        let size = why.split("about ").nth(1).unwrap().split_once("\u{a0}MB").expect(&why).0;
        assert!(size.parse::<f64>().unwrap() < 1100.0, "caught too late: {why}");
        ok(&format!("a fake that {name} is caught: {why}"));
    };
    // 300 MB that claims 3 GB and wraps around: late writes land on the oldest data
    sh("modprobe scsi_debug dev_size_mb=300 virtual_gb=3 removable=1; sleep 2; udevadm settle -t 10; sleep 1");
    let d = drives().unwrap().into_iter().find(|d| d.name.contains("scsi_debug")).unwrap();
    format(&d, "exfat", "");
    caught("wraps around", job().test(&d));
    // the same size, but everything past 300 MB vanishes without an error
    sh(&format!(
        "printf '0 600000 linear {} 0\\n600000 5400000 zero\\n' | dmsetup create fake
         mkfs.exfat /dev/mapper/fake; udevadm trigger; udevadm settle -t 10; sleep 1",
        stick().dev
    ));
    let dev = fs::canonicalize("/dev/mapper/fake").unwrap().display().to_string();
    let mapped = |o: &str| objects().unwrap()[o].get(BLOCK).and_then(device).as_deref() == Some(&dev);
    let volume = objects().unwrap().into_keys().find(|o| mapped(o)).unwrap();
    let d = Drive { size: 5_400_000 * 512, ..Drive::default() };
    caught("drops data", job().test_volume(&d, &volume));
}

fn refusals() {
    let pc = Path::new("/run/pc");
    let exfat = || [part("exfat", "", 0)];
    format(&stick(), "ext4", "");
    let folder = mount_stick();
    fill(&folder);
    let want = sums(&folder);
    refuses("on the USB drive itself", job().copy(&stick(), &folder));
    ok("copying onto the drive itself");
    sh("mount -t tmpfs -o size=50M small /run/m");
    refuses("Not enough space", job().copy(&stick(), Path::new("/run/m")));
    ok("PC without enough space");
    sh("umount /run/m; mount -t tmpfs -o nr_inodes=4 few /run/m");
    refuses("nothing was erased", job().copy(&stick(), Path::new("/run/m")));
    ok("a file that fails to copy");
    let mut j = stopping_job();
    refuses("Stopped", j.copy(&stick(), pc));
    refuses("Stopped", j.format(&stick(), &exfat(), false));
    assert!(sh("pgrep -r D,R,S,T -c rsync || true") == "0", "rsync should be gone");
    ok("Stop pressed during the copy");
    let held = File::open(folder.join("big.bin")).unwrap();
    refuses("busy", job().format(&stick(), &exfat(), false));
    ok("drive in use by another program");
    refuses("busy", job().eject(&stick()));
    drop(held);
    ok("ejecting a drive in use");
    assert_eq!(sums(&folder), want);
    unmount_stick();
    let old = stick();
    let dev = old.dev.trim_start_matches("/dev/");
    let place = fs::canonicalize(format!("/sys/block/{dev}/device")).unwrap();
    let is_host = |p: &&str| p.strip_prefix("host").is_some_and(|n| n.parse::<u32>().is_ok());
    let host = place.to_str().unwrap().split('/').find(is_host).unwrap();
    sh(&format!(
        "echo 1 > /sys/block/{dev}/device/delete; udevadm settle -t 5; sleep 1
         echo '- - -' > /sys/class/scsi_host/{host}/scan; sleep 2; udevadm settle -t 5; sleep 1"
    ));
    assert_eq!(stick().dev, old.dev, "the test should bring it back under the same name");
    refuses("unplugged or swapped", job().format(&old, &exfat(), false));
    assert_eq!(sums(&mount_stick()), want);
    ok("drive re-plugged since it was picked; files still identical after all of this");
    let (d, mut j) = (stick(), stopping_job());
    j.format(&d, &exfat(), false).unwrap();
    refuses("The drive is erased", j.test(&d));
    assert!(stick().mounts.is_empty() && is_empty(&mount_stick()), "test files must not stay behind");
    ok("Stop pressed during the capacity test");
}

fn partitions() {
    let layout = [part("exfat", "Windows", 200_000_000), part("vfat", "Radio", 150_000_000), part("ext4", "Linux", 0)];
    job().format(&stick(), &layout, false).unwrap();
    let mut end = 0;
    let objs = objects().unwrap();
    let on_stick = |p: &&std::collections::HashMap<String, _>| {
        p.get(PART).is_some_and(|p| text(p, "Table") == Some(&stick().path))
    };
    let made: Vec<_> = objs.values().filter(on_stick).collect();
    assert_eq!(made.len(), 3);
    for (object, want) in made.iter().zip(&layout) {
        let (place, block) = (&object[PART], &object[BLOCK]);
        assert_eq!(text(block, "IdType"), Some(want.fs));
        assert_eq!(text(block, "IdLabel").unwrap().to_lowercase(), want.label.to_lowercase());
        let (offset, size): (u64, u64) = (prop(place, "Offset").unwrap(), prop(place, "Size").unwrap());
        assert!(offset % MIB == 0 && offset >= end, "misaligned or overlapping");
        assert!(want.size == 0 || size.abs_diff(want.size) < 2 * MIB, "{size} instead of {}", want.size);
        end = offset + size;
    }
    assert!(stick().size - end < 3 * MIB, "the last partition should reach the end");
    ok("three partitions with the right formats, names and sizes, no overlap, no wasted space");
    for v in stick().volumes {
        let folder = mount(&v.path, Options::new()).unwrap();
        fs::write(folder.join(format!("{}.txt", v.label)), "x").unwrap();
        unmount(&v.path).unwrap();
    }
    let dest = job().copy(&stick(), Path::new("/run/pc")).unwrap();
    let found = sh(&format!("cd '{}' && find . -type f | tr A-Z a-z | sed 's|.*/||' | sort", dest.display()));
    assert_eq!(found, "linux.txt\nradio.txt\nwindows.txt");
    assert_eq!(fs::read_dir(&dest).unwrap().count(), 3, "one folder for each partition");
    ok("copying takes the files from all of them");
    for v in stick().volumes {
        mount(&v.path, Options::new()).unwrap();
    }
    format(&stick(), "exfat", "");
    assert!(stick().volumes.len() == 1 && stick().lost.is_empty());
    ok("three mounted partitions go back to one");
    job().format(&drive("BIG"), &[part("exfat", "A", 1_000_000_000_000), part("ext4", "B", 0)], false).unwrap();
    assert_eq!(drive("BIG").volumes.iter().map(|v| v.label.as_str()).collect::<Vec<_>>(), ["A", "B"]);
    ok("a 3 TB drive splits past the 2 TB mark");
    let too_big = [part("exfat", "", 10_000_000_000), part("exfat", "", 0)];
    refuses("creating partition 1 of 2 failed", job().format(&stick(), &too_big, false));
    ok("a layout bigger than the drive fails with a clear message");
}

fn encrypted() {
    let encrypt = || {
        let options = Options::from([("encrypt.passphrase", "x".to_variant())]);
        call(&stick().path, BLOCK, "Format", ("ext4", options)).unwrap();
    };
    encrypt();
    assert!(stick().volumes.len() == 1 && stick().lost.is_empty(), "{:?}", stick());
    fill(&mount_stick());
    format(&stick(), "exfat", "");
    assert!(stick().volumes[0].info.contains("exFAT"), "{:?}", stick());
    ok("an unlocked encrypted drive can be read and reformatted");
    encrypt();
    call(&stick().path, LUKS, "Lock", (Options::new(),)).unwrap();
    sleep(Duration::from_secs(1));
    assert!(!stick().lost.is_empty() && stick().volumes.is_empty(), "{:?}", stick());
    refuses("no readable files", job().copy(&stick(), Path::new("/run/pc")));
    format(&stick(), "exfat", "");
    ok("a locked one is reported as not copyable and can be reformatted");
}

fn big() {
    format(&drive("BIG"), "exfat", "BIG");
    let table = sh(&format!("udevadm settle; blkid -p -o export {}", drive("BIG").dev));
    assert!(table.contains("PTTYPE=gpt"), "{table}");
    ok("3 TB drive gets GPT");
    format(&stick(), "exfat", "");
    mount_stick();
    for serial in ["STICK", "BIG"] {
        // one is ejected, the other powered off
        let d = drive(serial);
        job().eject(&d).unwrap();
        wait_for("the drive to disappear", || !drives().unwrap().iter().any(|x| x.id == d.id));
    }
    assert!(!fs::read_to_string("/proc/mounts").unwrap().contains("/run/media"));
    ok("a mounted stick ejects and a USB disk powers off");
}

/// Runs the real window as a normal user on a display nobody sees.
fn window(user: u32) {
    format(&stick(), "exfat", "PHOTOS");
    fill(&mount_stick());
    let secret = stick().volumes[0].mounts[0].join("Fotky/léto/žluťoučký kůň.txt");
    assert_eq!(fs::read(&secret).unwrap(), b"ahoj");
    fs::write("/run/pc/before", sums(&stick().volumes[0].mounts[0])).unwrap();
    sh(&format!("mkdir /run/user; chown -R {user}:{user} /run/pc /run/user; chmod 700 /run/user"));
    let as_user = |program: &Path| {
        let mut cmd = Command::new(program);
        cmd.uid(user).gid(user).env("XDG_RUNTIME_DIR", "/run/user").env("HOME", "/run/user");
        cmd.env("GDK_BACKEND", "broadway").env("BROADWAY_DISPLAY", ":5").env("GSETTINGS_BACKEND", "memory");
        cmd
    };
    let log = File::create("/run/user/broadway.log").unwrap();
    let mut display = as_user(Path::new("/usr/bin/gtk4-broadwayd"));
    display.arg(":5").stdout(log.try_clone().unwrap()).stderr(log).spawn().unwrap();
    wait_for("the hidden display", || Path::new("/run/user/broadway6.socket").exists());
    let status = as_user(&env::current_exe().unwrap()).arg("--gui").status().unwrap();
    assert!(status.success(), "the window test failed");
}
