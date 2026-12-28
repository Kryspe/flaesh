//! Clicks through the real window in the VM, with real drives behind it.

use crate::{ok, sh};
use adw::{glib, gtk, prelude::*};
use flaesh::{drives, window::Ui};
use std::path::Path;
use std::time::{Duration, Instant};

async fn until(what: &str, mut ready: impl FnMut() -> bool) {
    let start = Instant::now();
    while !ready() {
        assert!(start.elapsed() < Duration::from_secs(30), "waited too long for {what}");
        glib::timeout_future(Duration::from_millis(20)).await;
    }
}

/// The first widget of this kind inside `root` that fits.
fn find<T: IsA<gtk::Widget>>(root: &impl IsA<gtk::Widget>, fits: &dyn Fn(&T) -> bool) -> Option<T> {
    let mut child = root.first_child();
    while let Some(widget) = child {
        if let Some(found) = widget.downcast_ref::<T>().filter(|w| fits(w)).cloned() {
            return Some(found);
        }
        if let Some(found) = find(&widget, fits) {
            return Some(found);
        }
        child = widget.next_sibling();
    }
    None
}

fn label(ui: &Ui) -> String {
    ui.button.label().unwrap_or_default().into()
}

/// Presses the main button and answers the question. Returns what the question said.
async fn press(ui: &Ui, answer: &str) -> String {
    ui.button.emit_clicked();
    // a separate window, because the main one cannot be resized
    let dialog = || gtk::Window::list_toplevels().iter().find_map(|w| find::<adw::AlertDialog>(w, &|_| true));
    until("the question", || dialog().is_some()).await;
    let dialog = dialog().unwrap();
    let said = format!("{}\n{}", dialog.heading().unwrap(), dialog.body());
    let button = find::<gtk::Button>(&dialog, &|b| b.label().as_deref() == Some(answer));
    button.unwrap_or_else(|| panic!("there is no {answer} button")).emit_clicked();
    until("the question to close", || gtk::Window::list_toplevels().len() == 1).await;
    said
}

async fn done(ui: &Ui) -> String {
    until("the job to end", || label(ui) != "Stop").await;
    ui.status.text().into()
}

async fn check(ui: &'static Ui) {
    // the first test drive is 3 TB, the second one is the stick
    let row = |name: &str| ui.rows.borrow().iter().find(|r| r.subtitle().unwrap().contains(name)).cloned();
    assert_eq!(ui.rows.borrow().len(), 2);
    assert_eq!((label(ui).as_str(), ui.button.is_sensitive()), ("Format", false));
    ok("two drives are listed, neither is picked for you, and Format stays off until you do");

    let stick = row("PHOTOS").expect("the stick with its name");
    find::<gtk::CheckButton>(&stick, &|_| true).unwrap().set_active(true);
    assert!(ui.button.is_sensitive());
    let mut labels = vec![];
    for step in 0..5 {
        ui.copy_row.set_enable_expansion([true, true, true, true, false][step]);
        ui.test_row.set_active([false, true, true, true, true][step]);
        ui.wipe_row.set_active([false, false, true, true, true][step]);
        ui.format_row.set_enable_expansion([true, true, true, false, false][step]);
        labels.push(format!("{}{}", label(ui), if ui.button.is_sensitive() { "" } else { " (off)" }));
    }
    assert_eq!(
        labels,
        ["Copy and format", "Copy, test and format", "Copy, test, wipe and format", "Copy", "Format (off)"]
    );
    assert!(!ui.layout.is_visible());
    ok("the button says what it will do, and is off when there is nothing to do");
    ui.format_row.set_enable_expansion(true);
    ui.test_row.set_active(false);
    ui.wipe_row.set_active(false);

    let part = |i: usize| ui.parts.borrow()[i].clone();
    for (name, fine) in [("žluť", false), ("a/b", false), ("MY-STICK_1", true)] {
        part(0).entry.set_text(name);
        assert_eq!(ui.button.is_sensitive(), fine, "{name}");
        assert_eq!(part(0).hint.text().contains("plain letters"), !fine);
    }
    ok("names that some format cannot store are refused with a reason");

    ui.add_button.emit_clicked();
    assert!((0.2..0.4).contains(&part(0).gb.value()), "half of the stick, not {}", part(0).gb.value());
    assert!(part(0).gb.is_visible() && !part(1).gb.is_visible(), "only the last one has no size");
    part(0).gb.set_value(5.0);
    assert!(!ui.button.is_sensitive() && part(1).hint.text().contains("do not fit"));
    part(0).gb.set_value(0.2);
    assert!(ui.button.is_sensitive());
    ui.add_button.emit_clicked();
    ui.add_button.emit_clicked();
    assert!(!ui.add_button.is_sensitive(), "four is the most");
    part(3).remove.emit_clicked();
    part(2).remove.emit_clicked();
    assert_eq!(ui.parts.borrow().len(), 2);
    ok("partitions can be added up to four and removed, and have to fit");

    part(1).entry.set_text("LINUX");
    part(1).fs.set_selected(part(1).fs.model().unwrap().n_items() - 1);
    let said = press(ui, "Cancel").await;
    for words in ["Erase ", "exFAT “PHOTOS”", "New layout:\nexFAT “MY-STICK_1”, 200.0", "ext4 “LINUX”, 429.1"]
    {
        assert!(said.contains(words), "{words} is not in: {said}");
    }
    glib::timeout_future(Duration::from_millis(300)).await;
    assert!(label(ui) == "Format" && row("PHOTOS").is_some());
    ok("the question shows what is on the drive and the new layout, and Cancel touches nothing");

    // copy and format in one go
    ui.folder.replace("/run/pc".into());
    ui.copy_row.set_enable_expansion(true);
    press(ui, "Copy and erase").await;
    assert_eq!(label(ui), "Stop");
    assert!(!ui.copy_row.is_sensitive());
    ui.window.close();
    assert!(ui.window.is_visible() && ui.status.text().contains("Still working"));
    ok("while it works the form is locked and the window does not close");
    let said = done(ui).await;
    assert!(said.contains("Files copied to /run/pc/PHOTOS 2"), "{said}");
    assert!(said.ends_with("Formatted into 2 partitions: exFAT, ext4.\nYou can unplug the drive."), "{said}");
    assert!(ui.status.label().contains("<a href=\"file:///run/pc/PHOTOS%20"), "{}", ui.status.label());
    let copied = sh("cd /run/pc/PHOTOS*/ && find . -type f -exec sha256sum {} + | sort");
    assert_eq!(copied, sh("cat /run/pc/before"));
    let names = |d: &flaesh::Drive| d.volumes.iter().map(|v| v.label.to_uppercase()).collect::<Vec<_>>();
    assert!(drives().unwrap().iter().any(|d| names(d) == ["MY-STICK_1", "LINUX"]));
    assert!(row("LINUX").is_some(), "the list should show the new layout");
    ok("copy and format: files identical on the PC, two new partitions on the drive, the list is up to date");

    // stop a wipe, then let one finish
    ui.copy_row.set_enable_expansion(false);
    ui.wipe_row.set_active(true);
    part(1).remove.emit_clicked();
    let said = press(ui, "Wipe").await;
    assert!(said.contains("Wipe ") && said.contains("normal recovery tools"), "{said}");
    until("some progress", || ui.status.text().contains("Wiping… ")).await;
    ui.button.emit_clicked();
    let said = done(ui).await;
    assert!(said.starts_with("Stopped. The wipe did not finish"), "{said}");
    assert!(ui.status.has_css_class("error"));
    ok("Stop in the middle of a wipe");
    let empty = ui.rows.borrow().iter().position(|r| !r.title().contains("3.3")).unwrap();
    find::<gtk::CheckButton>(&ui.rows.borrow()[empty], &|_| true).unwrap().set_active(true);
    press(ui, "Wipe").await;
    let said = done(ui).await;
    assert_eq!(said, "Wiped and formatted as exFAT.\nYou can unplug the drive.");
    assert!(ui.status.has_css_class("success"));
    ok("a complete wipe");

    let stick = row("MY-STICK_1").expect("the wiped stick");
    find::<gtk::Button>(&stick, &|b| b.tooltip_text().as_deref() == Some("Unplug safely")).unwrap().emit_clicked();
    let said = done(ui).await;
    assert!(said.starts_with("You can unplug "), "{said}");
    until("the list to notice", || ui.rows.borrow().len() == 1).await;
    ok("the eject button, and the list notices by itself that the drive is gone");
}

pub fn test() {
    assert!(Path::new("/run/pc/before").exists(), "this only runs in the VM");
    let app = adw::Application::builder().flags(adw::gio::ApplicationFlags::NON_UNIQUE).build();
    app.connect_activate(|app| {
        let ui = Ui::new(app);
        ui.window.present();
        let app = app.clone();
        glib::spawn_future_local(async move {
            check(ui).await;
            app.quit();
        });
    });
    // a failed assert has to end the program, not only the future it happened in
    let show = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        show(info);
        std::process::exit(1);
    }));
    app.run_with_args::<&str>(&[]);
}
