#!/bin/bash
# Runs from the Nobara panel when Plasma starts. While the Nobara global
# theme is in use it applies, once each:
#  - the GTK theme;
#  - wallpaper colour matching (Plasma's accent colour from the wallpaper;
#    the Nobara colour scheme tints its surfaces with that accent).
# nobara-clean-theme.sh removes the markers when another theme is chosen, so
# these run again if Nobara is picked later. Turning wallpaper colours off in
# System Settings afterwards is kept.

theme_marker="$HOME/.config/nobara-theme-first-apply"
accent_marker="$HOME/.config/nobara-theme-wallpaper-accent"

# Only while the Nobara global theme is applied.
grep -qs 'name=Nobara' "$HOME/.config/kdedefaults/plasmarc" || exit 0

if ! grep -qs '1' "$theme_marker"; then
    gsettings set org.gnome.desktop.interface gtk-theme Nobara

    if [[ ! -f "$HOME/.config/breezerc" ]]; then
        cp /etc/xdg/breezerc "$HOME/.config/"
    fi

    echo "1" > "$theme_marker"
fi

if ! grep -qs '1' "$accent_marker"; then
    kwriteconfig6 --notify --file kdeglobals --group General --key accentColorFromWallpaper true
    echo "1" > "$accent_marker"
fi

# libadwaita apps ignore GTK themes; this stylesheet maps their colours onto
# the KDE colours that KDE keeps up to date in ~/.config/gtk-4.0/colors.css.
# It goes right after KDE's own import of that file.
gtk4_css="$HOME/.config/gtk-4.0/gtk.css"
adw_import='@import url("file:///usr/share/themes/Nobara/gtk-4.0/nobara-libadwaita.css"); /* Nobara */'
if ! grep -qsF 'nobara-libadwaita.css' "$gtk4_css"; then
    mkdir -p "$HOME/.config/gtk-4.0"
    touch "$gtk4_css"
    if grep -q "@import 'colors.css';" "$gtk4_css"; then
        sed -i "0,/@import 'colors.css';/s||@import 'colors.css';\n${adw_import}\n|" "$gtk4_css"
    else
        printf '%s\n%s\n' "@import 'colors.css';" "$adw_import" | cat - "$gtk4_css" > "$gtk4_css.nobara" && mv "$gtk4_css.nobara" "$gtk4_css"
    fi
fi
