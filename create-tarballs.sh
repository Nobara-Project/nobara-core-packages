#!/bin/bash
tar -cvzf kde-nobara.tar.gz kde-nobara
tar -cvzf nobara-community-wallpapers.tar.gz nobara-community-wallpapers
tar -cvzf nobara-drivers-gtk4.tar.gz nobara-drivers-gtk4
tar -cvzf nobara-resolve-runtime.tar.gz nobara-resolve-runtime
tar -cvzf nobara-logos.tar.gz nobara-logos
tar -cvzf nobara-welcome-gtk4.tar.gz nobara-welcome-gtk4
tar -cvzf nobara-updater.tar.gz nobara-updater
tar -cvzf nobara-automount.tar.gz nobara-automount
tar -cvzf nobara-resolve-wizard.tar.gz nobara-resolve-wizard
tar --exclude=nobara-desktop-manager/target --exclude=nobara-desktop-manager/.cargo -cvzf nobara-desktop-manager.tar.gz nobara-desktop-manager
