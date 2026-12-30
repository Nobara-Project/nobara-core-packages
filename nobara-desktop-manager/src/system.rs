//! The system the manager works on: package queries, protected packages,
//! login screen units. Every path and command comes from [`Env`], so tests run
//! against a scratch root with stand-in commands.

use crate::{expand, Desktop, LOGIN_UNITS};
use std::collections::BTreeSet;
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

/// Where the switch service writes its result
pub const RESULT_FILE: &str = "result.json";
/// The checked plan between `plan` and `apply`
pub const SUMMARY_FILE: &str = "summary.json";
/// DNF's stored transaction (a directory)
pub const STORE_DIR: &str = "plan";
/// The transient service that runs a switch
pub const SWITCH_UNIT: &str = "nobara-desktop-manager-switch.service";

/// Directories with graphics, video and GPU compute driver files. Every
/// package owning a file in one of them is protected.
pub const GRAPHICS_DIRS: &[&str] = &[
    "usr/lib64/dri",
    "usr/lib/dri",
    "usr/lib64/gbm",
    "usr/lib/gbm",
    "usr/lib64/vdpau",
    "usr/lib/vdpau",
    "usr/lib64/xorg/modules",
    "usr/share/vulkan",
    "etc/vulkan",
    "usr/share/glvnd",
    "usr/share/egl",
    "etc/OpenCL/vendors",
    "usr/share/nvidia",
    "usr/lib64/nvidia",
    "usr/src/akmods",
];

/// Paths and commands
#[derive(Clone, Debug)]
pub struct Env {
    /// The system's root: `/`, or a scratch directory in tests
    pub root: PathBuf,
    pub data_dir: PathBuf,
    pub state_dir: PathBuf,
    pub log_file: PathBuf,
    pub rpm: PathBuf,
    /// Checks package signatures (`dnf5 replay` does not)
    pub rpmkeys: PathBuf,
    pub dnf: PathBuf,
    pub systemctl: PathBuf,
    pub systemd_run: PathBuf,
    pub wall: PathBuf,
    pub glib_compile_schemas: PathBuf,
    /// The helper itself, which the switch service runs
    pub helper: PathBuf,
    /// Seconds between the end of a switch and the restart
    pub restart_delay: u64,
    /// How often `apply` checks on the switch service, in milliseconds
    pub poll_ms: u64,
}

impl Env {
    pub fn system() -> Env {
        Env {
            root: PathBuf::from("/"),
            data_dir: PathBuf::from("/usr/share/nobara-desktop-manager"),
            state_dir: PathBuf::from("/var/lib/nobara-desktop-manager"),
            log_file: PathBuf::from("/var/log/nobara-desktop-manager.log"),
            rpm: PathBuf::from("/usr/bin/rpm"),
            rpmkeys: PathBuf::from("/usr/bin/rpmkeys"),
            dnf: PathBuf::from("/usr/bin/dnf5"),
            systemctl: PathBuf::from("/usr/bin/systemctl"),
            systemd_run: PathBuf::from("/usr/bin/systemd-run"),
            wall: PathBuf::from("/usr/bin/wall"),
            glib_compile_schemas: PathBuf::from("/usr/bin/glib-compile-schemas"),
            helper: PathBuf::from("/usr/libexec/nobara-desktop-manager-helper"),
            restart_delay: 10,
            poll_ms: 500,
        }
    }

    /// An absolute system path inside [`Env::root`]
    pub fn path(&self, path: &str) -> PathBuf {
        self.root.join(path.trim_start_matches('/'))
    }

    pub fn summary_file(&self) -> PathBuf {
        self.state_dir.join(SUMMARY_FILE)
    }

    pub fn result_file(&self) -> PathBuf {
        self.state_dir.join(RESULT_FILE)
    }

    pub fn store_dir(&self) -> PathBuf {
        self.state_dir.join(STORE_DIR)
    }
}

/// A command whose output is read here runs untranslated: rpm translates
/// "OK" (Russian "ОК"), so on a translated system every package looked
/// unsigned and every switch stopped. Output shown to the user (dnf's
/// transaction) keeps the user's language.
pub fn untranslated(program: &Path) -> Command {
    let mut command = Command::new(program);
    command.env("LC_ALL", "C.UTF-8").env_remove("LANGUAGE");
    command
}

/// Runs a command and returns its standard output
pub fn output(program: &Path, args: &[&str]) -> Result<String, String> {
    let result = untranslated(program)
        .args(args)
        .stdin(Stdio::null())
        .output()
        .map_err(|error| format!("Could not run {}: {error}", program.display()))?;
    if result.status.success() {
        Ok(String::from_utf8_lossy(&result.stdout).into_owned())
    } else {
        Err(format!(
            "{} {} failed: {}",
            program.display(),
            args.join(" "),
            String::from_utf8_lossy(&result.stderr).trim()
        ))
    }
}

/// Runs a command, logging what runs and its result to `log`. Its output
/// goes to the log too when `capture` is true, and is otherwise discarded.
pub fn logged(log: &mut dyn Write, program: &Path, args: &[&str]) -> bool {
    let _ = writeln!(log, "$ {} {}", program.display(), args.join(" "));
    match Command::new(program).args(args).stdin(Stdio::null()).output() {
        Ok(result) => {
            let _ = log.write_all(&result.stdout);
            let _ = log.write_all(&result.stderr);
            if !result.status.success() {
                let _ = writeln!(log, "(exit status {})", result.status);
            }
            result.status.success()
        }
        Err(error) => {
            let _ = writeln!(log, "Could not run {}: {error}", program.display());
            false
        }
    }
}

/// The names of all installed packages
pub fn installed_names(env: &Env) -> Result<BTreeSet<String>, String> {
    let text = output(&env.rpm, &["-qa", "--qf", "%{NAME}\\n"])?;
    let names: BTreeSet<String> = text
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .map(str::to_string)
        .collect();
    if names.is_empty() {
        return Err("The RPM database lists no installed packages".to_string());
    }
    Ok(names)
}

/// Package names in DNF's own protected list (`/etc/dnf/protected.d/*.conf`)
pub fn dnf_protected(env: &Env) -> BTreeSet<String> {
    let mut names = BTreeSet::new();
    let Ok(entries) = fs::read_dir(env.path("etc/dnf/protected.d")) else {
        return names;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().and_then(|ext| ext.to_str()) != Some("conf") {
            continue;
        }
        if let Ok(text) = fs::read_to_string(&path) {
            names.extend(crate::parse_list(&text));
        }
    }
    names
}

fn collect_files(dir: &Path, files: &mut Vec<PathBuf>, depth: usize) {
    if depth > 8 {
        return;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        match entry.file_type() {
            Ok(kind) if kind.is_dir() => collect_files(&path, files, depth + 1),
            Ok(_) => files.push(path),
            Err(_) => {}
        }
    }
}

/// The packages that own graphics driver files (see [`GRAPHICS_DIRS`]),
/// and out-of-tree kernel modules (akmods, kmods and DKMS builds under
/// `/usr/lib/modules/*/extra` and `updates`)
pub fn driver_owners(env: &Env) -> Result<BTreeSet<String>, String> {
    let mut files = Vec::new();
    for dir in GRAPHICS_DIRS {
        collect_files(&env.path(dir), &mut files, 0);
    }
    if let Ok(kernels) = fs::read_dir(env.path("usr/lib/modules")) {
        for kernel in kernels.flatten() {
            for sub in ["extra", "updates"] {
                collect_files(&kernel.path().join(sub), &mut files, 0);
            }
        }
    }
    let mut owners = BTreeSet::new();
    for chunk in files.chunks(400) {
        let mut args = vec!["-qf".to_string(), "--qf".to_string(), "%{NAME}\\n".to_string()];
        args.extend(chunk.iter().map(|path| path.display().to_string()));
        let result = untranslated(&env.rpm)
            .args(&args)
            .stdin(Stdio::null())
            .output()
            .map_err(|error| format!("Could not run {}: {error}", env.rpm.display()))?;
        // rpm exits 1 when a file has no owner and says so on stdout ("file
        // ... is not owned by any package"); names never contain spaces
        for line in String::from_utf8_lossy(&result.stdout).lines() {
            let line = line.trim();
            if !line.is_empty() && !line.contains(char::is_whitespace) {
                owners.insert(line.to_string());
            }
        }
    }
    Ok(owners)
}

/// Every installed package a switch must keep: the protected patterns,
/// DNF's own protected list and the owners of driver files
pub fn protected_names(
    env: &Env,
    patterns: &[String],
    installed: &BTreeSet<String>,
) -> Result<BTreeSet<String>, String> {
    let mut names = expand(patterns, installed);
    names.extend(dnf_protected(env).into_iter().filter(|name| installed.contains(name)));
    names.extend(driver_owners(env)?.into_iter().filter(|name| installed.contains(name)));
    Ok(names)
}

/// Checks the signatures of the downloaded packages in `dir` against the
/// keys in the RPM database. `dnf5 replay` installs a stored transaction
/// without OpenPGP checks, so a plan is only kept when every package passes.
pub fn check_signatures(env: &Env, dir: &Path) -> Result<usize, String> {
    let mut packages: Vec<PathBuf> = fs::read_dir(dir)
        .map(|entries| {
            entries
                .flatten()
                .map(|entry| entry.path())
                .filter(|path| path.extension().and_then(|ext| ext.to_str()) == Some("rpm"))
                .collect()
        })
        .unwrap_or_default();
    packages.sort();
    let mut bad = Vec::new();
    for chunk in packages.chunks(200) {
        let result = untranslated(&env.rpmkeys)
            .arg("--checksig")
            .args(chunk)
            .stdin(Stdio::null())
            .output()
            .map_err(|error| format!("Could not run {}: {error}", env.rpmkeys.display()))?;
        let text = String::from_utf8_lossy(&result.stdout);
        let ok = |path: &PathBuf| {
            let prefix = format!("{}:", path.display());
            text.lines()
                .any(|line| line.starts_with(&prefix) && line.trim_end().ends_with("signatures OK"))
        };
        bad.extend(
            chunk
                .iter()
                .filter(|path| !ok(path))
                .map(|path| path.file_name().map_or_else(String::new, |name| name.to_string_lossy().into_owned())),
        );
    }
    if bad.is_empty() {
        Ok(packages.len())
    } else {
        Err(format!(
            "These downloaded packages are not signed with a trusted key, so the switch was stopped: {}",
            bad.join(", ")
        ))
    }
}

/// Whether a systemd unit file exists in the system or vendor unit directories
pub fn unit_exists(env: &Env, unit: &str) -> bool {
    ["etc/systemd/system", "usr/lib/systemd/system"]
        .iter()
        .any(|dir| env.path(dir).join(unit).exists())
}

fn display_manager_link(env: &Env) -> PathBuf {
    env.path("etc/systemd/system/display-manager.service")
}

/// The unit display-manager.service points to, if it is enabled
pub fn current_login_unit(env: &Env) -> Option<String> {
    let target = fs::read_link(display_manager_link(env)).ok()?;
    Some(target.file_name()?.to_string_lossy().into_owned())
}

/// The login screen unit to enable for a desktop: its first unit that exists
pub fn login_unit_for(env: &Env, desktop: Desktop) -> Option<&'static str> {
    desktop.login_units().iter().copied().find(|unit| unit_exists(env, unit))
}

/// Makes `desktop`'s login screen the system's: disables every other known
/// login screen (without stopping it: the user may be logged in through it)
/// and enables the desktop's as display-manager.service. Without one the
/// system starts to a text login.
pub fn switch_login(env: &Env, desktop: Desktop, log: &mut dyn Write) -> Result<String, String> {
    let systemctl = &env.systemctl;
    logged(log, systemctl, &["daemon-reload"]);
    let Some(unit) = login_unit_for(env, desktop) else {
        text_login_fallback(env, log);
        return Err(format!(
            "No {} login screen is installed ({}); the computer will start to a text login",
            desktop.name(),
            desktop.login_units().join(" or ")
        ));
    };
    for other in LOGIN_UNITS.iter().filter(|other| **other != unit) {
        if unit_exists(env, other) {
            logged(log, systemctl, &["disable", other]);
        }
    }
    if !logged(log, systemctl, &["enable", "--force", unit]) || current_login_unit(env).as_deref() != Some(unit) {
        text_login_fallback(env, log);
        return Err(format!("Could not enable the {} login screen ({unit})", desktop.name()));
    }
    logged(log, systemctl, &["set-default", "graphical.target"]);
    Ok(unit.to_string())
}

/// After a failed switch: keep display-manager.service pointing at a login
/// screen that exists. If it points nowhere, enable the first installed login
/// screen (preferring `preferred`'s); with none installed, remove the link
/// and start to a text login.
pub fn repair_login(env: &Env, preferred: Desktop, log: &mut dyn Write) {
    if current_login_unit(env).is_some_and(|unit| unit_exists(env, &unit)) {
        return;
    }
    logged(log, &env.systemctl, &["daemon-reload"]);
    let candidates = preferred
        .login_units()
        .iter()
        .chain(Desktop::ALL.iter().flat_map(|desktop| desktop.login_units().iter()));
    for unit in candidates {
        if unit_exists(env, unit) && logged(log, &env.systemctl, &["enable", "--force", unit]) {
            let _ = writeln!(log, "The login screen is now {unit}");
            return;
        }
    }
    text_login_fallback(env, log);
}

fn text_login_fallback(env: &Env, log: &mut dyn Write) {
    let link = display_manager_link(env);
    let dangling = fs::symlink_metadata(&link).is_ok()
        && !current_login_unit(env).is_some_and(|unit| unit_exists(env, &unit));
    if dangling {
        let _ = fs::remove_file(&link);
        let _ = writeln!(log, "Removed {} (it pointed to a removed login screen)", link.display());
    }
    if current_login_unit(env).is_none() {
        logged(log, &env.systemctl, &["set-default", "multi-user.target"]);
        let _ = writeln!(log, "No login screen is installed: the computer starts to a text login");
    }
}

/// GNOME's settings as Nobara's GNOME edition has them (nobara-images,
/// gnome_setup), in a file of this tool's own
pub const GNOME_OVERRIDE: &str = "usr/share/glib-2.0/schemas/90_nobara-desktop-manager.gschema.override";
const GNOME_OVERRIDE_TEXT: &str = "# Written by nobara-desktop-manager for Nobara's GNOME desktop
[org.gnome.shell]
favorite-apps=['org.gnome.Settings.desktop', 'org.dnf.AppCenter.desktop', 'org.gnome.Nautilus.desktop', 'helium.desktop']
";

/// The desktop's own settings after a switch: GNOME gets the GNOME edition's
/// dock favourites; leaving GNOME removes them
pub fn desktop_setup(env: &Env, desktop: Desktop, log: &mut dyn Write) {
    let override_file = env.path(GNOME_OVERRIDE);
    let schemas = override_file.parent().map(Path::to_path_buf);
    let compile = |log: &mut dyn Write| {
        if let Some(dir) = &schemas {
            if env.glib_compile_schemas.exists() {
                logged(log, &env.glib_compile_schemas, &[&dir.display().to_string()]);
            }
        }
    };
    if desktop == Desktop::Gnome {
        if let Some(dir) = &schemas {
            let _ = fs::create_dir_all(dir);
        }
        match fs::write(&override_file, GNOME_OVERRIDE_TEXT) {
            Ok(()) => compile(log),
            Err(error) => {
                let _ = writeln!(log, "Could not write {}: {error}", override_file.display());
            }
        }
        let command_not_found = env.path("etc/PackageKit/CommandNotFound.conf");
        if let Ok(text) = fs::read_to_string(&command_not_found) {
            let changed = text.replace("SoftwareSourceSearch=true", "SoftwareSourceSearch=false");
            if changed != text {
                let _ = fs::write(&command_not_found, changed);
            }
        }
    } else if override_file.exists() {
        let ours = fs::read_to_string(&override_file)
            .is_ok_and(|text| text.starts_with("# Written by nobara-desktop-manager"));
        if ours && fs::remove_file(&override_file).is_ok() {
            compile(log);
        }
    }
}

pub fn now() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |duration| duration.as_secs())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};

    /// Tests write and run stand-in scripts; one at a time, or a script being
    /// written while another test forks fails to run ("text file busy")
    static SERIAL: std::sync::Mutex<()> = std::sync::Mutex::new(());

    fn serial() -> std::sync::MutexGuard<'static, ()> {
        SERIAL.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
    }

    /// A scratch root with a stand-in systemctl that records its calls and
    /// manages display-manager.service like the real one
    fn scratch(name: &str) -> Env {
        let base = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("target/test-scratch")
            .join(name);
        let _ = fs::remove_dir_all(&base);
        let root = base.join("root");
        let bin = base.join("bin");
        for dir in ["etc/systemd/system", "usr/lib/systemd/system"] {
            fs::create_dir_all(root.join(dir)).unwrap();
        }
        fs::create_dir_all(&bin).unwrap();
        let systemctl = bin.join("systemctl");
        fs::write(
            &systemctl,
            format!(
                "#!/bin/sh\necho \"$*\" >> '{calls}'\nlink='{root}/etc/systemd/system/display-manager.service'\n\
                 if [ \"$1\" = enable ] && [ \"$2\" = --force ]; then\n\
                   [ -e '{root}/usr/lib/systemd/system/'\"$3\" ] || exit 1\n\
                   rm -f \"$link\"; ln -s '{root}/usr/lib/systemd/system/'\"$3\" \"$link\"\nfi\nexit 0\n",
                calls = base.join("calls").display(),
                root = root.display()
            ),
        )
        .unwrap();
        fs::set_permissions(&systemctl, fs::Permissions::from_mode(0o755)).unwrap();
        Env {
            root,
            systemctl,
            glib_compile_schemas: bin.join("missing"),
            ..Env::system()
        }
    }

    fn calls(env: &Env) -> String {
        fs::read_to_string(env.root.parent().unwrap().join("calls")).unwrap_or_default()
    }

    fn add_unit(env: &Env, unit: &str) {
        fs::write(env.path("usr/lib/systemd/system").join(unit), "[Unit]\n").unwrap();
    }

    fn link_to(env: &Env, unit: &str) {
        // The scratch link points at the real path inside the root, so
        // exists() follows it there
        let link = env.path("etc/systemd/system/display-manager.service");
        let _ = fs::remove_file(&link);
        symlink(env.path("usr/lib/systemd/system").join(unit), link).unwrap();
    }

    #[test]
    fn the_new_login_screen_replaces_the_old_one() {
        let _serial = serial();
        let env = scratch("switch-login");
        add_unit(&env, "tessel-login.service");
        add_unit(&env, "plasmalogin.service");
        link_to(&env, "tessel-login.service");
        let mut log = Vec::new();
        assert_eq!(switch_login(&env, Desktop::Kde, &mut log), Ok("plasmalogin.service".to_string()));
        assert_eq!(current_login_unit(&env).as_deref(), Some("plasmalogin.service"));
        let calls = calls(&env);
        assert!(calls.contains("disable tessel-login.service"), "{calls}");
        assert!(!calls.contains("--now"), "{calls}");
        assert!(calls.contains("set-default graphical.target"), "{calls}");
    }

    #[test]
    fn kde_falls_back_to_sddm() {
        let _serial = serial();
        let env = scratch("sddm");
        add_unit(&env, "sddm.service");
        let mut log = Vec::new();
        assert_eq!(switch_login(&env, Desktop::Kde, &mut log), Ok("sddm.service".to_string()));
    }

    #[test]
    fn without_a_login_screen_the_system_starts_to_a_text_login() {
        let _serial = serial();
        let env = scratch("text-login");
        // The old login screen's unit was removed with its package
        link_to(&env, "gdm.service");
        let mut log = Vec::new();
        assert!(switch_login(&env, Desktop::Tessel, &mut log).is_err());
        assert!(fs::symlink_metadata(env.path("etc/systemd/system/display-manager.service")).is_err());
        assert!(calls(&env).contains("set-default multi-user.target"));
    }

    #[test]
    fn repair_enables_an_installed_login_screen() {
        let _serial = serial();
        let env = scratch("repair");
        add_unit(&env, "gdm.service");
        link_to(&env, "tessel-login.service");
        let mut log = Vec::new();
        repair_login(&env, Desktop::Kde, &mut log);
        assert_eq!(current_login_unit(&env).as_deref(), Some("gdm.service"));
        // A working link is left alone
        let before = calls(&env);
        repair_login(&env, Desktop::Kde, &mut log);
        assert_eq!(calls(&env), before);
    }

    #[test]
    fn gnome_gets_its_favourites_and_loses_them_on_leaving() {
        let _serial = serial();
        let env = scratch("gnome-setup");
        let mut log = Vec::new();
        desktop_setup(&env, Desktop::Gnome, &mut log);
        let file = env.path(GNOME_OVERRIDE);
        assert!(fs::read_to_string(&file).unwrap().contains("favorite-apps"));
        desktop_setup(&env, Desktop::Kde, &mut log);
        assert!(!file.exists());
        // Someone else's file of that name stays
        fs::write(&file, "[org.gnome.shell]\n").unwrap();
        desktop_setup(&env, Desktop::Tessel, &mut log);
        assert!(file.exists());
    }

    #[test]
    fn dnf_protected_list_is_read() {
        let _serial = serial();
        let env = scratch("protected-d");
        fs::create_dir_all(env.path("etc/dnf/protected.d")).unwrap();
        fs::write(env.path("etc/dnf/protected.d/systemd.conf"), "systemd\nsystemd-udev\n").unwrap();
        fs::write(env.path("etc/dnf/protected.d/README"), "not-a-package\n").unwrap();
        let names = dnf_protected(&env);
        assert!(names.contains("systemd") && names.contains("systemd-udev"));
        assert!(!names.contains("not-a-package"));
    }
}
