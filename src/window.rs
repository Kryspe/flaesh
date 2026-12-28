//! The window. Everything here runs in the main thread, only `run_plan` and `eject` work in the job's thread.

use crate::{APP_ID, BUS, Drive, FORMATS, Fail, Format, Job, NAME, Part, Result, Stop, UDISKS, call, drives};
use adw::{gio, glib, gtk, prelude::*};
use glib::{format_size, markup_escape_text};
use std::cell::{Cell, RefCell};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::sync::Arc;
use std::{thread, time::Duration};

const GB: f64 = 1e9;
const SMALLEST: i64 = 100_000_000;
/// An MBR partition table holds 4 partitions.
const MOST: usize = 4;

thread_local!(static UI: Cell<Option<&'static Ui>> = const { Cell::new(None) });

/// Widgets may only be touched in the main thread, so the job sends it what to do with them.
fn on_ui(action: impl FnOnce(&'static Ui) + Send + 'static) {
    glib::idle_add_once(move || action(UI.get().expect("jobs are only started by the window")));
}

fn good_label(label: &str) -> bool {
    // shortcut: one label rule for every format, the strictest (FAT); split it when someone needs longer names
    label.len() <= 11 && label.bytes().all(|b| b.is_ascii_alphanumeric() || b" _-".contains(&b))
}

fn capitalized(text: &str) -> String {
    text[..1].to_uppercase() + &text[1..]
}

/// One partition to create. The last one has no size field, it takes what is left of the drive.
#[derive(Clone)]
pub struct PartitionRow {
    row: adw::PreferencesRow,
    pub entry: gtk::Entry,
    pub fs: gtk::DropDown,
    pub gb: gtk::SpinButton,
    unit: gtk::Label,
    pub remove: gtk::Button,
    pub hint: gtk::Label,
}

impl PartitionRow {
    fn new(ui: &'static Ui) -> Self {
        let names: Vec<&str> = ui.formats.iter().map(|f| f.name).collect();
        let entry = gtk::Entry::builder().placeholder_text("Name (optional)").max_length(11).width_chars(10);
        let entry = entry.hexpand(true).build();
        let fs = gtk::DropDown::from_strings(&names);
        let gb = gtk::SpinButton::with_range(SMALLEST as f64 / GB, 99999.0, 1.0);
        gb.set_digits(1);
        let unit = gtk::Label::new(Some("GB"));
        let remove = gtk::Button::builder().icon_name("user-trash-symbolic").tooltip_text("Remove this partition");
        let remove = remove.css_classes(["flat"]).build();
        entry.update_property(&[gtk::accessible::Property::Label("Partition name")]);
        fs.update_property(&[gtk::accessible::Property::Label("Format as")]);
        gb.update_property(&[gtk::accessible::Property::Label("Size in GB")]);
        let hint = gtk::Label::builder().xalign(0.0).wrap(true).build();

        let line = gtk::Box::builder().spacing(8).build();
        line.append(&entry);
        line.append(&fs);
        line.append(&gb);
        line.append(&unit);
        line.append(&remove);
        let content = gtk::Box::builder().orientation(gtk::Orientation::Vertical).spacing(6);
        let content = content.margin_top(10).margin_bottom(10).margin_start(12).margin_end(12).build();
        content.append(&line);
        content.append(&hint);
        let row = adw::PreferencesRow::builder().title("Partition").activatable(false).child(&content).build();

        entry.connect_changed(|_| ui.update());
        fs.connect_selected_notify(|_| ui.update());
        gb.connect_value_changed(|_| ui.update());
        let this = row.downgrade();
        remove.connect_clicked(move |_| ui.remove_partition(this.upgrade().as_ref()));
        PartitionRow { row, entry, fs, gb, unit, remove, hint }
    }

    fn format(&self, ui: &Ui) -> &'static Format {
        ui.formats[self.fs.selected() as usize]
    }

    fn size(&self) -> i64 {
        (self.gb.value() * GB).round() as i64
    }

    /// Returns whether this partition can be created.
    fn show_state(&self, ui: &Ui, last: bool, alone: bool, left: Option<i64>) -> bool {
        self.gb.set_visible(!last);
        self.unit.set_visible(!last);
        self.remove.set_visible(!alone);
        let good_name = good_label(&self.entry.text());
        let fits = !last || left.is_none_or(|left| left >= SMALLEST);
        let size =
            left.filter(|_| last && fits).map_or(String::new(), |left| format!(", {}", format_size(left as u64)));
        self.hint.set_text(&if !good_name {
            "For the name use plain letters, digits, spaces, - and _".into()
        } else if !fits {
            "The partitions do not fit on this drive".into()
        } else {
            format!("For {}{size}", self.format(ui).good_for)
        });
        self.hint.set_css_classes(&["caption", if good_name && fits { "dim-label" } else { "error" }]);
        good_name && fits
    }
}

/// Everything one press of the button does.
#[derive(Clone)]
struct Plan {
    drive: Rc<Drive>,
    copy_to: Option<PathBuf>,
    /// Empty when nothing gets formatted.
    parts: Vec<Part>,
    wipe: bool,
    test: bool,
}

/// The one window of the app. It lives until the app ends, so `&'static` spares every callback a counted reference.
pub struct Ui {
    pub window: adw::ApplicationWindow,
    list: adw::PreferencesGroup,
    pub rows: RefCell<Vec<adw::ActionRow>>,
    /// Never shown, it makes even a single drive a radio button, which cannot be unticked.
    group: gtk::CheckButton,
    pub copy_row: adw::ExpanderRow,
    folder_row: adw::ActionRow,
    pub format_row: adw::ExpanderRow,
    pub wipe_row: adw::SwitchRow,
    pub test_row: adw::SwitchRow,
    pub layout: adw::PreferencesGroup,
    pub add_button: gtk::Button,
    pub parts: RefCell<Vec<PartitionRow>>,
    form: gtk::Box,
    bar: gtk::ProgressBar,
    pub status: gtk::Label,
    pub button: gtk::Button,
    formats: Vec<&'static Format>,
    pub folder: RefCell<PathBuf>,
    selected: RefCell<Option<Rc<Drive>>>,
    /// Set while a job runs.
    job: RefCell<Option<Arc<Stop>>>,
    refresh_pending: Cell<bool>,
}

impl Ui {
    pub fn new(app: &adw::Application) -> &'static Ui {
        let can_format = |f: &&'static Format| {
            call("/org/freedesktop/UDisks2/Manager", &format!("{UDISKS}.Manager"), "CanFormat", (f.id,))
                .is_ok_and(|reply| reply.child_value(0).child_value(0).get() == Some(true))
        };
        let folder = glib::user_special_dir(glib::UserDirectory::Downloads).unwrap_or_else(glib::home_dir);

        let list = adw::PreferencesGroup::builder().title("Drive").build();
        let copy_row = adw::ExpanderRow::builder().title("Copy files to this PC").show_enable_switch(true);
        let copy_row = copy_row.enable_expansion(false).build();
        let folder_row = adw::ActionRow::builder().title("Save to").activatable(true).build();
        folder_row.add_suffix(&gtk::Image::from_icon_name("folder-open-symbolic"));
        copy_row.add_row(&folder_row);

        let format_row = adw::ExpanderRow::builder().title("Format").subtitle("Erases everything on the drive");
        let format_row = format_row.show_enable_switch(true).enable_expansion(true).expanded(true).build();
        let switch = |title, subtitle| adw::SwitchRow::builder().title(title).subtitle(subtitle).build();
        let wipe_row = switch("Wipe completely", "Overwrites the whole drive with zeros, can take hours");
        let test_row = switch("Test for fake capacity", "Fills the drive and reads it back, can take hours");
        format_row.add_row(&wipe_row);
        format_row.add_row(&test_row);
        let actions = adw::PreferencesGroup::builder().title("What to do").build();
        actions.add(&copy_row);
        actions.add(&format_row);

        let add_button = gtk::Button::builder().icon_name("list-add-symbolic").tooltip_text("Add a partition");
        let add_button = add_button.css_classes(["flat"]).build();
        let layout = adw::PreferencesGroup::builder().title("Partitions").header_suffix(&add_button).build();

        let bar = gtk::ProgressBar::builder().visible(false).build();
        let status = gtk::Label::builder().wrap(true).max_width_chars(50).visible(false);
        let status = status.accessible_role(gtk::AccessibleRole::Status).build();
        let button = gtk::Button::builder().halign(gtk::Align::Center).build();

        let form = gtk::Box::builder().orientation(gtk::Orientation::Vertical).spacing(24).build();
        form.append(&list);
        form.append(&actions);
        form.append(&layout);
        // small screens scroll, everyone else sees it all
        let scroller = gtk::ScrolledWindow::builder().child(&form).hscrollbar_policy(gtk::PolicyType::Never);
        let scroller = scroller.propagate_natural_height(true).max_content_height(640).build();
        let content = gtk::Box::builder().orientation(gtk::Orientation::Vertical).spacing(18).width_request(470);
        let content = content.margin_top(12).margin_bottom(24).margin_start(24).margin_end(24).build();
        content.append(&scroller);
        content.append(&bar);
        content.append(&status);
        content.append(&button);
        let view = adw::ToolbarView::builder().content(&content).build();
        view.add_top_bar(&adw::HeaderBar::new());
        // niri floats windows that cannot be resized
        let window = adw::ApplicationWindow::builder().application(app).title(NAME).resizable(false);
        let window = window.default_width(520).content(&view).build();

        let ui: &'static Ui = Box::leak(Box::new(Ui {
            window,
            list,
            rows: RefCell::default(),
            group: gtk::CheckButton::new(),
            copy_row,
            folder_row,
            format_row,
            wipe_row,
            test_row,
            layout,
            add_button,
            parts: RefCell::default(),
            form,
            bar,
            status,
            button,
            formats: FORMATS.iter().filter(can_format).collect(),
            folder: RefCell::default(),
            selected: RefCell::default(),
            job: RefCell::default(),
            refresh_pending: Cell::new(false),
        }));
        UI.set(Some(ui));

        ui.save_to(folder);
        ui.folder_row.connect_activated(|_| ui.pick_folder());
        ui.add_button.connect_clicked(|_| ui.add_partition());
        ui.button.connect_clicked(|_| ui.clicked());
        ui.copy_row.connect_enable_expansion_notify(|_| ui.update());
        ui.format_row.connect_enable_expansion_notify(|_| ui.update());
        ui.wipe_row.connect_active_notify(|_| ui.update());
        ui.test_row.connect_active_notify(|_| ui.update());
        ui.window.connect_close_request(|_| ui.closing());
        let all = gio::DBusSignalFlags::NONE;
        let changes = BUS.subscribe_to_signal(Some(UDISKS), None, None, None, None, all, |_| ui.drives_changed());
        std::mem::forget(changes); // dropping it would end the subscription

        ui.refresh();
        if ui.formats.is_empty() {
            ui.format_row.set_enable_expansion(false);
            ui.format_row.set_sensitive(false);
        } else {
            ui.add_partition();
        }
        ui
    }

    /// One plug-in fires dozens of signals, so wait for them to settle.
    fn drives_changed(&'static self) {
        if !self.refresh_pending.replace(true) {
            glib::timeout_add_local_once(Duration::from_millis(400), || {
                self.refresh_pending.set(false);
                self.refresh();
            });
        }
    }

    fn refresh(&'static self) {
        if self.job.borrow().is_some() {
            return;
        }
        let (found, problem) = match drives() {
            Ok(found) => (found.into_iter().map(Rc::new).collect(), None),
            Err(e) => (vec![], Some(e.to_string())),
        };
        let before = self.selected.take();
        let same = found.iter().find(|d| before.as_ref().is_some_and(|b| b.id == d.id));
        let selected = same.or(if found.len() == 1 { found.first() } else { None }).cloned();
        self.selected.replace(selected.clone());

        for row in self.rows.take() {
            self.list.remove(&row);
        }
        let mut rows: Vec<_> =
            found.iter().map(|d| self.drive_row(d, selected.as_ref().is_some_and(|s| Rc::ptr_eq(s, d)))).collect();
        if rows.is_empty() {
            let (title, subtitle) = match problem {
                None => ("Plug in a USB drive or SD card", "It will show up here by itself".into()),
                Some(problem) => ("Cannot list the drives", problem),
            };
            rows.push(adw::ActionRow::builder().use_markup(false).title(title).subtitle(subtitle).build());
        }
        for row in &rows {
            self.list.add(row);
        }
        self.rows.replace(rows);
        self.update();
    }

    fn drive_row(&'static self, d: &Rc<Drive>, selected: bool) -> adw::ActionRow {
        let contents = d.contents().join("\n");
        let contents = if contents.is_empty() { format!("{}: empty", d.dev) } else { contents };
        let title = format!("{}, {}", d.name, format_size(d.size));
        let row = adw::ActionRow::builder().use_markup(false).title(title).subtitle(contents).build();

        let check = gtk::CheckButton::builder().active(selected).group(&self.group).valign(gtk::Align::Center).build();
        let drive = d.clone();
        check.connect_toggled(move |check| {
            if check.is_active() {
                self.selected.replace(Some(drive.clone()));
                self.update();
            }
        });
        row.add_prefix(&check);
        row.set_activatable_widget(Some(&check));

        let eject = gtk::Button::builder().icon_name("media-eject-symbolic").tooltip_text("Unplug safely");
        let eject = eject.valign(gtk::Align::Center).css_classes(["flat"]).build();
        eject.update_property(&[gtk::accessible::Property::Label(&format!("Unplug {} safely", d.name))]);
        let drive = d.clone();
        eject.connect_clicked(move |_| {
            let drive = Drive::clone(&drive);
            self.start(move |job| {
                on_ui(|ui| ui.button.set_sensitive(false));
                job.eject(&drive)?;
                Ok(markup_escape_text(&format!("You can unplug {}.", drive.name)).into())
            });
        });
        row.add_suffix(&eject);
        row
    }

    /// What remains for the last partition, `None` without a drive.
    fn left(&self) -> Option<i64> {
        let parts = self.parts.borrow();
        let taken: i64 = parts.iter().rev().skip(1).map(PartitionRow::size).sum();
        self.selected.borrow().as_ref().map(|d| d.size as i64 - taken)
    }

    fn add_partition(&'static self) {
        let last = self.parts.borrow().last().cloned();
        if let (Some(last), Some(left)) = (last, self.left()) {
            last.gb.set_value((left / 2).max(SMALLEST) as f64 / GB);
        }
        let new = PartitionRow::new(self);
        self.layout.add(&new.row);
        self.parts.borrow_mut().push(new);
        self.update();
    }

    fn remove_partition(&self, row: Option<&adw::PreferencesRow>) {
        let Some(row) = row else { return };
        self.parts.borrow_mut().retain(|part| part.row != *row);
        self.layout.remove(row);
        self.update();
    }

    fn update(&self) {
        let (copy, format) = (self.copy_row.enables_expansion(), self.format_row.enables_expansion());
        let (working, chosen) = (self.job.borrow().is_some(), self.selected.borrow().is_some());
        let (parts, left) = (self.parts.borrow().clone(), self.left());
        let several = parts.len() > 1;
        let mut layout_ok = true;
        for (i, part) in parts.iter().enumerate() {
            layout_ok &= part.show_state(self, i + 1 == parts.len(), !several, left);
        }
        self.layout.set_visible(format);
        self.layout.set_description(several.then_some("TVs, radios and Windows before 2017 only see the first one"));
        self.add_button.set_sensitive(chosen && parts.len() < MOST);
        self.form.set_sensitive(!working);

        let steps = [
            (copy, "copy"),
            (format && self.test_row.is_active(), "test"),
            (format && self.wipe_row.is_active(), "wipe"),
            (format, "format"),
        ];
        let steps: Vec<&str> = steps.iter().filter(|(on, _)| *on).map(|(_, step)| *step).collect();
        self.button.set_label(&match steps.split_last() {
            _ if working => "Stop".into(),
            None => "Format".into(),
            Some((only, [])) => capitalized(only),
            Some((last, before)) => capitalized(&format!("{} and {last}", before.join(", "))),
        });
        self.button.set_css_classes(match (working, format) {
            (true, _) => &["pill"],
            (_, true) => &["pill", "destructive-action"],
            (_, false) => &["pill", "suggested-action"],
        });
        self.button.set_sensitive(working || chosen && (copy || format) && (layout_ok || !format));
    }

    fn save_to(&self, folder: PathBuf) {
        self.folder_row.set_subtitle(&markup_escape_text(&folder.to_string_lossy()));
        self.folder.replace(folder);
    }

    fn pick_folder(&'static self) {
        let now = gio::File::for_path(&*self.folder.borrow());
        let dialog = gtk::FileDialog::builder().title("Save files to").initial_folder(&now).build();
        dialog.select_folder(Some(&self.window), gio::Cancellable::NONE, |chosen| {
            // an error means it was cancelled
            if let Some(folder) = chosen.ok().and_then(|f| f.path()) {
                self.save_to(folder);
            }
        });
    }

    fn clicked(&'static self) {
        if let Some(job) = &*self.job.borrow() {
            self.button.set_sensitive(false);
            job.press();
            return;
        }
        let Some(drive) = self.selected.borrow().clone() else { return };
        let mut plan = Plan {
            drive,
            copy_to: self.copy_row.enables_expansion().then(|| self.folder.borrow().clone()),
            parts: vec![],
            wipe: self.wipe_row.is_active(),
            test: self.test_row.is_active(),
        };
        if !self.format_row.enables_expansion() {
            return self.run(plan);
        }
        let part = |row: &PartitionRow| Part {
            fs: row.format(self).id,
            label: row.entry.text().trim().to_owned(),
            size: row.size() as u64,
        };
        plan.parts = self.parts.borrow().iter().map(part).collect();
        if let (Some(last), Some(left)) = (plan.parts.last_mut(), self.left()) {
            last.size = left as u64;
        }
        self.confirm(plan);
    }

    fn confirm(&'static self, plan: Plan) {
        let d = &plan.drive;
        let contents = d.contents().join("\n");
        let mut text = vec![if contents.is_empty() { "The drive looks empty.".into() } else { contents }];
        if let Some(folder) = &plan.copy_to {
            let folder = folder.display();
            text.push(format!("The files are first copied to {folder}. If any file fails to copy, nothing is erased."));
            if !d.lost.is_empty() {
                text.push(format!("These cannot be copied and will be lost:\n{}", d.lost.join("\n")));
            }
        }
        if plan.test {
            text.push("The drive is first filled with test files and read back.".into());
        }
        if plan.wipe {
            text.push("The whole drive is overwritten, so normal recovery tools will find nothing.".into());
        }
        if plan.wipe || plan.test {
            text.push("This can take hours, keep the drive plugged in.".into());
        }
        let line = |part: &Part| {
            let label = if part.label.is_empty() { String::new() } else { format!(" “{}”", part.label) };
            format!("{}{label}, {}", format_name(part.fs), format_size(part.size))
        };
        text.push(format!("New layout:\n{}", plan.parts.iter().map(line).collect::<Vec<_>>().join("\n")));

        let verb = if plan.wipe { "wipe" } else { "erase" };
        let heading = format!("{} {}, {}?", capitalized(verb), d.name, format_size(d.size));
        let dialog = adw::AlertDialog::builder().heading(heading).body(text.join("\n\n"));
        let dialog = dialog.default_response("cancel").close_response("cancel").build();
        dialog.add_response("cancel", "Cancel");
        let copy_too = if plan.copy_to.is_some() { "copy and " } else { "" };
        dialog.add_response("erase", &capitalized(&format!("{copy_too}{verb}")));
        dialog.set_response_appearance("erase", adw::ResponseAppearance::Destructive);
        dialog.connect_response(Some("erase"), move |_, _| self.run(plan.clone()));
        dialog.present(Some(&self.window));
    }

    fn run(&'static self, plan: Plan) {
        let Plan { drive, copy_to, parts, wipe, test } = plan;
        let (drive, spare) = (Drive::clone(&drive), self.formats.first().map_or("", |f| f.id));
        self.start(move |job| run_plan(job, &drive, copy_to.as_deref(), &parts, wipe, test.then_some(spare)));
    }

    /// Runs the task in its own thread. It returns the final message as markup.
    fn start(&'static self, task: impl FnOnce(&mut Job) -> Result<String> + Send + 'static) {
        let stop = Arc::<Stop>::default();
        self.job.replace(Some(stop.clone()));
        self.progress("Starting…", None);
        self.update();
        let mut job = Job::new(stop, |message, fraction| {
            let message = message.to_owned();
            on_ui(move |ui| ui.progress(&message, fraction));
        });
        thread::spawn(move || {
            let awake = crate::stay_awake();
            // a bug in here must not leave the window saying "still working" forever
            let result = catch_unwind(AssertUnwindSafe(|| task(&mut job)))
                .unwrap_or_else(|_| Err(Fail(format!("{NAME} hit a bug. Check the drive before you use it."))));
            drop(awake);
            let result = result.map_err(|Fail(why)| match &job.dest {
                None => why,
                Some(dest) if job.copied => format!("{why}\nYour files are safe in {}", dest.display()),
                Some(dest) => format!("{why}\nThe unfinished copy is in {}", dest.display()),
            });
            on_ui(move |ui| ui.finish(result));
        });
    }

    fn progress(&self, message: &str, fraction: Option<f64>) {
        self.status.set_css_classes(&[]);
        self.status.set_text(message);
        self.status.set_visible(true);
        self.bar.set_visible(true);
        self.bar.set_fraction(fraction.unwrap_or(0.0));
    }

    fn finish(&'static self, result: Result<String, String>) {
        self.job.replace(None);
        self.bar.set_visible(false);
        self.refresh();
        self.status.set_css_classes(&[if result.is_ok() { "success" } else { "error" }]);
        match &result {
            Ok(markup) => self.status.set_markup(markup),
            Err(why) => self.status.set_text(why),
        }
        if !self.window.is_active() {
            let outcome = if result.is_ok() { "done" } else { "something went wrong" };
            let note = gio::Notification::new(&format!("{NAME}: {outcome}"));
            note.set_body(Some(&self.status.text()));
            if let Some(app) = self.window.application() {
                app.send_notification(Some("finished"), &note);
            }
        }
    }

    fn closing(&self) -> glib::Propagation {
        if self.job.borrow().is_none() {
            return glib::Propagation::Proceed;
        }
        self.status.set_text("Still working. Press Stop first, or wait for the format to finish.");
        glib::Propagation::Stop
    }
}

fn format_name(id: &str) -> &str {
    FORMATS.iter().find(|f| f.id == id).map_or(id, |f| f.name)
}

/// Runs in the job's thread. `test_as` is the format to run the capacity test on, if it was asked for.
fn run_plan(
    job: &mut Job,
    d: &Drive,
    copy_to: Option<&Path>,
    parts: &[Part],
    wipe: bool,
    test_as: Option<&'static str>,
) -> Result<String> {
    let mut done = vec![];
    if let Some(folder) = copy_to {
        let dest = job.copy(d, folder)?;
        let link = markup_escape_text(&glib::filename_to_uri(&dest, None)?).to_string();
        done.push(format!("Files copied to <a href=\"{link}\">{}</a>.", markup_escape_text(&dest.to_string_lossy())));
    }
    if let (Some(fs), false) = (test_as, parts.is_empty()) {
        // the first format is exFAT, it leaves the most room for test files, whatever the final layout is
        job.format(d, &[Part { fs, label: String::new(), size: 0 }], false)?;
        done.push(format!("Test passed: {} written and read back.", format_size(job.test(d)?)));
    }
    if !parts.is_empty() {
        if !wipe {
            on_ui(|ui| ui.button.set_sensitive(false)); // a wipe can be stopped, a format takes seconds
        }
        job.format(d, parts, wipe)?;
        let what = if wipe { "Wiped and formatted" } else { "Formatted" };
        let names = parts.iter().map(|p| format_name(p.fs)).collect::<Vec<_>>().join(", ");
        done.push(match parts.len() {
            1 => format!("{what} as {names}."),
            several => format!("{what} into {several} partitions: {names}."),
        });
    }
    let safe = !parts.is_empty() || d.mounts.is_empty();
    done.push(
        if safe { "You can unplug the drive." } else { "Press the eject button before you unplug the drive." }.into(),
    );
    Ok(done.join("\n"))
}

pub fn run() -> glib::ExitCode {
    let app = adw::Application::builder().application_id(APP_ID).build();
    app.connect_activate(|app| app.active_window().unwrap_or_else(|| Ui::new(app).window.clone().upcast()).present());
    app.run()
}
