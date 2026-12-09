# Nobara Desktop Manager

A Rust/libadwaita app that switches a Nobara system between the **Tessel**,
**KDE Plasma** and **GNOME** desktops. It removes the installed desktop and
its login screen, installs the chosen desktop with its login screen, and makes
that login screen the system's (`display-manager.service`). Restart afterwards
to log in to the new desktop.

| Desktop | Installed packages | Login screen |
|---|---|---|
| Tessel | `tessel-meta` | `tessel-login.service` (greetd) |
| KDE Plasma | the KDE list of Nobara's installer | `plasmalogin.service` (`sddm.service` on older systems) |
| GNOME | the GNOME list of Nobara's installer | `gdm.service` |

The install lists are the ones the Nobara 44 installer's Desktop page uses
(nobara-images, `/usr/lib/nobara-desktops/*.install`).

## What a switch does

1. **Prepare** (`nobara-desktop-manager-helper plan DESKTOP`, as root through
   pkexec). Nothing on the system changes in this step.
   - Finds the installed desktops by their packages (`tessel-session`,
     `tessel-wc` or `tessel-meta`; `plasma-workspace`; `gnome-shell`).
   - Removes every other installed desktop's packages (`desktops/*.remove`),
     except packages the new desktop installs and protected packages.
   - Protected packages: the patterns in `protected.list` (kernels, firmware,
     boot loader, dracut, systemd, glibc, PAM, sudo, dnf/rpm, Nobara's
     packages, storage, network, sound, input, Mesa, Vulkan, VA-API/VDPAU,
     NVIDIA, akmods/kmods/DKMS, X and Xwayland, ...), DNF's own
     `/etc/dnf/protected.d`, and every package owning a file in a graphics or
     GPU compute driver directory or an out-of-tree kernel module. They are
     passed to DNF as `protected_packages`, so DNF neither removes them nor
     drops them as unused dependencies.
   - Asks DNF to resolve and download the whole switch as one transaction
     without running it (`dnf5 do --store`).
   - Checks the stored transaction: it is refused if it removes a protected
     package or does not leave the new desktop's login screen installed.
   - The app shows the packages that will be removed and installed.
2. **Switch** (`apply DESKTOP [--restart]`). The helper starts a transient
   system service (`nobara-desktop-manager-switch.service`) that:
   - runs exactly the checked transaction from the downloaded packages
     (`dnf5 replay`). Removing the old login screen stops it, which ends the
     user's session; the service keeps going.
   - disables every other known login screen (`systemctl disable`, without
     stopping it), enables the new desktop's (`systemctl enable --force`) and
     sets `graphical.target`.
   - on GNOME, sets the GNOME edition's dock favourites (in a schema override
     of its own, removed when leaving GNOME).
   - writes the result to `/var/lib/nobara-desktop-manager/result.json`,
     announces it on text consoles (`wall`), and restarts the computer if asked
     to (the app's default).
   - The whole log is in `/var/log/nobara-desktop-manager.log`.

If the package step fails, the service makes sure `display-manager.service`
points to a login screen that is still installed. If none is, it removes the
link and sets `multi-user.target`, so the system starts to a text login.

When several desktops are installed, the app offers **Keep Only This** for
each. When the only installed desktop has another desktop's login screen, it
offers **Use Its Login Screen**.

## Build and test

```bash
make build
make test
make install_no_build DESTDIR=/tmp/nobara-desktop-manager-root
```

The tests never touch the system: the helper's whole flow (plan, apply, the
switch service, login screen switching, refusals and failures) runs on a
scratch root with stand-in `rpm`, `dnf5`, `systemctl`, `systemd-run` and
`wall` (`tests/helper_flow.rs`).

## Files

- `/usr/bin/nobara-desktop-manager`: the app
- `/usr/libexec/nobara-desktop-manager-helper`: the root helper
  (polkit action `org.nobaraproject.desktop-manager.switch`)
- `/usr/share/nobara-desktop-manager/desktops/*.install`, `*.remove`,
  `protected.list`: the package lists
- `/var/lib/nobara-desktop-manager/`: the prepared plan and downloaded
  packages (removed after a switch or on cancel), and the last result
