//! Nobara Desktop Manager: the app. It reads which desktops and login screen
//! are installed itself; every change goes through the helper (pkexec).

use adw::prelude::*;
use gtk::glib;
use ndm::helper::{PLAN_PREFIX, RESULT_PREFIX};
use ndm::plan::{Summary, SwitchResult};
use ndm::system::{self, Env};
use ndm::{installed_desktops, login_unit_name, Desktop};
use std::cell::Cell;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::rc::Rc;

const APP_ID: &str = "org.nobaraproject.DesktopManager";
const APP_NAME: &str = "Nobara Desktop Manager";

#[derive(Clone)]
struct Ui {
    window: adw::ApplicationWindow,
    desktop_value: gtk::Label,
    login_value: gtk::Label,
    last_row: adw::ActionRow,
    rows: Vec<(Desktop, adw::ActionRow, gtk::Button)>,
    busy: Rc<Cell<bool>>,
}

/// What the app shows about the system
#[derive(Clone, Debug)]
struct State {
    installed: Vec<Desktop>,
    login: Option<String>,
    last: Option<SwitchResult>,
    error: Option<String>,
}

enum HelperEvent {
    Line(String),
    Plan(Summary),
    Result(SwitchResult),
    Finished(bool),
}

fn main() -> glib::ExitCode {
    let app = adw::Application::builder().application_id(APP_ID).build();
    app.connect_activate(build_ui);
    app.run()
}

fn description(desktop: Desktop) -> &'static str {
    match desktop {
        Desktop::Tessel => "Nobara's own desktop, with its own apps and login screen",
        Desktop::Kde => "KDE Plasma with the KDE apps of Nobara's KDE edition and Plasma Login",
        Desktop::Gnome => "GNOME with the GNOME apps of Nobara's GNOME edition and GDM",
    }
}

fn value_label() -> gtk::Label {
    gtk::Label::builder()
        .label("Checking…")
        .halign(gtk::Align::End)
        .wrap(true)
        .justify(gtk::Justification::Right)
        .css_classes(["dim-label"])
        .build()
}

fn build_ui(app: &adw::Application) {
    glib::set_application_name(APP_NAME);
    let header = adw::HeaderBar::new();
    let icon = gtk::Image::builder()
        .icon_name(APP_ID)
        .pixel_size(96)
        .margin_top(12)
        .build();
    let heading = gtk::Label::builder()
        .label("Choose your desktop")
        .css_classes(["title-1"])
        .build();
    let intro = gtk::Label::builder()
        .label(
            "Switching removes the current desktop and its login screen and installs the one you choose. \
             Files and settings in your home folder stay. Kernels, graphics drivers and system packages are never removed.",
        )
        .wrap(true)
        .justify(gtk::Justification::Center)
        .build();

    let desktop_value = value_label();
    let desktop_row = adw::ActionRow::builder().title("Installed desktop").build();
    desktop_row.add_suffix(&desktop_value);
    let login_value = value_label();
    let login_row = adw::ActionRow::builder().title("Login screen").build();
    login_row.add_suffix(&login_value);
    let last_row = adw::ActionRow::builder()
        .title("Last switch")
        .subtitle_selectable(true)
        .visible(false)
        .build();
    let system_group = adw::PreferencesGroup::builder().title("This computer").build();
    system_group.add(&desktop_row);
    system_group.add(&login_row);
    system_group.add(&last_row);

    let desktops_group = adw::PreferencesGroup::builder()
        .title("Desktops")
        .description("Restart the computer after a switch to log in to the new desktop.")
        .build();
    let mut rows = Vec::new();
    for desktop in Desktop::ALL {
        let button = gtk::Button::builder()
            .label("Switch")
            .valign(gtk::Align::Center)
            .sensitive(false)
            .build();
        let row = adw::ActionRow::builder()
            .title(desktop.name())
            .subtitle(description(desktop))
            .activatable_widget(&button)
            .build();
        row.add_suffix(&button);
        desktops_group.add(&row);
        rows.push((desktop, row, button));
    }

    let content = gtk::Box::builder()
        .orientation(gtk::Orientation::Vertical)
        .spacing(18)
        .margin_top(12)
        .margin_bottom(24)
        .margin_start(18)
        .margin_end(18)
        .build();
    content.append(&icon);
    content.append(&heading);
    content.append(&intro);
    content.append(&system_group);
    content.append(&desktops_group);
    let clamp = adw::Clamp::builder().maximum_size(640).child(&content).build();
    let scroller = gtk::ScrolledWindow::builder()
        .hscrollbar_policy(gtk::PolicyType::Never)
        .child(&clamp)
        .build();
    let toolbar = adw::ToolbarView::builder().content(&scroller).build();
    toolbar.add_top_bar(&header);
    let window = adw::ApplicationWindow::builder()
        .application(app)
        .title(APP_NAME)
        .icon_name(APP_ID)
        .default_width(640)
        .default_height(720)
        .content(&toolbar)
        .build();

    let ui = Ui {
        window,
        desktop_value,
        login_value,
        last_row,
        rows,
        busy: Rc::new(Cell::new(false)),
    };
    for (desktop, _, button) in &ui.rows {
        let desktop = *desktop;
        button.connect_clicked(glib::clone!(
            #[strong]
            ui,
            move |_| confirm(&ui, desktop)
        ));
    }
    refresh(&ui);
    ui.window.present();
}

fn read_state() -> State {
    let env = Env::system();
    let last = std::fs::read_to_string(env.result_file())
        .ok()
        .and_then(|text| serde_json::from_str::<SwitchResult>(&text).ok());
    match system::installed_names(&env) {
        Ok(installed) => State {
            installed: installed_desktops(&installed),
            login: system::current_login_unit(&env),
            last,
            error: None,
        },
        Err(error) => State {
            installed: Vec::new(),
            login: system::current_login_unit(&env),
            last,
            error: Some(error),
        },
    }
}

fn refresh(ui: &Ui) {
    for (_, _, button) in &ui.rows {
        button.set_sensitive(false);
    }
    let (sender, receiver) = async_channel::bounded(1);
    std::thread::spawn(move || {
        let _ = sender.send_blocking(read_state());
    });
    glib::spawn_future_local(glib::clone!(
        #[strong]
        ui,
        async move {
            if let Ok(state) = receiver.recv().await {
                show_state(&ui, &state);
            }
        }
    ));
}

fn show_state(ui: &Ui, state: &State) {
    let names: Vec<&str> = state.installed.iter().map(|desktop| desktop.name()).collect();
    ui.desktop_value.set_label(&match (&state.error, names.is_empty()) {
        (Some(error), _) => format!("Unknown ({error})"),
        (None, true) => "None".to_string(),
        (None, false) => names.join(", "),
    });
    ui.login_value.set_label(&match &state.login {
        Some(unit) => login_unit_name(unit),
        None => "None (text login)".to_string(),
    });
    match &state.last {
        Some(last) if !last.ok => {
            ui.last_row.set_subtitle(&last.message);
            ui.last_row.set_visible(true);
        }
        _ => ui.last_row.set_visible(false),
    }
    let busy = ui.busy.get();
    for (desktop, row, button) in &ui.rows {
        let installed = state.installed.contains(desktop);
        let own_login = state
            .login
            .as_deref()
            .is_some_and(|unit| desktop.login_units().contains(&unit));
        let (label, enabled, tooltip) = if state.error.is_some() {
            ("Unavailable", false, None)
        } else if installed && state.installed.len() > 1 {
            ("Keep Only This", true, Some("Removes the other installed desktops"))
        } else if installed && !own_login {
            ("Use Its Login Screen", true, Some("Switches the login screen to this desktop's"))
        } else if installed {
            ("Installed", false, None)
        } else {
            ("Switch", true, None)
        };
        button.set_label(label);
        button.set_sensitive(enabled && !busy);
        button.set_tooltip_text(tooltip);
        if enabled {
            button.add_css_class("suggested-action");
        } else {
            button.remove_css_class("suggested-action");
        }
        row.set_sensitive(true);
    }
}

fn set_busy(ui: &Ui, busy: bool) {
    ui.busy.set(busy);
    for (_, _, button) in &ui.rows {
        button.set_sensitive(!busy);
    }
    if !busy {
        refresh(ui);
    }
}

fn helper_path() -> PathBuf {
    let installed = Env::system().helper;
    if installed.exists() {
        return installed;
    }
    // Run from a build tree
    std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(|dir| dir.join("nobara-desktop-manager-helper")))
        .unwrap_or(installed)
}

/// Runs the helper through pkexec; its output arrives as events
fn run_helper(args: Vec<String>) -> async_channel::Receiver<HelperEvent> {
    let (sender, receiver) = async_channel::unbounded();
    std::thread::spawn(move || {
        let child = Command::new("pkexec")
            .arg(helper_path())
            .args(&args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn();
        let mut child = match child {
            Ok(child) => child,
            Err(error) => {
                let _ = sender.send_blocking(HelperEvent::Line(format!("Could not start the helper: {error}")));
                let _ = sender.send_blocking(HelperEvent::Finished(false));
                return;
            }
        };
        let stderr = child.stderr.take().map(|stderr| {
            let sender = sender.clone();
            std::thread::spawn(move || {
                for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                    let _ = sender.send_blocking(HelperEvent::Line(line));
                }
            })
        });
        if let Some(stdout) = child.stdout.take() {
            // dnf redraws progress lines with carriage returns
            let mut reader = BufReader::new(stdout);
            let mut buffer = Vec::new();
            while reader.read_until(b'\n', &mut buffer).map(|read| read > 0).unwrap_or(false) {
                let text = String::from_utf8_lossy(&buffer).into_owned();
                buffer.clear();
                for line in text.split('\r') {
                    let line = line.trim_end_matches('\n');
                    let event = if let Some(json) = line.strip_prefix(PLAN_PREFIX) {
                        serde_json::from_str(json).map(HelperEvent::Plan).ok()
                    } else if let Some(json) = line.strip_prefix(RESULT_PREFIX) {
                        serde_json::from_str(json).map(HelperEvent::Result).ok()
                    } else if line.trim().is_empty() {
                        None
                    } else {
                        Some(HelperEvent::Line(line.to_string()))
                    };
                    if let Some(event) = event {
                        let _ = sender.send_blocking(event);
                    }
                }
            }
        }
        if let Some(thread) = stderr {
            let _ = thread.join();
        }
        let ok = child.wait().map(|status| status.success()).unwrap_or(false);
        let _ = sender.send_blocking(HelperEvent::Finished(ok));
    });
    receiver
}

/// A dialog showing a helper's output as it runs
struct LogDialog {
    dialog: adw::AlertDialog,
    buffer: gtk::TextBuffer,
    view: gtk::TextView,
    spinner: gtk::Spinner,
}

impl LogDialog {
    fn new(heading: &str, body: &str) -> LogDialog {
        let buffer = gtk::TextBuffer::new(None);
        let view = gtk::TextView::builder()
            .buffer(&buffer)
            .editable(false)
            .monospace(true)
            .cursor_visible(false)
            .wrap_mode(gtk::WrapMode::WordChar)
            .top_margin(8)
            .bottom_margin(8)
            .left_margin(8)
            .right_margin(8)
            .build();
        let scroller = gtk::ScrolledWindow::builder()
            .child(&view)
            .min_content_height(260)
            .min_content_width(520)
            .build();
        let spinner = gtk::Spinner::builder().spinning(true).halign(gtk::Align::Center).build();
        let content = gtk::Box::builder()
            .orientation(gtk::Orientation::Vertical)
            .spacing(8)
            .build();
        content.append(&spinner);
        content.append(&scroller);
        let dialog = adw::AlertDialog::builder()
            .heading(heading)
            .body(body)
            .extra_child(&content)
            .can_close(false)
            .build();
        dialog.add_response("close", "Close");
        dialog.set_response_enabled("close", false);
        dialog.set_close_response("close");
        LogDialog {
            dialog,
            buffer,
            view,
            spinner,
        }
    }

    fn append(&self, line: &str) {
        let mut end = self.buffer.end_iter();
        self.buffer.insert(&mut end, &format!("{line}\n"));
        let mark = self.buffer.create_mark(None, &self.buffer.end_iter(), false);
        self.view.scroll_mark_onscreen(&mark);
        self.buffer.delete_mark(&mark);
    }

    fn done(&self) {
        self.spinner.set_spinning(false);
        self.spinner.set_visible(false);
        self.dialog.set_can_close(true);
        self.dialog.set_response_enabled("close", true);
    }
}

fn confirm(ui: &Ui, target: Desktop) {
    if ui.busy.get() {
        return;
    }
    let dialog = adw::AlertDialog::builder()
        .heading(format!("Switch to {}?", target.name()))
        .body(format!(
            "The other desktops and their login screens are removed and {} is installed with its login screen. \
             First the packages are downloaded and checked; nothing changes until you have seen the list and confirmed it.",
            target.name()
        ))
        .build();
    dialog.add_response("cancel", "Cancel");
    dialog.add_response("prepare", "Prepare");
    dialog.set_response_appearance("prepare", adw::ResponseAppearance::Suggested);
    dialog.set_default_response(Some("prepare"));
    dialog.set_close_response("cancel");
    dialog.connect_response(
        None,
        glib::clone!(
            #[strong]
            ui,
            move |_, response| {
                if response == "prepare" {
                    prepare(&ui, target);
                }
            }
        ),
    );
    dialog.present(Some(&ui.window));
}

fn prepare(ui: &Ui, target: Desktop) {
    set_busy(ui, true);
    let log = LogDialog::new(
        &format!("Preparing {}", target.name()),
        "Downloading packages and checking what the switch removes. Nothing on this computer changes yet.",
    );
    log.dialog.present(Some(&ui.window));
    let receiver = run_helper(vec!["plan".to_string(), target.id().to_string()]);
    glib::spawn_future_local(glib::clone!(
        #[strong]
        ui,
        async move {
            let mut summary = None;
            while let Ok(event) = receiver.recv().await {
                match event {
                    HelperEvent::Line(line) => log.append(&line),
                    HelperEvent::Plan(plan) => summary = Some(plan),
                    HelperEvent::Result(_) => {}
                    HelperEvent::Finished(ok) => {
                        log.done();
                        match summary.take() {
                            Some(summary) if ok => {
                                log.dialog.force_close();
                                review(&ui, target, summary);
                            }
                            _ => {
                                log.dialog.set_body(
                                    "The switch could not be prepared. Nothing on this computer was changed. The reason is at the end of the output.",
                                );
                                set_busy(&ui, false);
                            }
                        }
                        break;
                    }
                }
            }
        }
    ));
}

fn package_list(title: &str, packages: &[String]) -> adw::ExpanderRow {
    let row = adw::ExpanderRow::builder()
        .title(format!("{title} ({})", packages.len()))
        .sensitive(!packages.is_empty())
        .build();
    let label = gtk::Label::builder()
        .label(packages.join("\n"))
        .selectable(true)
        .xalign(0.0)
        .margin_top(6)
        .margin_bottom(6)
        .margin_start(12)
        .margin_end(12)
        .css_classes(["monospace", "caption"])
        .build();
    let scroller = gtk::ScrolledWindow::builder()
        .child(&label)
        .hscrollbar_policy(gtk::PolicyType::Never)
        .min_content_height(160)
        .max_content_height(220)
        .propagate_natural_height(true)
        .build();
    row.add_row(&scroller);
    row
}

fn review(ui: &Ui, target: Desktop, summary: Summary) {
    let login_from = summary
        .login_from
        .as_deref()
        .map_or("none (text login)".to_string(), login_unit_name);
    let leaving: Vec<&str> = summary
        .leaving
        .iter()
        .filter_map(|id| Desktop::from_id(id))
        .map(Desktop::name)
        .collect();
    let mut body = String::new();
    if !leaving.is_empty() {
        body.push_str(&format!("Removes {}. ", leaving.join(" and ")));
    }
    if summary.transaction {
        body.push_str(&format!(
            "{} packages are installed and {} removed. ",
            summary.install.len(),
            summary.remove.len()
        ));
    }
    body.push_str(&format!(
        "The login screen changes from {login_from} to {}.",
        login_unit_name(&summary.login_to)
    ));
    if !summary.kept.is_empty() {
        body.push_str(&format!(
            "\n\nKept because the system needs them: {}.",
            summary.kept.join(", ")
        ));
    }
    body.push_str(
        "\n\nYour desktop may close during the switch, when its login screen is removed; the switch keeps going.",
    );

    let lists = gtk::ListBox::builder()
        .selection_mode(gtk::SelectionMode::None)
        .css_classes(["boxed-list"])
        .build();
    lists.append(&package_list("Removed", &summary.remove));
    lists.append(&package_list("Installed", &summary.install));
    let restart = adw::SwitchRow::builder()
        .title("Restart when finished")
        .subtitle("The new desktop starts after a restart")
        .active(true)
        .build();
    lists.append(&restart);

    let dialog = adw::AlertDialog::builder()
        .heading(format!("Switch to {}", target.name()))
        .body(body)
        .extra_child(&lists)
        .build();
    dialog.add_response("cancel", "Cancel");
    dialog.add_response("switch", "Switch");
    dialog.set_response_appearance("switch", adw::ResponseAppearance::Destructive);
    dialog.set_close_response("cancel");
    dialog.connect_response(
        None,
        glib::clone!(
            #[strong]
            ui,
            #[strong]
            restart,
            move |_, response| {
                if response == "switch" {
                    apply(&ui, target, restart.is_active());
                } else {
                    // Forget the plan and its downloaded packages
                    let receiver = run_helper(vec!["discard".to_string()]);
                    glib::spawn_future_local(glib::clone!(
                        #[strong]
                        ui,
                        async move {
                            while let Ok(event) = receiver.recv().await {
                                if matches!(event, HelperEvent::Finished(_)) {
                                    break;
                                }
                            }
                            set_busy(&ui, false);
                        }
                    ));
                }
            }
        ),
    );
    dialog.present(Some(&ui.window));
}

fn apply(ui: &Ui, target: Desktop, restart: bool) {
    let log = LogDialog::new(
        &format!("Switching to {}", target.name()),
        &format!(
            "Do not turn off the computer. Your desktop may close when its login screen is removed; the switch keeps going{}",
            if restart {
                " and the computer restarts when it is done."
            } else {
                "."
            }
        ),
    );
    log.dialog.add_response("restart", "Restart");
    log.dialog
        .set_response_appearance("restart", adw::ResponseAppearance::Suggested);
    log.dialog.set_response_enabled("restart", false);
    log.dialog.connect_response(Some("restart"), |_, _| {
        let _ = Command::new("systemctl").arg("reboot").spawn();
    });
    log.dialog.present(Some(&ui.window));
    let mut args = vec!["apply".to_string(), target.id().to_string()];
    if restart {
        args.push("--restart".to_string());
    }
    let receiver = run_helper(args);
    glib::spawn_future_local(glib::clone!(
        #[strong]
        ui,
        async move {
            let mut result = None;
            while let Ok(event) = receiver.recv().await {
                match event {
                    HelperEvent::Line(line) => log.append(&line),
                    HelperEvent::Result(switch) => result = Some(switch),
                    HelperEvent::Plan(_) => {}
                    HelperEvent::Finished(_) => {
                        log.done();
                        match &result {
                            Some(switch) if switch.ok => {
                                log.dialog.set_heading(Some("Switch finished"));
                                log.dialog.set_body(&switch.message);
                                if !switch.restarting {
                                    log.dialog.set_response_enabled("restart", true);
                                    log.dialog.set_default_response(Some("restart"));
                                }
                            }
                            Some(switch) => {
                                log.dialog.set_heading(Some("Switch failed"));
                                log.dialog.set_body(&switch.message);
                            }
                            None => {
                                log.dialog.set_heading(Some("Switch failed"));
                                log.dialog.set_body(
                                    "The switch did not start, or its progress could not be followed. The reason is at the end of the output; the switch log is /var/log/nobara-desktop-manager.log.",
                                );
                            }
                        }
                        set_busy(&ui, false);
                        break;
                    }
                }
            }
        }
    ));
}
