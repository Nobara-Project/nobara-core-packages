//! Nobara Desktop Manager: switches a Nobara system between the Tessel, KDE
//! Plasma and GNOME desktops.
//!
//! A switch has two steps, both run as root by the helper
//! (`nobara-desktop-manager-helper`, through pkexec):
//!
//! 1. **plan**: works out which packages to install and remove, asks DNF to
//!    resolve and download that transaction without running it
//!    (`dnf5 do --store`), and checks the stored transaction: it must not
//!    remove a protected package (boot, base system, drivers), and it must
//!    install the new desktop's login screen. Nothing on the system changes.
//! 2. **apply**: runs exactly the stored transaction (`dnf5 replay`) in a
//!    transient system service, so it finishes even when removing the old
//!    login screen ends the user's session, then switches the login screen
//!    (display-manager.service) to the new desktop's.
//!
//! The library holds everything the GUI and the helper share; the helper's
//! commands are in [`helper`].

pub mod helper;
pub mod plan;
pub mod system;

use std::collections::BTreeSet;

/// The desktops the manager switches between
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Desktop {
    Tessel,
    Kde,
    Gnome,
}

impl Desktop {
    pub const ALL: [Desktop; 3] = [Desktop::Tessel, Desktop::Kde, Desktop::Gnome];

    pub fn id(self) -> &'static str {
        match self {
            Desktop::Tessel => "tessel",
            Desktop::Kde => "kde",
            Desktop::Gnome => "gnome",
        }
    }

    pub fn from_id(id: &str) -> Option<Desktop> {
        Desktop::ALL.into_iter().find(|desktop| desktop.id() == id)
    }

    pub fn name(self) -> &'static str {
        match self {
            Desktop::Tessel => "Tessel",
            Desktop::Kde => "KDE Plasma",
            Desktop::Gnome => "GNOME",
        }
    }

    /// The desktop counts as installed when any of these packages is
    pub fn markers(self) -> &'static [&'static str] {
        match self {
            Desktop::Tessel => &["tessel-session", "tessel-wc", "tessel-meta"],
            Desktop::Kde => &["plasma-workspace"],
            Desktop::Gnome => &["gnome-shell"],
        }
    }

    /// The desktop's login screen units, preferred first. KDE uses Plasma
    /// Login; systems installed before Nobara 43 may still have SDDM.
    pub fn login_units(self) -> &'static [&'static str] {
        match self {
            Desktop::Tessel => &["tessel-login.service"],
            Desktop::Kde => &["plasmalogin.service", "sddm.service"],
            Desktop::Gnome => &["gdm.service"],
        }
    }

    /// The package that brings the desktop's preferred login screen. A plan
    /// that would leave it uninstalled is refused.
    pub fn login_package(self) -> &'static str {
        match self {
            Desktop::Tessel => "tessel-login",
            Desktop::Kde => "plasma-login-manager",
            Desktop::Gnome => "gdm",
        }
    }
}

/// Every login screen unit the manager knows. A switch disables all of them
/// except the new desktop's.
pub const LOGIN_UNITS: &[&str] = &[
    "tessel-login.service",
    "greetd.service",
    "plasmalogin.service",
    "sddm.service",
    "gdm.service",
    "lightdm.service",
    "lxdm.service",
];

/// A readable name for a login screen unit
pub fn login_unit_name(unit: &str) -> String {
    match unit {
        "tessel-login.service" => "Tessel login".to_string(),
        "greetd.service" => "greetd".to_string(),
        "plasmalogin.service" => "Plasma Login".to_string(),
        "sddm.service" => "SDDM".to_string(),
        "gdm.service" => "GDM".to_string(),
        "lightdm.service" => "LightDM".to_string(),
        "lxdm.service" => "LXDM".to_string(),
        other => other.trim_end_matches(".service").to_string(),
    }
}

/// The desktops whose marker packages are installed
pub fn installed_desktops(installed: &BTreeSet<String>) -> Vec<Desktop> {
    Desktop::ALL
        .into_iter()
        .filter(|desktop| desktop.markers().iter().any(|name| installed.contains(*name)))
        .collect()
}

/// The entries of a package list file: one name or pattern per line, with
/// `#` comments and blank lines ignored
pub fn parse_list(text: &str) -> Vec<String> {
    text.lines()
        .map(|line| line.split('#').next().unwrap_or("").trim())
        .filter(|line| !line.is_empty())
        .map(str::to_string)
        .collect()
}

/// Shell-style pattern match with `*` (any run of characters) and `?` (one
/// character); everything else matches itself
pub fn glob_match(pattern: &str, name: &str) -> bool {
    let pattern: Vec<char> = pattern.chars().collect();
    let name: Vec<char> = name.chars().collect();
    let (mut p, mut n) = (0, 0);
    let mut star: Option<(usize, usize)> = None;
    while n < name.len() {
        if p < pattern.len() && (pattern[p] == '?' || pattern[p] == name[n]) {
            p += 1;
            n += 1;
        } else if p < pattern.len() && pattern[p] == '*' {
            star = Some((p, n));
            p += 1;
        } else if let Some((star_p, star_n)) = star {
            p = star_p + 1;
            n = star_n + 1;
            star = Some((star_p, star_n + 1));
        } else {
            return false;
        }
    }
    while p < pattern.len() && pattern[p] == '*' {
        p += 1;
    }
    p == pattern.len()
}

/// The installed packages that match any of the patterns
pub fn expand(patterns: &[String], installed: &BTreeSet<String>) -> BTreeSet<String> {
    let mut found = BTreeSet::new();
    for pattern in patterns {
        if pattern.contains(['*', '?']) {
            found.extend(
                installed
                    .iter()
                    .filter(|name| glob_match(pattern, name))
                    .cloned(),
            );
        } else if installed.contains(pattern) {
            found.insert(pattern.clone());
        }
    }
    found
}

/// The package name of an RPM NEVRA (`name-[epoch:]version-release.arch`)
pub fn nevra_name(nevra: &str) -> &str {
    let without_arch = nevra.rsplit_once('.').map_or(nevra, |(rest, _)| rest);
    let mut parts = without_arch.rsplitn(3, '-');
    let _release = parts.next();
    let _version = parts.next();
    parts.next().unwrap_or(nevra)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn set(names: &[&str]) -> BTreeSet<String> {
        names.iter().map(|name| name.to_string()).collect()
    }

    #[test]
    fn globs_match_like_the_shell() {
        assert!(glob_match("tessel-*", "tessel-dock"));
        assert!(!glob_match("tessel-*", "tessel"));
        assert!(glob_match("*-firmware", "amd-gpu-firmware"));
        assert!(glob_match("*nvidia*", "xorg-x11-drv-nvidia-cuda"));
        assert!(glob_match("kwin", "kwin"));
        assert!(!glob_match("kwin", "kwin-wayland"));
        assert!(glob_match("sddm-?", "sddm-x"));
        assert!(glob_match("a*b*c", "aXXbYYc"));
        assert!(!glob_match("a*b*c", "aXXbYY"));
        assert!(glob_match("*", ""));
    }

    #[test]
    fn lists_ignore_comments_and_blank_lines() {
        let list = parse_list("# heading\n\ntessel-*  # all of Tessel\n  greetd\n");
        assert_eq!(list, vec!["tessel-*", "greetd"]);
    }

    #[test]
    fn expand_only_returns_installed_packages() {
        let installed = set(&["tessel-dock", "tessel-files", "greetd", "konsole"]);
        let patterns = vec!["tessel-*".to_string(), "greetd".to_string(), "ptyxis".to_string()];
        assert_eq!(
            expand(&patterns, &installed),
            set(&["tessel-dock", "tessel-files", "greetd"])
        );
    }

    #[test]
    fn nevra_names() {
        assert_eq!(nevra_name("NetworkManager-openvpn-1:1.12.5-4.fc44.x86_64"), "NetworkManager-openvpn");
        assert_eq!(nevra_name("sl-5.02-25.fc44.x86_64"), "sl");
        assert_eq!(nevra_name("kernel-core-7.1.4-200.nobara.fc44.x86_64"), "kernel-core");
        assert_eq!(nevra_name("tessel-meta-0.1.0-7.fc44.noarch"), "tessel-meta");
    }

    #[test]
    fn desktops_are_found_by_their_marker_packages() {
        assert_eq!(installed_desktops(&set(&["tessel-wc", "bash"])), vec![Desktop::Tessel]);
        assert_eq!(
            installed_desktops(&set(&["plasma-workspace", "gnome-shell"])),
            vec![Desktop::Kde, Desktop::Gnome]
        );
        assert!(installed_desktops(&set(&["bash"])).is_empty());
        for desktop in Desktop::ALL {
            assert_eq!(Desktop::from_id(desktop.id()), Some(desktop));
        }
        assert_eq!(Desktop::from_id("xfce"), None);
    }
}
