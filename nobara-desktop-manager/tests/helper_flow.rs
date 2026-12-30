//! The helper's plan → apply → run flow on a scratch root, with stand-in
//! rpm, dnf5, systemctl, systemd-run and wall scripts. Nothing here touches
//! the real system: every path comes from the test's Env.

use ndm::helper;
use ndm::plan::Summary;
use ndm::system::{current_login_unit, Env};
use ndm::Desktop;
use std::fs;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::{Path, PathBuf};

/// Tests write and run stand-in scripts; one at a time, or a script being
/// written while another test forks fails to run ("text file busy")
static SERIAL: std::sync::Mutex<()> = std::sync::Mutex::new(());

fn serial() -> std::sync::MutexGuard<'static, ()> {
    SERIAL.lock().unwrap_or_else(|poisoned| poisoned.into_inner())
}

struct Rig {
    env: Env,
    base: PathBuf,
}

const TESSEL_INSTALLED: &[&str] = &[
    "bash",
    "systemd",
    "kernel-core",
    "mesa-dri-drivers",
    "libfoo-driver",
    "tessel-meta",
    "tessel-wc",
    "tessel-session",
    "tessel-login",
    "greetd",
    "ptyxis",
    "wlr-randr",
];

fn script(path: &Path, body: &str) {
    fs::write(path, format!("#!/bin/bash\n{body}")).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).unwrap();
}

impl Rig {
    fn new(name: &str, installed: &[&str]) -> Rig {
        let base = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("ndm-flow").join(name);
        let _ = fs::remove_dir_all(&base);
        let root = base.join("root");
        let bin = base.join("bin");
        for dir in [
            "etc/systemd/system",
            "usr/lib/systemd/system",
            "etc/dnf/protected.d",
            "usr/lib64/dri",
            "var/lib/nobara-desktop-manager",
            "var/log",
        ] {
            fs::create_dir_all(root.join(dir)).unwrap();
        }
        fs::create_dir_all(&bin).unwrap();
        fs::write(root.join("etc/dnf/protected.d/systemd.conf"), "systemd\n").unwrap();
        fs::write(root.join("usr/lib64/dri/foo_dri.so"), "").unwrap();
        fs::write(base.join("installed"), installed.join("\n") + "\n").unwrap();
        let b = base.display();
        let r = root.display();
        // rpm: -qa lists the installed file; -qf knows one driver file
        script(
            &bin.join("rpm"),
            &format!(
                "if [ \"$1\" = -qa ]; then cat '{b}/installed'; exit 0; fi\n\
                 if [ \"$1\" = -qf ]; then shift 3; rc=0; for f in \"$@\"; do\n\
                   case \"$f\" in *foo_dri.so) echo libfoo-driver ;; *) echo \"file $f is not owned by any package\"; rc=1 ;; esac\n\
                 done; exit $rc; fi\nexit 1\n"
            ),
        );
        // dnf5: "do" records its arguments and stores the fixture transaction
        // (or fails); "replay" applies the fixture's hook
        script(
            &bin.join("dnf5"),
            &format!(
                "echo \"$*\" >> '{b}/dnf-calls'\n\
                 if [ \"$2\" = do ]; then\n\
                   [ -e '{b}/fail-plan' ] && {{ echo 'Problem: conflicting requests' >&2; exit 1; }}\n\
                   for a in \"$@\"; do case \"$a\" in --store=*) store=${{a#--store=}} ;; esac; done\n\
                   [ -e '{b}/transaction.json' ] || {{ echo 'Nothing to do.'; exit 0; }}\n\
                   mkdir -p \"$store/packages\" && cp '{b}/transaction.json' \"$store/transaction.json\"; touch \"$store/packages/a-1-1.x86_64.rpm\" \"$store/packages/b-1-1.x86_64.rpm\"; echo 'Complete!'; exit 0\n\
                 fi\n\
                 if [ \"$2\" = replay ]; then\n\
                   [ -e '{b}/fail-replay' ] && {{ echo 'Transaction failed' >&2; exit 1; }}\n\
                   [ -x '{b}/replay-hook' ] && '{b}/replay-hook'; echo 'Complete!'; exit 0\n\
                 fi\nexit 1\n"
            ),
        );
        // systemctl: records calls; enable --force manages the
        // display-manager link like the real one; nothing is ever active
        script(
            &bin.join("systemctl"),
            &format!(
                "echo \"$*\" >> '{b}/systemctl-calls'\n\
                 link='{r}/etc/systemd/system/display-manager.service'\n\
                 case \"$1\" in\n\
                   is-active) echo inactive; exit 3 ;;\n\
                   enable) [ -e '{r}/usr/lib/systemd/system/'\"$3\" ] || exit 1; rm -f \"$link\"; ln -s '{r}/usr/lib/systemd/system/'\"$3\" \"$link\" ;;\n\
                 esac\nexit 0\n"
            ),
        );
        // rpmkeys: every package is signed unless bad-signature names one.
        // Like rpm on a Russian system, it says "ОК" unless run untranslated.
        script(
            &bin.join("rpmkeys"),
            &format!(
                "case \"$LC_ALL\" in C|C.UTF-8) ok=OK ;; *) ok=ОК ;; esac\n\
                 shift; for f in \"$@\"; do\n\
                   if [ -e '{b}/bad-signature' ] && [ \"$(basename \"$f\")\" = \"$(cat '{b}/bad-signature')\" ]; then echo \"$f: digests SIGNATURES NOT OK\"; else echo \"$f: digests signatures $ok\"; fi\n\
                 done\n"
            ),
        );
        script(&bin.join("systemd-run"), &format!("echo \"$*\" >> '{b}/systemd-run-calls'\n"));
        script(&bin.join("wall"), &format!("echo \"$*\" >> '{b}/wall-calls'\n"));
        let env = Env {
            root: root.clone(),
            data_dir: PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("data"),
            state_dir: root.join("var/lib/nobara-desktop-manager"),
            log_file: root.join("var/log/nobara-desktop-manager.log"),
            rpm: bin.join("rpm"),
            rpmkeys: bin.join("rpmkeys"),
            dnf: bin.join("dnf5"),
            systemctl: bin.join("systemctl"),
            systemd_run: bin.join("systemd-run"),
            wall: bin.join("wall"),
            glib_compile_schemas: bin.join("missing"),
            helper: PathBuf::from("/usr/libexec/nobara-desktop-manager-helper"),
            restart_delay: 0,
            poll_ms: 100,
        };
        Rig { env, base }
    }

    fn unit(&self, unit: &str) {
        fs::write(self.env.path("usr/lib/systemd/system").join(unit), "[Unit]\n").unwrap();
    }

    fn login(&self, unit: &str) {
        symlink(
            self.env.path("usr/lib/systemd/system").join(unit),
            self.env.path("etc/systemd/system/display-manager.service"),
        )
        .unwrap();
    }

    fn transaction(&self, packages: &[(&str, &str)]) {
        let rpms: Vec<String> = packages
            .iter()
            .map(|(nevra, action)| format!(r#"{{"nevra":"{nevra}","action":"{action}","reason":"User"}}"#))
            .collect();
        fs::write(
            self.base.join("transaction.json"),
            format!(r#"{{"rpms":[{}],"version":"1.0"}}"#, rpms.join(",")),
        )
        .unwrap();
    }

    /// What the stored transaction does to the scratch system when replayed
    fn on_replay(&self, body: &str) {
        script(&self.base.join("replay-hook"), body);
    }

    fn calls(&self, name: &str) -> String {
        fs::read_to_string(self.base.join(name)).unwrap_or_default()
    }

    fn plan(&self, target: Desktop) -> Result<Summary, String> {
        let mut out = Vec::new();
        let result = helper::plan(&self.env, target, &mut out);
        let text = String::from_utf8_lossy(&out);
        if let Ok(summary) = &result {
            let line = text.lines().last().unwrap();
            let json = line.strip_prefix(helper::PLAN_PREFIX).expect("the last line is the plan");
            assert_eq!(&serde_json::from_str::<Summary>(json).unwrap(), summary);
        }
        result
    }

    /// apply follows the log while "the service" (run, here on a thread,
    /// started once systemd-run was called) does the switch
    fn apply(&self, target: Desktop, restart: bool) -> (Result<ndm::plan::SwitchResult, String>, String) {
        let env = self.env.clone();
        let started = self.base.join("systemd-run-calls");
        let service = std::thread::spawn(move || {
            for _ in 0..100 {
                if started.exists() {
                    return Some(helper::run(&env, target, restart));
                }
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
            None
        });
        let mut out = Vec::new();
        let result = helper::apply(&self.env, target, restart, &mut out);
        let _ = service.join();
        (result, String::from_utf8_lossy(&out).into_owned())
    }
}

const TESSEL_TO_KDE: &[(&str, &str)] = &[
    ("plasma-workspace-6.8.4-1.fc44.x86_64", "Install"),
    ("plasma-login-manager-6.8.4-1.fc44.x86_64", "Install"),
    ("konsole-26.04.3-1.fc44.x86_64", "Install"),
    ("tessel-meta-0.1.0-7.fc44.noarch", "Remove"),
    ("tessel-wc-0.20.2-7.fc44.x86_64", "Remove"),
    ("tessel-session-0.1.0-6.fc44.x86_64", "Remove"),
    ("tessel-login-0.1.0-12.fc44.x86_64", "Remove"),
    ("greetd-0.10.3-6.fc44.x86_64", "Remove"),
    ("ptyxis-49.2-1.fc44.x86_64", "Remove"),
    ("wlr-randr-0.5.0-3.fc44.x86_64", "Remove"),
];

fn tessel_rig(name: &str) -> Rig {
    let rig = Rig::new(name, TESSEL_INSTALLED);
    rig.unit("tessel-login.service");
    rig.unit("greetd.service");
    rig.login("tessel-login.service");
    rig
}

#[test]
fn tessel_to_kde_plans_switches_the_login_screen_and_restarts() {
    let _serial = serial();
    let rig = tessel_rig("tessel-to-kde");
    rig.transaction(TESSEL_TO_KDE);
    let root = rig.env.root.display().to_string();
    rig.on_replay(&format!(
        "rm -f '{root}/usr/lib/systemd/system/tessel-login.service' '{root}/usr/lib/systemd/system/greetd.service'\n\
         touch '{root}/usr/lib/systemd/system/plasmalogin.service'\n"
    ));

    let summary = rig.plan(Desktop::Kde).unwrap();
    assert_eq!(summary.target, "kde");
    assert_eq!(summary.leaving, vec!["tessel"]);
    assert!(summary.transaction);
    assert_eq!(summary.install.len(), 3);
    assert_eq!(summary.remove.len(), 7);
    assert_eq!(summary.login_from.as_deref(), Some("tessel-login.service"));
    assert_eq!(summary.login_to, "plasmalogin.service");

    // DNF was asked to remove Tessel and to protect the system's packages:
    // patterns, DNF's own list and the owner of a driver file
    let dnf = rig.calls("dnf-calls");
    assert!(dnf.contains("--action=remove greetd ptyxis tessel-login tessel-meta tessel-session tessel-wc"), "{dnf}");
    assert!(!dnf.contains("--action=remove mesa"), "{dnf}");
    let protected = dnf
        .split_whitespace()
        .find_map(|word| word.strip_prefix("--setopt=protected_packages="))
        .unwrap();
    for name in ["bash", "systemd", "kernel-core", "mesa-dri-drivers", "libfoo-driver"] {
        assert!(protected.split(',').any(|p| p == name), "{name} not protected: {protected}");
    }
    assert!(!protected.split(',').any(|p| p.starts_with("tessel")), "{protected}");

    let (result, out) = rig.apply(Desktop::Kde, true);
    let result = result.unwrap();
    assert!(result.ok && result.restarting, "{result:?}");
    assert!(out.contains(helper::RESULT_PREFIX), "{out}");
    assert!(out.contains("=== Switching to KDE Plasma ==="), "{out}");
    let run = rig.calls("systemd-run-calls");
    assert!(run.contains("--unit=nobara-desktop-manager-switch.service"), "{run}");
    assert!(run.contains("nobara-desktop-manager-helper run kde --restart"), "{run}");
    assert!(rig.calls("dnf-calls").contains("-y replay"));
    assert_eq!(current_login_unit(&rig.env).as_deref(), Some("plasmalogin.service"));
    let systemctl = rig.calls("systemctl-calls");
    assert!(systemctl.contains("set-default graphical.target"), "{systemctl}");
    assert!(systemctl.trim_end().ends_with("reboot"), "{systemctl}");
    assert!(rig.calls("wall-calls").contains("Switched to KDE Plasma"));
    // The plan and its packages are gone
    assert!(!rig.env.summary_file().exists());
    assert!(!rig.env.store_dir().exists());
}

#[test]
fn a_plan_that_removes_a_protected_package_is_refused() {
    let _serial = serial();
    let rig = tessel_rig("protected");
    let mut packages = TESSEL_TO_KDE.to_vec();
    packages.push(("kernel-core-7.1.4-200.nobara.fc44.x86_64", "Remove"));
    rig.transaction(&packages);
    let error = rig.plan(Desktop::Kde).unwrap_err();
    assert!(error.contains("kernel-core") && error.contains("Nothing was changed"), "{error}");
    assert!(!rig.env.summary_file().exists());
    assert!(!rig.env.store_dir().exists());
    // The driver package found by its file is protected as well
    let mut packages = TESSEL_TO_KDE.to_vec();
    packages.push(("libfoo-driver-1.0-1.fc44.x86_64", "Remove"));
    rig.transaction(&packages);
    assert!(rig.plan(Desktop::Kde).unwrap_err().contains("libfoo-driver"));
}

#[test]
fn a_plan_with_an_unsigned_package_is_refused() {
    let _serial = serial();
    let rig = tessel_rig("unsigned");
    rig.transaction(TESSEL_TO_KDE);
    fs::write(rig.base.join("bad-signature"), "b-1-1.x86_64.rpm").unwrap();
    let error = rig.plan(Desktop::Kde).unwrap_err();
    assert!(error.contains("not signed") && error.contains("b-1-1.x86_64.rpm"), "{error}");
    assert!(!error.contains("a-1-1"), "{error}");
    assert!(!rig.env.summary_file().exists());
    assert!(!rig.env.store_dir().exists());
}

#[test]
fn a_plan_without_the_new_login_screen_is_refused() {
    let _serial = serial();
    let rig = tessel_rig("no-login-screen");
    let packages: Vec<_> = TESSEL_TO_KDE
        .iter()
        .copied()
        .filter(|(nevra, _)| !nevra.starts_with("plasma-login-manager"))
        .collect();
    rig.transaction(&packages);
    let error = rig.plan(Desktop::Kde).unwrap_err();
    assert!(error.contains("plasma-login-manager"), "{error}");
}

#[test]
fn dnf_failing_to_resolve_changes_nothing() {
    let _serial = serial();
    let rig = tessel_rig("dnf-fails");
    fs::write(rig.base.join("fail-plan"), "").unwrap();
    let error = rig.plan(Desktop::Gnome).unwrap_err();
    assert!(error.contains("Nothing was changed"), "{error}");
    assert!(!rig.env.summary_file().exists());
}

#[test]
fn a_plan_only_applies_to_its_own_desktop() {
    let _serial = serial();
    let rig = tessel_rig("wrong-target");
    rig.transaction(TESSEL_TO_KDE);
    rig.plan(Desktop::Kde).unwrap();
    let mut out = Vec::new();
    let error = helper::apply(&rig.env, Desktop::Gnome, false, &mut out).unwrap_err();
    assert!(error.contains("is for KDE Plasma"), "{error}");
    assert!(rig.calls("systemd-run-calls").is_empty());
    // discard forgets it
    helper::discard(&rig.env).unwrap();
    assert!(helper::apply(&rig.env, Desktop::Kde, false, &mut out).is_err());
}

#[test]
fn a_failed_replay_keeps_a_working_login_screen_and_does_not_restart() {
    let _serial = serial();
    let rig = tessel_rig("replay-fails");
    rig.transaction(TESSEL_TO_KDE);
    rig.plan(Desktop::Kde).unwrap();
    fs::write(rig.base.join("fail-replay"), "").unwrap();
    let (result, _) = rig.apply(Desktop::Kde, true);
    let error = result.unwrap_err();
    assert!(error.contains("failed"), "{error}");
    assert_eq!(current_login_unit(&rig.env).as_deref(), Some("tessel-login.service"));
    assert!(!rig.calls("systemctl-calls").contains("reboot"));
    let result: ndm::plan::SwitchResult =
        serde_json::from_str(&fs::read_to_string(rig.env.result_file()).unwrap()).unwrap();
    assert!(!result.ok);
}

#[test]
fn a_replay_that_removed_the_old_login_screen_falls_back_to_one_that_exists() {
    let _serial = serial();
    let rig = tessel_rig("replay-half");
    rig.unit("gdm.service");
    rig.transaction(TESSEL_TO_KDE);
    rig.plan(Desktop::Kde).unwrap();
    fs::write(rig.base.join("fail-replay"), "").unwrap();
    // The failed transaction got as far as removing Tessel's login screen
    fs::remove_file(rig.env.path("usr/lib/systemd/system/tessel-login.service")).unwrap();
    let (result, _) = rig.apply(Desktop::Kde, false);
    assert!(result.is_err());
    assert_eq!(current_login_unit(&rig.env).as_deref(), Some("gdm.service"));
}

#[test]
fn the_only_desktop_cannot_be_switched_to_but_its_login_screen_can_be_fixed() {
    let _serial = serial();
    let rig = tessel_rig("only-desktop");
    let error = rig.plan(Desktop::Tessel).unwrap_err();
    assert!(error.contains("already the only desktop"), "{error}");
    assert!(rig.calls("dnf-calls").is_empty());

    // Tessel installed, but the login screen is greetd's own
    let rig = Rig::new("wrong-login", TESSEL_INSTALLED);
    rig.unit("tessel-login.service");
    rig.unit("greetd.service");
    rig.login("greetd.service");
    let summary = rig.plan(Desktop::Tessel).unwrap();
    assert!(!summary.transaction);
    assert_eq!(summary.login_to, "tessel-login.service");
    let (result, _) = rig.apply(Desktop::Tessel, false);
    assert!(result.unwrap().ok);
    assert!(!rig.calls("dnf-calls").contains("replay"));
    assert_eq!(current_login_unit(&rig.env).as_deref(), Some("tessel-login.service"));
    assert!(rig.calls("systemctl-calls").contains("disable greetd.service"));
}

#[test]
fn the_command_line_checks_its_arguments() {
    let _serial = serial();
    let rig = tessel_rig("command-line");
    let mut out = Vec::new();
    let args = |words: &[&str]| words.iter().map(|w| w.to_string()).collect::<Vec<_>>();
    assert_eq!(helper::main_with(&rig.env, &args(&["plan", "xfce"]), &mut out), 1);
    assert!(String::from_utf8_lossy(&out).contains("Unknown desktop 'xfce'"));
    assert_eq!(helper::main_with(&rig.env, &args(&["plan"]), &mut out), 2);
    assert_eq!(helper::main_with(&rig.env, &args(&["apply", "kde", "--now"]), &mut out), 2);
    assert_eq!(helper::main_with(&rig.env, &args(&["discard"]), &mut out), 0);
}
