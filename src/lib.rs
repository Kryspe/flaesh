//! Flæsh, a USB toolkit: copy a USB drive's files to this PC, test, wipe, partition and format it.
//!
//! This file finds the drives and does the work, `window` is what you see. udisks2 does the privileged part, so the
//! app itself needs no password.

pub mod window;

use adw::{gio, glib, prelude::*};
use glib::{Variant, format_size, variant::FromVariant};
use std::collections::{BTreeMap, HashMap};
use std::ffi::OsString;
use std::fs::{self, File};
use std::io::{self, BufReader, Read, Seek, SeekFrom, Write};
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::{ffi::OsStrExt, ffi::OsStringExt, fs::MetadataExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::atomic::{AtomicBool, Ordering::SeqCst};
use std::sync::mpsc::{self, RecvTimeoutError};
use std::sync::{Arc, LazyLock, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

pub const NAME: &str = "Flæsh";
pub const APP_ID: &str = "io.github.kryspe.Flaesh";

pub const UDISKS: &str = "org.freedesktop.UDisks2";
pub const BLOCK: &str = "org.freedesktop.UDisks2.Block";
pub const PART: &str = "org.freedesktop.UDisks2.Partition";
pub const LUKS: &str = "org.freedesktop.UDisks2.Encrypted";
const TABLE: &str = "org.freedesktop.UDisks2.PartitionTable";
const FS: &str = "org.freedesktop.UDisks2.Filesystem";
const DRIVE: &str = "org.freedesktop.UDisks2.Drive";
const JOB: &str = "org.freedesktop.UDisks2.Job";

pub const MIB: u64 = 1 << 20;
/// In MiB. FAT32 cannot hold files over 4 GiB, and early checks run once per file.
const TEST_FILE: u64 = 256;

pub struct Format {
    pub id: &'static str,
    pub name: &'static str,
    pub good_for: &'static str,
}

pub const FORMATS: [Format; 4] = [
    Format { id: "exfat", name: "exFAT", good_for: "Windows, Mac and Linux" },
    Format { id: "vfat", name: "FAT32", good_for: "old TVs and car radios, files up to 4 GB" },
    Format { id: "ntfs", name: "NTFS", good_for: "mainly Windows" },
    Format { id: "ext4", name: "ext4", good_for: "Linux only" },
];

pub static BUS: LazyLock<gio::DBusConnection> = LazyLock::new(|| {
    gio::bus_get_sync(gio::BusType::System, gio::Cancellable::NONE).expect("the system D-Bus should be running")
});

/// What went wrong, in words for the user.
#[derive(Debug)]
pub struct Fail(pub String);

impl<E: std::error::Error> From<E> for Fail {
    fn from(error: E) -> Self {
        Fail(error.to_string())
    }
}

pub type Result<T, E = Fail> = std::result::Result<T, E>;

fn fail<T>(message: impl Into<String>) -> Result<T> {
    Err(Fail(message.into()))
}

// --- drives ----------------------------------------------------------------------------------------------------------

type Props = HashMap<String, Variant>;
pub type Objects = BTreeMap<String, HashMap<String, Props>>;
pub type Options = HashMap<&'static str, Variant>;

/// `args` is a tuple, D-Bus wants one even for a single argument.
pub fn call(path: &str, iface: &str, method: &str, args: impl ToVariant) -> Result<Variant, glib::Error> {
    let flags = gio::DBusCallFlags::ALLOW_INTERACTIVE_AUTHORIZATION;
    let (args, no_limit) = (args.to_variant(), i32::MAX);
    BUS.call_sync(Some(UDISKS), path, iface, method, Some(&args), None, flags, no_limit, gio::Cancellable::NONE)
        .map_err(|mut e| {
            gio::DBusError::strip_remote_error(&mut e);
            e
        })
}

pub fn objects() -> Result<Objects, glib::Error> {
    let reply = call("/org/freedesktop/UDisks2", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects", ())?;
    let entries = reply.child_value(0);
    Ok(entries.iter().filter_map(|e| Some((e.child_value(0).str()?.to_owned(), e.child_value(1).get()?))).collect())
}

pub fn mount(volume: &str, options: Options) -> Result<PathBuf, glib::Error> {
    call(volume, FS, "Mount", (options,)).map(|reply| reply.child_value(0).str().unwrap_or_default().into())
}

pub fn unmount(volume: &str) -> Result<(), glib::Error> {
    call(volume, FS, "Unmount", (Options::new(),)).map(drop)
}

pub fn prop<T: FromVariant>(props: &Props, name: &str) -> Option<T> {
    props.get(name)?.get()
}

/// Strings and object paths.
pub fn text<'a>(props: &'a Props, name: &str) -> Option<&'a str> {
    props.get(name)?.str()
}

/// udisks sends paths as bytes with a zero at the end.
fn path(mut raw: Vec<u8>) -> PathBuf {
    while raw.last() == Some(&0) {
        raw.pop();
    }
    OsString::from_vec(raw).into()
}

pub fn device(block: &Props) -> Option<String> {
    Some(path(prop(block, "Device")?).to_string_lossy().into_owned())
}

/// `None` when the answer is incomplete, `[]` when there is nothing to mount.
fn mount_points(object: &HashMap<String, Props>) -> Option<Vec<PathBuf>> {
    let Some(fs) = object.get(FS) else { return Some(vec![]) };
    Some(prop::<Vec<Vec<u8>>>(fs, "MountPoints")?.into_iter().map(path).collect())
}

/// A file system whose files can be read.
#[derive(Clone, Debug)]
pub struct Volume {
    pub path: String,
    pub dev: String,
    pub label: String,
    pub info: String,
    pub mounts: Vec<PathBuf>,
}

/// One whole disk and everything on it: partitions plus unlocked encrypted volumes.
#[derive(Clone, Debug, Default)]
pub struct Drive {
    pub path: String,
    pub dev: String,
    pub name: String,
    pub size: u64,
    pub volumes: Vec<Volume>,
    /// Descriptions of what cannot be read here, so it cannot be copied either.
    pub lost: Vec<String>,
    /// Unlocked encrypted blocks.
    pub unlocked: Vec<String>,
    /// Everything mounted from this drive: its block and the folder.
    pub mounts: Vec<(String, PathBuf)>,
    /// The method that makes the drive safe to unplug.
    pub off: &'static str,
    /// The udisks drive, its serial, when the drive and the card were found, and the size. Changes whenever the stick
    /// or card is swapped, even if it gets the same /dev name.
    pub id: (String, String, u64, u64, u64),
}

impl Drive {
    /// What is on it, one line each.
    pub fn contents(&self) -> Vec<&str> {
        self.volumes.iter().map(|v| &v.info).chain(&self.lost).map(String::as_str).collect()
    }

    /// `None` when udisks left something out: a drive we do not fully understand is not offered.
    fn load(path: &str, objs: &Objects) -> Option<Drive> {
        let block = objs[path].get(BLOCK)?;
        let drive_path = text(block, "Drive")?;
        let drive = objs.get(drive_path)?.get(DRIVE)?;
        let size = prop(block, "Size")?;
        let table = |o: &HashMap<String, Props>| o.get(PART).and_then(|p| text(p, "Table")) == Some(path);
        let parts: Vec<&str> = objs.iter().filter(|(_, o)| table(o)).map(|(p, _)| p.as_str()).collect();
        // unlocked volume -> the encrypted block it lives on
        let inner: BTreeMap<&str, &str> = objs
            .iter()
            .filter_map(|(p, o)| Some((p.as_str(), text(o.get(BLOCK)?, "CryptoBackingDevice")?)))
            .filter(|(_, on)| *on == path || parts.contains(on))
            .collect();

        let (mut volumes, mut lost) = (vec![], vec![]);
        let outer = if parts.is_empty() { &[path][..] } else { &parts };
        for &p in outer.iter().chain(inner.keys()) {
            let b = objs[p].get(BLOCK)?;
            let container = objs[p].get(PART).is_some_and(|part| prop(part, "IsContainer") == Some(true));
            if container || inner.values().any(|&on| on == p) {
                continue; // its content is listed as a volume of its own
            }
            let dev = device(b)?.trim_start_matches("/dev/").to_owned();
            let (kind, usage, label) = (text(b, "IdType")?, text(b, "IdUsage")?, text(b, "IdLabel")?);
            let kind = FORMATS.iter().find(|f| f.id == kind).map_or(kind, |f| f.name);
            let kind = if kind.is_empty() { "unknown" } else { kind };
            let quoted = if label.is_empty() { String::new() } else { format!(" “{label}”") };
            let info = format!("{dev}: {kind}{quoted}, {}", format_size(prop(b, "Size")?));
            if usage == "filesystem" && objs[p].contains_key(FS) {
                let mounts = mount_points(&objs[p])?;
                volumes.push(Volume { path: p.to_owned(), dev, label: label.to_owned(), info, mounts });
            } else if !parts.is_empty() || !usage.is_empty() {
                lost.push(info);
            }
        }
        // A whole-disk file system can be mounted even when the disk also has partitions (ISO sticks).
        let whole = if parts.is_empty() { vec![] } else { mount_points(&objs[path])? };
        let mounts = whole.into_iter().map(|m| (path.to_owned(), m));
        let mounts = mounts.chain(volumes.iter().flat_map(|v| v.mounts.iter().map(|m| (v.path.clone(), m.clone()))));
        let name = format!("{} {}", text(drive, "Vendor")?, text(drive, "Model")?).trim().to_owned();
        Some(Drive {
            path: path.to_owned(),
            dev: device(block)?,
            name: if name.is_empty() { "Drive".into() } else { name },
            size,
            mounts: mounts.collect(),
            volumes,
            lost,
            unlocked: inner.values().map(|&on| on.to_owned()).collect(),
            // powering off a card reader would take the reader away too
            off: if prop(drive, "Ejectable")? { "Eject" } else { "PowerOff" },
            id: (
                drive_path.to_owned(),
                text(drive, "Id")?.to_owned(),
                prop(drive, "TimeDetected")?,
                prop(drive, "TimeMediaDetected")?,
                size,
            ),
        })
    }
}

/// Removable drives only. Internal disks and anything the system runs from never get in.
pub fn drives() -> Result<Vec<Drive>, glib::Error> {
    let objs = objects()?;
    let candidate = |b: &Props| {
        text(b, "Drive").is_some_and(|d| d != "/")
            && prop(b, "HintSystem") == Some(false)
            && prop::<u64>(b, "Size").is_some_and(|size| size > 0)
            && device(b).is_some_and(|dev| !dev.starts_with("/dev/sr"))
    };
    let removable = |m: &Path| {
        let m = m.as_os_str().as_bytes();
        ["/run/media/", "/media/", "/mnt/"].iter().any(|place| m.starts_with(place.as_bytes()))
    };
    Ok(objs
        .iter()
        .filter(|(_, o)| !o.contains_key(PART) && o.get(BLOCK).is_some_and(candidate))
        .filter_map(|(path, _)| Drive::load(path, &objs))
        .filter(|d| d.mounts.iter().all(|(_, m)| removable(m)))
        .collect())
}

// --- work (runs in a thread) -----------------------------------------------------------------------------------------

/// Keeps the PC from falling asleep until the returned file is closed: a wipe can take hours. `None` without logind,
/// the work itself does not need it.
fn stay_awake() -> Option<OwnedFd> {
    let login = "org.freedesktop.login1";
    let args = ("sleep:idle", NAME, "Working on a drive", "block").to_variant();
    let (_, files) = BUS
        .call_with_unix_fd_list_sync(
            Some(login),
            "/org/freedesktop/login1",
            "org.freedesktop.login1.Manager",
            "Inhibit",
            Some(&args),
            None,
            gio::DBusCallFlags::NONE,
            -1,
            None::<&gio::UnixFDList>,
            gio::Cancellable::NONE,
        )
        .ok()?;
    files?.get(0).ok()
}

fn now() -> Duration {
    SystemTime::now().duration_since(UNIX_EPOCH).unwrap_or_default()
}

fn duration(seconds: f64) -> String {
    match (seconds / 60.0).round() as u64 {
        0 => "under a minute".into(),
        minutes @ 1..60 => format!("about {minutes} min"),
        minutes => format!("about {} h {} min", minutes / 60, minutes % 60),
    }
}

/// One MiB that looks random but is always the same for the same seed (SplitMix64).
fn test_data(seed: u64) -> Vec<u8> {
    let mut state = seed;
    let mut data = Vec::with_capacity(MIB as usize);
    for _ in 0..MIB / 8 {
        state = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut word = state;
        word = (word ^ (word >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        word = (word ^ (word >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        data.extend_from_slice(&(word ^ (word >> 31)).to_le_bytes());
    }
    data
}

/// Used and free bytes of the file system that holds `folder`.
fn usage(folder: &Path) -> Result<(u64, u64), glib::Error> {
    let (used, free) = ("filesystem::used", "filesystem::free");
    let info = gio::File::for_path(folder).query_filesystem_info(&format!("{used},{free}"), gio::Cancellable::NONE)?;
    Ok((info.attribute_uint64(used), info.attribute_uint64(free)))
}

/// A partition to create.
#[derive(Clone)]
pub struct Part {
    pub fs: &'static str,
    pub label: String,
    /// In bytes. Ignored for the last partition, it takes what is left.
    pub size: u64,
}

/// The Stop button, shared between the window and the thread that does the work.
#[derive(Default)]
pub struct Stop {
    pressed: AtomicBool,
    rsync: Mutex<Option<Child>>,
}

impl Stop {
    pub fn press(&self) {
        self.pressed.store(true, SeqCst);
        if let Some(rsync) = self.rsync.lock().unwrap().as_mut() {
            let _ = rsync.kill(); // it may have just ended by itself
        }
    }

    fn pressed(&self) -> bool {
        self.pressed.load(SeqCst)
    }
}

/// Gets a message and how much is done, 0 to 1, when that is known.
type Report = Box<dyn Fn(&str, Option<f64>) + Send>;

pub struct Job {
    stop: Arc<Stop>,
    report: Report,
    pub dest: Option<PathBuf>,
    pub copied: bool,
    erased: bool,
    reported: Option<Instant>,
}

impl Job {
    pub fn new(stop: Arc<Stop>, report: impl Fn(&str, Option<f64>) + Send + 'static) -> Job {
        Job { stop, report: Box::new(report), dest: None, copied: false, erased: false, reported: None }
    }

    fn state(&self) -> &'static str {
        if self.erased { "The drive is erased, format it before you use it." } else { "Nothing was erased." }
    }

    fn check(&self) -> Result<()> {
        if self.stop.pressed() { fail(format!("Stopped. {}", self.state())) } else { Ok(()) }
    }

    /// `started` is in seconds since 1970, that is what udisks gives us.
    fn progress(&mut self, what: &str, part: f64, started: f64) {
        if part > 0.0 && self.reported.is_none_or(|last| last.elapsed() > Duration::from_millis(500)) {
            self.reported = Some(Instant::now());
            let left = (now().as_secs_f64() - started) * (1.0 - part) / part;
            (self.report)(&format!("{what} {:.0}%, {} left", part * 100.0, duration(left)), Some(part));
        }
    }

    /// Copy every volume into a new folder. Fails unless every file made it: a format may follow.
    pub fn copy(&mut self, d: &Drive, base: &Path) -> Result<PathBuf> {
        let Some(first) = d.volumes.first() else { return fail("There are no readable files on this drive.") };
        let target_disk = fs::metadata(base)?.dev();
        for (_, m) in &d.mounts {
            if fs::metadata(m)?.dev() == target_disk {
                return fail("That folder is on the USB drive itself. Pick one on this PC.");
            }
        }
        let name = if first.label.is_empty() { &d.name } else { &first.label }.replace(['/', '\0'], "_");
        let time = glib::DateTime::now_local()?.format("%Y-%m-%d %H-%M-%S")?;
        let dest = base.join(format!("{name} {time}"));
        fs::create_dir(&dest)?;
        self.dest = Some(dest.clone());
        for v in &d.volumes {
            self.check()?;
            let target = if d.volumes.len() == 1 { dest.clone() } else { dest.join(&v.dev) };
            if let Some(source) = v.mounts.first() {
                self.copy_volume(v, source, &target, base)?;
            } else {
                let source = mount(&v.path, Options::from([("options", "ro".to_variant())]))?;
                let result = self.copy_volume(v, &source, &target, base);
                let unmounted = unmount(&v.path);
                result?;
                unmounted?;
            }
        }
        (self.report)("Finishing the copy…", None);
        // SAFETY: sync takes nothing and cannot fail
        unsafe { libc::sync() };
        self.copied = true;
        Ok(dest)
    }

    fn copy_volume(&mut self, v: &Volume, source: &Path, target: &Path, base: &Path) -> Result<()> {
        let (used, _) = usage(source)?;
        let (_, free) = usage(base)?;
        if used > free {
            let (used, free) = (format_size(used), format_size(free));
            return fail(format!("Not enough space: {} holds {used}, this PC has {free} free.", v.dev));
        }
        let (output, input) = io::pipe()?;
        let rsync = Command::new("rsync")
            // lost+found is root-only and would fail every ext4 copy
            .args(["-rlt", "--no-inc-recursive", "--info=progress2", "--outbuf=N", "--exclude=/lost+found"])
            .args([source.join(""), target.join("")]) // with a slash at the end, rsync copies what is inside
            .stdout(input.try_clone()?)
            .stderr(input)
            .spawn()
            .map_err(|e| Fail(format!("Could not start rsync: {e}")))?;
        *self.stop.rsync.lock().unwrap() = Some(rsync);
        if self.stop.pressed() {
            self.stop.press(); // it was pressed before there was an rsync to stop
        }
        let (mut line, mut errors) = (vec![], vec![]);
        // progress lines end with \r, errors with \n
        for byte in BufReader::new(output).bytes().chain([Ok(b'\n')]) {
            let byte = byte?;
            if byte != b'\r' && byte != b'\n' {
                line.push(byte);
                continue;
            }
            let message = String::from_utf8_lossy(&line).trim().to_owned();
            line.clear();
            if let Some(percent) = message.split_whitespace().find_map(|w| w.strip_suffix('%')?.parse::<u8>().ok()) {
                (self.report)(&format!("Copying {}… {percent} %", v.dev), Some(f64::from(percent) / 100.0));
            } else if !message.is_empty() {
                errors.push(message);
            }
        }
        let rsync = self.stop.rsync.lock().unwrap().take();
        if !rsync.expect("only this function takes it").wait()?.success() {
            self.check()?;
            errors.truncate(3);
            return fail(format!("Some files could not be copied, so nothing was erased.\n{}", errors.join("\n")));
        }
        Ok(())
    }

    /// Unmount and lock everything on the drive, after checking that it is still the same drive.
    fn release(&self, d: &Drive) -> Result<Drive> {
        let Some(now) = drives()?.into_iter().find(|x| x.id == d.id) else {
            return fail(format!("The drive was unplugged or swapped. {} Pick it again.", self.state()));
        };
        for (volume, _) in &now.mounts {
            unmount(volume)?;
        }
        for encrypted in &now.unlocked {
            call(encrypted, LUKS, "Lock", (Options::new(),))?;
        }
        Ok(now)
    }

    pub fn eject(&self, d: &Drive) -> Result<()> {
        self.release(d)?;
        let _ = call(&d.id.0, DRIVE, d.off, (Options::new(),)); // many sticks cannot do it, unmounted is already safe
        Ok(())
    }

    /// Erases the whole drive and creates `parts` in order.
    pub fn format(&mut self, d: &Drive, parts: &[Part], wipe: bool) -> Result<()> {
        self.check()?;
        (self.report)("Formatting… do not unplug the drive", None);
        self.release(d)?;
        // MBR is what TVs, radios and old Windows read, but it ends at 2 TiB
        let table = if d.size < 2 << 40 { "dos" } else { "gpt" };
        // never pass "tear-down" here: udisks then asks for the password, as it might have to edit /etc/fstab
        if wipe {
            self.wipe(d, table)?;
        } else {
            call(&d.path, BLOCK, "Format", (table, Options::new()))?;
        }
        self.erased = true;
        let mut start = MIB;
        for (i, part) in parts.iter().enumerate() {
            let size = if i + 1 == parts.len() { 0 } else { part.size / MIB * MIB };
            let options = Options::from([
                ("label", part.label.to_variant()),
                ("update-partition-type", true.to_variant()),
                ("take-ownership", true.to_variant()),
            ]);
            let args = (start, size, "", "", Options::new(), part.fs, options);
            let made = call(&d.path, TABLE, "CreatePartitionAndFormat", args).map_err(|e| {
                let (number, all) = (i + 1, parts.len());
                Fail(format!("The drive is erased, but creating partition {number} of {all} failed. Try again.\n{e}"))
            })?;
            if i + 1 < parts.len() {
                start = end_of(made.child_value(0).str().unwrap_or_default())?.div_ceil(MIB) * MIB;
            }
        }
        Ok(())
    }

    /// Overwrite the whole drive with zeros, then write an empty partition table.
    fn wipe(&mut self, d: &Drive, table: &str) -> Result<()> {
        let (done, wait) = mpsc::channel();
        let result = thread::scope(|threads| {
            threads.spawn(move || {
                let _ =
                    done.send(call(&d.path, BLOCK, "Format", (table, Options::from([("erase", "zero".to_variant())]))));
            });
            loop {
                match wait.recv_timeout(Duration::from_secs(1)) {
                    Ok(result) => return Ok(result),
                    Err(RecvTimeoutError::Timeout) => self.watch_wipe(d)?,
                    Err(RecvTimeoutError::Disconnected) => return fail("The wipe ended unexpectedly."),
                }
            }
        })?;
        if let Err(e) = result {
            let stopped = if self.stop.pressed() { "Stopped. " } else { "" };
            return fail(format!(
                "{stopped}The wipe did not finish, so old files may still be recoverable. \
                 Format the drive before you use it again.\n{e}"
            ));
        }
        (self.report)("Formatting… do not unplug the drive", None);
        Ok(())
    }

    /// Reports how far the wipe is, or cancels it when Stop was pressed.
    fn watch_wipe(&mut self, d: &Drive) -> Result<()> {
        for (path, object) in objects()? {
            let Some(job) = object.get(JOB) else { continue };
            let ours = job.get("Objects").is_some_and(|all| all.iter().any(|o| o.str() == Some(&d.path)));
            if !ours || text(job, "Operation") != Some("format-erase") {
                continue;
            }
            if self.stop.pressed() {
                let _ = call(&path, JOB, "Cancel", (Options::new(),)); // it may have just ended by itself
            } else if let (Some(part), Some(started)) = (prop(job, "Progress"), prop::<u64>(job, "StartTime")) {
                self.progress("Wiping…", part, started as f64 / 1e6);
            }
        }
        Ok(())
    }

    /// Fill the freshly formatted drive with known data and read it back. Returns how many bytes were tested.
    ///
    /// A fake drive claims more than it has: what goes past its real size is dropped or lands on older data. Earlier
    /// data is spot-checked after every file, so a fake "2 TB" stick is caught soon after its real size.
    pub fn test(&mut self, d: &Drive) -> Result<u64> {
        let now = self.release(d)?;
        let Some(volume) = now.volumes.first() else { return fail("The drive has nothing to test on.") };
        self.test_volume(d, &volume.path)
    }

    pub fn test_volume(&mut self, d: &Drive, volume: &str) -> Result<u64> {
        let mut folder = test_folder(volume)?;
        let mut written = 0;
        let outcome = self.fill(volume, &mut folder, &mut written);
        let gone = || !drives().is_ok_and(|all| all.iter().any(|x| x.id == d.id));
        let problem = match outcome {
            Ok(problem) => Ok(problem),
            Err(_) if self.stop.pressed() => Err(format!("Stopped. {}", self.state())),
            Err(_) if gone() => {
                Err("The drive disconnected during the test. If you did not unplug it, it is faulty.".into())
            }
            Err(e) => Ok(Some(format!("failed after about {} ({})", format_size(written * MIB), e.0))),
        };
        // whatever happened, no test files stay behind; on a dead drive neither works
        let _ = fs::remove_dir_all(&folder);
        let _ = unmount(volume);
        match problem.map_err(Fail)? {
            None => Ok(written * MIB),
            Some(problem) => fail(format!(
                "This drive is fake or broken. It claims {}, but {problem}. Do not keep anything on it.",
                format_size(d.size)
            )),
        }
    }

    /// Returns what is wrong with the drive, if anything. `written` is in MiB, `folder` follows the drive's mounts.
    fn fill(&mut self, volume: &str, folder: &mut PathBuf, written: &mut u64) -> Result<Option<String>> {
        fs::create_dir(&*folder)?;
        let seed = now().as_nanos() as u64;
        // the last 2 % stay free for the file system's own tables
        let total = usage(folder)?.1 / 100 * 98 / MIB;
        let started = now().as_secs_f64();
        while *written < total {
            let new = *written..total.min(*written + TEST_FILE);
            let mut file = File::create(folder.join((new.start / TEST_FILE).to_string()))?;
            for n in new.clone() {
                self.check()?;
                file.write_all(&test_data(seed.wrapping_add(n)))?;
                self.progress("Testing 1 of 2, writing…", n as f64 / total as f64, started);
            }
            file.sync_all()?;
            // SAFETY: the file is open. Its data has to come from the drive later, not from RAM.
            unsafe { libc::posix_fadvise(file.as_raw_fd(), 0, 0, libc::POSIX_FADV_DONTNEED) };
            *written = new.end;
            let any = |from: u64| glib::random_int_range(from as i32, new.end as i32) as u64;
            let oldest = 0..new.end.min(4);
            let sample = oldest.chain((0..8).map(|_| any(0))).chain((0..4).map(|_| any(new.start)));
            for n in sample {
                if !self.good(folder, seed, n)? {
                    return Ok(Some(format!("lost data after about {}", format_size(*written * MIB))));
                }
            }
        }
        unmount(volume)?; // nothing may come from RAM in the final read
        *folder = test_folder(volume)?;
        let started = now().as_secs_f64();
        for n in 0..total {
            if !self.good(folder, seed, n)? {
                return Ok(Some("part of the data came back wrong".into()));
            }
            self.progress("Testing 2 of 2, reading back…", n as f64 / total as f64, started);
        }
        Ok(None)
    }

    /// Whether the `n`-th MiB of test data is still what was written.
    fn good(&self, folder: &Path, seed: u64, n: u64) -> Result<bool> {
        self.check()?;
        let mut file = File::open(folder.join((n / TEST_FILE).to_string()))?;
        file.seek(SeekFrom::Start(n % TEST_FILE * MIB))?;
        let mut data = Vec::with_capacity(MIB as usize);
        file.take(MIB).read_to_end(&mut data)?;
        Ok(data == test_data(seed.wrapping_add(n)))
    }
}

/// Mounts the volume and says where the test files go.
fn test_folder(volume: &str) -> Result<PathBuf> {
    Ok(mount(volume, Options::new())?.join("capacity-test"))
}

/// Where a partition ends, in bytes.
fn end_of(partition: &str) -> Result<u64> {
    let objs = objects()?;
    let part = objs.get(partition).and_then(|o| o.get(PART));
    let end = part.and_then(|p| Some(prop::<u64>(p, "Offset")? + prop::<u64>(p, "Size")?));
    end.ok_or_else(|| Fail("The drive is erased, but it disappeared before the next partition was made.".into()))
}
