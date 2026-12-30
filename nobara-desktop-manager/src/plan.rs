//! What a switch installs and removes, and the checks on DNF's stored
//! transaction. Pure functions: no commands run here.

use crate::{expand, glob_match, installed_desktops, nevra_name, parse_list, Desktop};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

/// The package lists in the data directory
#[derive(Clone, Debug, Default)]
pub struct Lists {
    pub install: BTreeMap<Desktop, Vec<String>>,
    pub remove: BTreeMap<Desktop, Vec<String>>,
    pub protected: Vec<String>,
}

impl Lists {
    /// Reads `desktops/<id>.install`, `desktops/<id>.remove` and
    /// `protected.list`. Every file must exist and every install list must
    /// name at least one package.
    pub fn load(data_dir: &Path) -> Result<Lists, String> {
        let read = |path: &Path| {
            fs::read_to_string(path)
                .map(|text| parse_list(&text))
                .map_err(|error| format!("Could not read {}: {error}", path.display()))
        };
        let mut lists = Lists {
            protected: read(&data_dir.join("protected.list"))?,
            ..Lists::default()
        };
        for desktop in Desktop::ALL {
            let install = read(&data_dir.join(format!("desktops/{}.install", desktop.id())))?;
            if install.is_empty() {
                return Err(format!("desktops/{}.install lists no packages", desktop.id()));
            }
            lists.install.insert(desktop, install);
            lists.remove.insert(
                desktop,
                read(&data_dir.join(format!("desktops/{}.remove", desktop.id())))?,
            );
        }
        if lists.protected.is_empty() {
            return Err("protected.list lists no packages".to_string());
        }
        Ok(lists)
    }

    pub fn install(&self, desktop: Desktop) -> &[String] {
        self.install.get(&desktop).map_or(&[], Vec::as_slice)
    }

    pub fn remove(&self, desktop: Desktop) -> &[String] {
        self.remove.get(&desktop).map_or(&[], Vec::as_slice)
    }
}

/// What a switch asks DNF for
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Request {
    pub target: Desktop,
    /// The installed desktops the switch removes
    pub leaving: Vec<Desktop>,
    /// The target's packages (DNF skips names no repository has)
    pub install: Vec<String>,
    /// Installed packages of the desktops being left
    pub remove: Vec<String>,
    /// Packages on a remove list that stay because they are protected
    pub kept: Vec<String>,
}

impl Request {
    /// Nothing to install or remove: the target is the only desktop
    pub fn is_empty(&self, installed: &BTreeSet<String>) -> bool {
        self.remove.is_empty() && self.install.iter().all(|name| installed.contains(name))
    }
}

/// The request for switching to `target`: install its packages, remove the
/// other installed desktops' packages, except packages the target installs
/// and protected packages
pub fn request(
    target: Desktop,
    installed: &BTreeSet<String>,
    lists: &Lists,
    protected: &BTreeSet<String>,
) -> Request {
    let leaving: Vec<Desktop> = installed_desktops(installed)
        .into_iter()
        .filter(|desktop| *desktop != target)
        .collect();
    let install = lists.install(target).to_vec();
    let target_names: BTreeSet<&str> = install.iter().map(String::as_str).collect();
    let mut remove = BTreeSet::new();
    for desktop in &leaving {
        remove.extend(expand(lists.remove(*desktop), installed));
    }
    remove.retain(|name: &String| !target_names.contains(name.as_str()));
    let kept: Vec<String> = remove
        .iter()
        .filter(|name| is_protected(name, protected, &lists.protected))
        .cloned()
        .collect();
    remove.retain(|name| !kept.contains(name));
    Request {
        target,
        leaving,
        install,
        remove: remove.into_iter().collect(),
        kept,
    }
}

/// A package is protected when it is in the protected set (names found on
/// the system) or matches a protected pattern
pub fn is_protected(name: &str, protected: &BTreeSet<String>, patterns: &[String]) -> bool {
    protected.contains(name) || patterns.iter().any(|pattern| glob_match(pattern, name))
}

/// The `dnf5` arguments that resolve and download the request into
/// `store_dir` without running it
pub fn dnf_store_args(request: &Request, protected: &BTreeSet<String>, store_dir: &Path) -> Vec<String> {
    let mut args = vec![
        "-y".to_string(),
        "do".to_string(),
        "--allowerasing".to_string(),
        "--skip-unavailable".to_string(),
        "--setopt=clean_requirements_on_remove=True".to_string(),
        format!(
            "--setopt=protected_packages={}",
            protected.iter().cloned().collect::<Vec<_>>().join(",")
        ),
        format!("--store={}", store_dir.display()),
        "--action=install".to_string(),
    ];
    args.extend(request.install.iter().cloned());
    if !request.remove.is_empty() {
        args.push("--action=remove".to_string());
        args.extend(request.remove.iter().cloned());
    }
    args
}

/// One package in DNF's stored transaction (`transaction.json`)
#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
pub struct StoredPackage {
    pub nevra: String,
    pub action: String,
    #[serde(default)]
    pub reason: String,
}

#[derive(Deserialize)]
struct StoredTransaction {
    #[serde(default)]
    rpms: Vec<StoredPackage>,
}

pub fn parse_transaction(json: &str) -> Result<Vec<StoredPackage>, String> {
    serde_json::from_str::<StoredTransaction>(json)
        .map(|transaction| transaction.rpms)
        .map_err(|error| format!("Could not read DNF's stored transaction: {error}"))
}

/// What a stored transaction does, by NEVRA, sorted
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Outcome {
    /// New packages, and new versions of installed ones
    pub install: Vec<String>,
    /// Packages that end up not installed
    pub remove: Vec<String>,
}

const INSTALLING: &[&str] = &["Install", "Upgrade", "Downgrade", "Reinstall"];
const REMOVING: &[&str] = &["Remove", "Replaced", "Obsoleted"];

pub fn outcome(packages: &[StoredPackage]) -> Outcome {
    let installed_names: BTreeSet<&str> = packages
        .iter()
        .filter(|package| INSTALLING.contains(&package.action.as_str()))
        .map(|package| nevra_name(&package.nevra))
        .collect();
    let mut result = Outcome::default();
    for package in packages {
        if INSTALLING.contains(&package.action.as_str()) {
            result.install.push(package.nevra.clone());
        } else if REMOVING.contains(&package.action.as_str())
            // An old version replaced by a new one is not a removal
            && !installed_names.contains(nevra_name(&package.nevra))
        {
            result.remove.push(package.nevra.clone());
        }
    }
    result.install.sort();
    result.install.dedup();
    result.remove.sort();
    result.remove.dedup();
    result
}

/// Refuses a transaction that removes a protected package or leaves the
/// target's login screen uninstalled
pub fn check(
    outcome: &Outcome,
    target: Desktop,
    installed: &BTreeSet<String>,
    protected: &BTreeSet<String>,
    patterns: &[String],
) -> Result<(), String> {
    let removed: BTreeSet<&str> = outcome.remove.iter().map(|nevra| nevra_name(nevra)).collect();
    let protected_removed: Vec<&str> = removed
        .iter()
        .copied()
        .filter(|name| is_protected(name, protected, patterns))
        .collect();
    if !protected_removed.is_empty() {
        return Err(format!(
            "The switch would remove packages the system needs to start or to drive its graphics, so it was stopped: {}",
            protected_removed.join(", ")
        ));
    }
    let login = target.login_package();
    let has_login = outcome.install.iter().any(|nevra| nevra_name(nevra) == login)
        || (installed.contains(login) && !removed.contains(login));
    if !has_login {
        return Err(format!(
            "The {} login screen ({login}) is not available from the enabled repositories, so the switch was stopped.",
            target.name()
        ));
    }
    Ok(())
}

/// A checked plan, kept between `plan` and `apply` and shown in the app
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Summary {
    pub target: String,
    /// Unix time the plan was made
    pub created: u64,
    pub leaving: Vec<String>,
    /// Whether there is a stored transaction to run; without one the switch
    /// only changes the login screen
    pub transaction: bool,
    pub install: Vec<String>,
    pub remove: Vec<String>,
    pub kept: Vec<String>,
    pub login_from: Option<String>,
    pub login_to: String,
}

/// The result of the last switch, written by the switch service
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct SwitchResult {
    pub target: String,
    pub ok: bool,
    pub message: String,
    /// Unix time the switch ended
    pub finished: u64,
    /// The service restarts the computer
    #[serde(default)]
    pub restarting: bool,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set(names: &[&str]) -> BTreeSet<String> {
        names.iter().map(|name| name.to_string()).collect()
    }

    fn strings(names: &[&str]) -> Vec<String> {
        names.iter().map(|name| name.to_string()).collect()
    }

    fn lists() -> Lists {
        let mut lists = Lists {
            protected: strings(&["kernel*", "mesa-*", "*nvidia*", "systemd"]),
            ..Lists::default()
        };
        lists.install.insert(Desktop::Tessel, strings(&["tessel-meta"]));
        lists
            .install
            .insert(Desktop::Kde, strings(&["plasma-workspace", "plasma-login-manager", "konsole"]));
        lists
            .install
            .insert(Desktop::Gnome, strings(&["gnome-shell", "gdm", "ptyxis"]));
        lists
            .remove
            .insert(Desktop::Tessel, strings(&["tessel-*", "greetd", "ptyxis"]));
        lists
            .remove
            .insert(Desktop::Kde, strings(&["plasma-*", "konsole", "sddm"]));
        lists
            .remove
            .insert(Desktop::Gnome, strings(&["gnome-shell", "gdm", "mesa-dri-drivers"]));
        lists
    }

    #[test]
    fn switching_from_tessel_to_kde_removes_tessel() {
        let installed = set(&["tessel-meta", "tessel-wc", "tessel-session", "greetd", "ptyxis", "mesa-dri-drivers"]);
        let request = request(Desktop::Kde, &installed, &lists(), &BTreeSet::new());
        assert_eq!(request.leaving, vec![Desktop::Tessel]);
        assert_eq!(request.install, strings(&["plasma-workspace", "plasma-login-manager", "konsole"]));
        assert_eq!(
            request.remove,
            strings(&["greetd", "ptyxis", "tessel-meta", "tessel-session", "tessel-wc"])
        );
        assert!(request.kept.is_empty());
    }

    #[test]
    fn the_new_desktop_keeps_what_it_installs_too() {
        // GNOME uses Ptyxis as well
        let installed = set(&["tessel-wc", "greetd", "ptyxis"]);
        let request = request(Desktop::Gnome, &installed, &lists(), &BTreeSet::new());
        assert_eq!(request.remove, strings(&["greetd", "tessel-wc"]));
    }

    #[test]
    fn protected_packages_on_a_remove_list_stay() {
        let installed = set(&["gnome-shell", "gdm", "mesa-dri-drivers"]);
        let request = request(Desktop::Tessel, &installed, &lists(), &BTreeSet::new());
        assert_eq!(request.leaving, vec![Desktop::Gnome]);
        assert_eq!(request.remove, strings(&["gdm", "gnome-shell"]));
        assert_eq!(request.kept, strings(&["mesa-dri-drivers"]));
    }

    #[test]
    fn keeping_one_of_several_desktops_removes_the_others() {
        let installed = set(&["tessel-wc", "plasma-workspace", "konsole", "gnome-shell", "gdm"]);
        let request = request(Desktop::Kde, &installed, &lists(), &set(&["gdm"]));
        assert_eq!(request.leaving, vec![Desktop::Tessel, Desktop::Gnome]);
        // konsole and plasma-workspace are KDE's own; gdm is protected here
        assert_eq!(request.remove, strings(&["gnome-shell", "tessel-wc"]));
        assert_eq!(request.kept, strings(&["gdm"]));
    }

    #[test]
    fn an_only_desktop_has_nothing_to_do() {
        let installed = set(&["tessel-meta", "tessel-wc"]);
        let request = request(Desktop::Tessel, &installed, &lists(), &BTreeSet::new());
        assert!(request.leaving.is_empty());
        assert!(request.is_empty(&installed));
        assert!(!request.is_empty(&set(&["tessel-wc"])));
    }

    #[test]
    fn dnf_is_asked_to_store_the_transaction_with_protection() {
        let request = Request {
            target: Desktop::Kde,
            leaving: vec![Desktop::Tessel],
            install: strings(&["plasma-workspace"]),
            remove: strings(&["tessel-wc"]),
            kept: Vec::new(),
        };
        let args = dnf_store_args(&request, &set(&["bluez", "systemd"]), Path::new("/var/lib/x/plan"));
        assert_eq!(
            args,
            strings(&[
                "-y",
                "do",
                "--allowerasing",
                "--skip-unavailable",
                "--setopt=clean_requirements_on_remove=True",
                "--setopt=protected_packages=bluez,systemd",
                "--store=/var/lib/x/plan",
                "--action=install",
                "plasma-workspace",
                "--action=remove",
                "tessel-wc",
            ])
        );
    }

    const TRANSACTION: &str = r#"{
      "rpms": [
        {"nevra": "plasma-workspace-6.8.4-1.fc44.x86_64", "action": "Install", "reason": "User", "repo_id": "@stored_transaction(nobara)"},
        {"nevra": "plasma-login-manager-6.8.4-1.fc44.x86_64", "action": "Install", "reason": "User"},
        {"nevra": "mesa-libGL-25.2.0-2.fc44.x86_64", "action": "Upgrade", "reason": "Dependency"},
        {"nevra": "mesa-libGL-25.1.0-1.fc44.x86_64", "action": "Replaced", "reason": "Dependency"},
        {"nevra": "tessel-wc-0.20.2-7.fc44.x86_64", "action": "Remove", "reason": "User"},
        {"nevra": "wlr-randr-0.5.0-3.fc44.x86_64", "action": "Remove", "reason": "Clean"}
      ],
      "version": "1.0"
    }"#;

    #[test]
    fn stored_transactions_are_read() {
        let packages = parse_transaction(TRANSACTION).unwrap();
        assert_eq!(packages.len(), 6);
        let result = outcome(&packages);
        assert_eq!(
            result.install,
            strings(&[
                "mesa-libGL-25.2.0-2.fc44.x86_64",
                "plasma-login-manager-6.8.4-1.fc44.x86_64",
                "plasma-workspace-6.8.4-1.fc44.x86_64",
            ])
        );
        // The replaced mesa-libGL is an upgrade, not a removal
        assert_eq!(
            result.remove,
            strings(&["tessel-wc-0.20.2-7.fc44.x86_64", "wlr-randr-0.5.0-3.fc44.x86_64"])
        );
        assert!(parse_transaction("not json").is_err());
    }

    #[test]
    fn a_transaction_removing_a_protected_package_is_refused() {
        let patterns = strings(&["*nvidia*"]);
        let mut result = outcome(&parse_transaction(TRANSACTION).unwrap());
        assert_eq!(check(&result, Desktop::Kde, &BTreeSet::new(), &BTreeSet::new(), &patterns), Ok(()));
        result.remove.push("xorg-x11-drv-nvidia-590.1-1.fc44.x86_64".to_string());
        let error = check(&result, Desktop::Kde, &BTreeSet::new(), &BTreeSet::new(), &patterns).unwrap_err();
        assert!(error.contains("xorg-x11-drv-nvidia"), "{error}");
        // A protected name found on the system (a driver file's owner)
        result.remove.pop();
        result.remove.push("libfoo-dri-1-1.fc44.x86_64".to_string());
        let error = check(&result, Desktop::Kde, &BTreeSet::new(), &set(&["libfoo-dri"]), &patterns).unwrap_err();
        assert!(error.contains("libfoo-dri"), "{error}");
    }

    #[test]
    fn a_transaction_without_the_login_screen_is_refused() {
        let result = Outcome {
            install: strings(&["gnome-shell-50.6-1.fc44.x86_64"]),
            remove: Vec::new(),
        };
        let error = check(&result, Desktop::Gnome, &BTreeSet::new(), &BTreeSet::new(), &[]).unwrap_err();
        assert!(error.contains("gdm"), "{error}");
        // Already installed and staying is fine
        assert_eq!(check(&result, Desktop::Gnome, &set(&["gdm"]), &BTreeSet::new(), &[]), Ok(()));
        // Installed but removed is not
        let removing = Outcome {
            install: Vec::new(),
            remove: strings(&["gdm-1:50.3-1.fc44.x86_64"]),
        };
        assert!(check(&removing, Desktop::Gnome, &set(&["gdm"]), &BTreeSet::new(), &[]).is_err());
    }

    #[test]
    fn the_packaged_lists_load_and_protect_what_must_stay() {
        let data = Path::new(env!("CARGO_MANIFEST_DIR")).join("data");
        let lists = Lists::load(&data).unwrap();
        assert_eq!(lists.install(Desktop::Tessel), strings(&["tessel-meta"]));
        assert!(lists.install(Desktop::Kde).contains(&"plasma-login-manager".to_string()));
        assert!(lists.install(Desktop::Gnome).contains(&"gdm".to_string()));
        for name in [
            "kernel-core",
            "linux-firmware",
            "amd-gpu-firmware",
            "grub2-efi-x64",
            "shim-x64",
            "systemd",
            "systemd-udev",
            "glibc",
            "util-linux",
            "dnf5",
            "sudo",
            "mesa-dri-drivers",
            "mesa-vulkan-drivers",
            "vulkan-loader",
            "libglvnd-egl",
            "xorg-x11-drv-nvidia",
            "nvidia-settings",
            "akmod-nvidia",
            "kmod-nvidia-7.1.4-200.nobara.fc44.x86_64",
            "xorg-x11-server-Xwayland",
            "libva",
            "intel-media-driver",
            "NetworkManager",
            "pipewire",
            "nobara-welcome",
            "fuse-libs",
            "fuse",
            "fuse3-libs",
            "google-noto-color-emoji-fonts",
        ] {
            assert!(is_protected(name, &BTreeSet::new(), &lists.protected), "{name} is not protected");
        }
        // Each desktop's own login screen and shell are removable
        for name in [
            "tessel-login",
            "tessel-wc",
            "greetd",
            "plasma-workspace",
            "plasma-login-manager",
            "sddm",
            "kwin",
            "pam-kwallet",
            "polkit-kde",
            "gnome-shell",
            "gdm",
            "mutter",
        ] {
            assert!(!is_protected(name, &BTreeSet::new(), &lists.protected), "{name} is protected");
        }
        // Each desktop's remove list covers its login screen
        let check_removes = |desktop: Desktop, name: &str| {
            assert!(
                lists.remove(desktop).iter().any(|pattern| glob_match(pattern, name)),
                "{} does not remove {name}",
                desktop.id()
            );
        };
        check_removes(Desktop::Tessel, "tessel-login");
        check_removes(Desktop::Tessel, "greetd");
        check_removes(Desktop::Kde, "plasma-login-manager");
        check_removes(Desktop::Kde, "sddm");
        check_removes(Desktop::Kde, "plasma-workspace");
        check_removes(Desktop::Gnome, "gdm");
        check_removes(Desktop::Gnome, "gnome-shell");
        // No remove list names a protected package by name
        for desktop in Desktop::ALL {
            for pattern in lists.remove(desktop) {
                if !pattern.contains(['*', '?']) {
                    assert!(
                        !is_protected(pattern, &BTreeSet::new(), &lists.protected),
                        "{}.remove names protected {pattern}",
                        desktop.id()
                    );
                }
            }
        }
    }
}
